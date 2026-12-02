"""领域服务：装配规则、地址核验、整笔事务与历史核对。

所有写操作遵循同一模式：

    with writing_conn() as conn:      # BEGIN IMMEDIATE
        seq / txn_no 分配
        全部校验（不通过 -> DomainError -> ROLLBACK，整笔退回）
        多表写入
        append transactions
    # 退出上下文 COMMIT

因此无效请求不会留下流水、边或归属版本。
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .config import db_path
from .db import connect
from .errors import DomainError
from .schemas import AttachIn, DetachIn, SynthesizeIn, TransferIn

# ---------------------------------------------------------------- 基础工具

_ADDR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def txn_no_of(seq: int) -> str:
    """业务流水号：与内部序号一一对应，零填充便于阅读与排序。"""
    return f"TX-{seq:08d}"


def norm_address(value: str, field: str = "address") -> str:
    """地址归一：去空白 + 小写。离线账本不校验链上签名，只做地址同一性核验。"""
    if not isinstance(value, str):
        raise DomainError(422, "INVALID_ADDRESS", f"{field} 必须是字符串地址")
    v = value.strip()
    if not _ADDR_RE.match(v):
        raise DomainError(
            422, "INVALID_ADDRESS",
            f"{field} 地址格式无效（1-128 位字母/数字，可含 0x、_、-、.、:）：{value!r}",
        )
    return v.lower()


def _safe_rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.rollback()
    except sqlite3.Error:
        # 连接已处于无事务/异常状态时，rollback 本身可能报错；关闭连接即可。
        pass


@contextmanager
def writing_conn() -> Iterator[sqlite3.Connection]:
    """打开连接并持有写事务；DomainError/任何异常都回滚。"""
    conn = connect()
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise DomainError(503, "DB_BUSY", f"账本正被另一笔写入占用，请稍后重试：{exc}") from exc
        yield conn
        conn.commit()
    except DomainError:
        _safe_rollback(conn)
        raise
    except Exception:
        _safe_rollback(conn)
        raise
    finally:
        conn.close()


def next_seq(conn: sqlite3.Connection) -> int:
    # BEGIN IMMEDIATE 已持有写锁，MAX+1 在本事务内安全。
    return int(conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM transactions").fetchone()["s"])


def append_txn(
    conn: sqlite3.Connection,
    *,
    seq: int,
    txn_no: str,
    txn_type: str,
    operator: str,
    payload: dict[str, Any],
    result: dict[str, Any] | None,
    now: str,
) -> None:
    conn.execute(
        """INSERT INTO transactions(seq, txn_no, type, operator, payload, result, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            seq,
            txn_no,
            txn_type,
            operator,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            json.dumps(result, ensure_ascii=False, separators=(",", ":")) if result is not None else None,
            now,
        ),
    )


# ---------------------------------------------------------------- 状态读取

def get_equipment(conn: sqlite3.Connection, eq_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM equipment WHERE eq_id = ?", (eq_id,)).fetchone()
    if row is None:
        raise DomainError(404, "EQUIPMENT_NOT_FOUND", f"装备号不存在：{eq_id}")
    return row


def active_edge(conn: sqlite3.Connection, child_eq_id: str) -> sqlite3.Row | None:
    """子件当前有效的装配边（部分唯一索引保证至多一条）。"""
    return conn.execute(
        "SELECT * FROM assembly_edges WHERE child_eq_id = ? AND detached_seq IS NULL",
        (child_eq_id,),
    ).fetchone()


def current_root(conn: sqlite3.Connection, eq_id: str) -> str:
    """沿当前有效父链走到最外层根装备号。"""
    cur = eq_id
    seen: set[str] = set()
    while True:
        if cur in seen:
            raise DomainError(500, "ASSEMBLY_GRAPH_CORRUPT", f"当前装配关系出现环，经过装备 {cur}")
        seen.add(cur)
        edge = active_edge(conn, cur)
        if edge is None:
            return cur
        cur = edge["parent_eq_id"]


def current_owner(conn: sqlite3.Connection, root_eq_id: str) -> str:
    row = conn.execute(
        """SELECT owner FROM root_ownership
           WHERE root_eq_id = ?
           ORDER BY since_seq DESC, id DESC LIMIT 1""",
        (root_eq_id,),
    ).fetchone()
    if row is None:
        raise DomainError(500, "OWNERSHIP_MISSING", f"根装备 {root_eq_id} 缺少持有人版本记录")
    return row["owner"]


def owner_at(conn: sqlite3.Connection, root_eq_id: str, seq: int) -> str | None:
    """某流水时点（含该笔）根装备的持有人：since_seq <= seq 的最新版本。"""
    row = conn.execute(
        """SELECT owner FROM root_ownership
           WHERE root_eq_id = ? AND since_seq <= ?
           ORDER BY since_seq DESC, id DESC LIMIT 1""",
        (root_eq_id, seq),
    ).fetchone()
    return row["owner"] if row is not None else None


def chain_at(conn: sqlite3.Connection, eq_id: str, seq: int) -> tuple[list[dict[str, Any]], str, str]:
    """还原 ``seq`` 这笔入账**之后**，eq_id 的装配链（根 -> … -> 目标）与持有人。

    只沿目标装备自身的父链逐跳做索引查询，不扫描/重放全部流水。
    """
    path: list[dict[str, Any]] = []
    cur = eq_id
    seen: set[str] = set()
    while True:
        if cur in seen:
            raise DomainError(500, "ASSEMBLY_GRAPH_CORRUPT", f"历史装配链出现环，经过装备 {cur}")
        seen.add(cur)
        eq = conn.execute(
            "SELECT eq_id, name, initial_holder FROM equipment WHERE eq_id = ?", (cur,)
        ).fetchone()
        if eq is None:
            raise DomainError(404, "EQUIPMENT_NOT_FOUND", f"装备号不存在：{cur}")
        # 该时点有效的边：装入已生效，且拆出流水晚于本时点（拆出笔之后该边失效）。
        edge = conn.execute(
            """SELECT parent_eq_id FROM assembly_edges
               WHERE child_eq_id = ?
                 AND attached_seq <= ?
                 AND (detached_seq IS NULL OR detached_seq > ?)
               ORDER BY attached_seq DESC, id DESC LIMIT 1""",
            (cur, seq, seq),
        ).fetchone()
        parent = edge["parent_eq_id"] if edge is not None else None
        path.append(
            {
                "eq_id": eq["eq_id"],
                "name": eq["name"],
                "initial_holder": eq["initial_holder"],
                "parent_eq_id": parent,
            }
        )
        if parent is None:
            break
        cur = parent

    path.reverse()  # 现在是 最外层根 -> 目标装备
    root_id = path[0]["eq_id"]
    holder = owner_at(conn, root_id, seq)
    if holder is None:
        raise DomainError(500, "OWNERSHIP_MISSING", f"流水 seq={seq} 时点根装备 {root_id} 无持有人记录")
    for node in path:
        node["holder"] = holder
    return path, root_id, holder


def package_at(conn: sqlite3.Connection, root_id: str, seq: int) -> dict[str, Any]:
    """还原某时点整个根包的成员树（平铺列表，带 depth 与当时父件）。"""
    edges = conn.execute(
        """SELECT child_eq_id, parent_eq_id FROM assembly_edges
           WHERE attached_seq <= ? AND (detached_seq IS NULL OR detached_seq > ?)""",
        (seq, seq),
    ).fetchall()
    parent_of: dict[str, str] = {}
    children: dict[str, list[str]] = {}
    for e in edges:
        parent_of[e["child_eq_id"]] = e["parent_eq_id"]
        children.setdefault(e["parent_eq_id"], []).append(e["child_eq_id"])

    holder = owner_at(conn, root_id, seq)
    members: list[dict[str, Any]] = []
    queue: list[tuple[str, int]] = [(root_id, 0)]
    visited: set[str] = set()
    while queue:
        cur, depth = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        eq = get_equipment(conn, cur)
        members.append(
            {
                "eq_id": cur,
                "name": eq["name"],
                "depth": depth,
                "parent_eq_id": parent_of.get(cur),
                "initial_holder": eq["initial_holder"],
                "holder": holder,
            }
        )
        for child in sorted(children.get(cur, [])):
            queue.append((child, depth + 1))

    return {
        "root_eq_id": root_id,
        "owner": holder,
        "member_count": len(members),
        "members": members,
    }


def chain_view(conn: sqlite3.Connection, eq_id: str, seq: int) -> dict[str, Any]:
    chain, root_id, holder = chain_at(conn, eq_id, seq)
    package = package_at(conn, root_id, seq)
    return {
        "equipment_id": eq_id,
        "as_of_seq": seq,
        "root_eq_id": root_id,
        "holder": holder,
        "chain": chain,
        "package": package,
    }


# ---------------------------------------------------------------- 写操作

def synthesize(body: SynthesizeIn) -> dict[str, Any]:
    """合成登记装备并记录期初持有人（首笔入账）。"""
    operator = norm_address(body.operator, "operator")
    holder = norm_address(body.initial_holder, "initial_holder")
    if operator != holder:
        raise DomainError(
            403,
            "OPERATOR_NOT_HOLDER",
            f"合成操作地址 {operator} 与申报的期初持有人 {holder} 不一致；"
            "期初持有人是该装备首笔入账的核验主体，二者必须相同",
        )
    eq_id = body.eq_id.strip()
    name = body.name.strip()

    with writing_conn() as conn:
        now = now_iso()
        seq = next_seq(conn)
        txn_no = txn_no_of(seq)
        if conn.execute("SELECT 1 FROM equipment WHERE eq_id = ?", (eq_id,)).fetchone():
            raise DomainError(409, "EQUIPMENT_EXISTS", f"装备号已存在：{eq_id}")

        conn.execute(
            """INSERT INTO equipment(eq_id, name, initial_holder, created_seq, created_txn_no, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (eq_id, name, holder, seq, txn_no, now),
        )
        # 每件装备出生即最外层根，写第一条持有人版本。
        conn.execute(
            """INSERT INTO root_ownership(root_eq_id, owner, since_seq, txn_no, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (eq_id, holder, seq, txn_no, now),
        )

        view = {
            "equipment_id": eq_id,
            "as_of_seq": seq,
            "root_eq_id": eq_id,
            "holder": holder,
            "chain": [
                {
                    "eq_id": eq_id,
                    "name": name,
                    "initial_holder": holder,
                    "parent_eq_id": None,
                    "holder": holder,
                }
            ],
            "package": {
                "root_eq_id": eq_id,
                "owner": holder,
                "member_count": 1,
                "members": [
                    {
                        "eq_id": eq_id,
                        "name": name,
                        "depth": 0,
                        "parent_eq_id": None,
                        "initial_holder": holder,
                        "holder": holder,
                    }
                ],
            },
        }
        append_txn(
            conn,
            seq=seq,
            txn_no=txn_no,
            txn_type="SYNTHESIZE",
            operator=operator,
            payload={"eq_id": eq_id, "name": name, "initial_holder": holder},
            result={"root_eq_id": eq_id, "holder": holder},
            now=now,
        )

    return {
        "ok": True,
        "txn_no": txn_no,
        "seq": seq,
        "type": "SYNTHESIZE",
        "message": f"装备 {eq_id}（{name}）已合成，期初持有人 {holder}",
        "result": view,
    }


def attach(body: AttachIn) -> dict[str, Any]:
    """把一个最外层装备装进同一持有人的另一个装备；禁止成环。"""
    operator = norm_address(body.operator, "operator")
    child_id = body.child_eq_id.strip()
    parent_id = body.parent_eq_id.strip()
    if child_id == parent_id:
        raise DomainError(400, "SELF_ASSEMBLY", "子件与容器不能是同一个装备")

    with writing_conn() as conn:
        now = now_iso()
        seq = next_seq(conn)
        txn_no = txn_no_of(seq)

        get_equipment(conn, child_id)
        get_equipment(conn, parent_id)

        if active_edge(conn, child_id) is not None:
            raise DomainError(
                409,
                "CHILD_NOT_OUTERMOST",
                f"{child_id} 已经装在其他装备内；只有最外层装备才能装入别的装备，"
                "需要移动时请先拆出",
            )

        parent_root = current_root(conn, parent_id)
        child_owner = current_owner(conn, child_id)  # child 无有效边，自身即根
        parent_owner = current_owner(conn, parent_root)
        if child_owner != parent_owner:
            raise DomainError(
                403,
                "HOLDER_MISMATCH",
                f"装配双方不属于同一持有人：{child_id} 持有人为 {child_owner}，"
                f"{parent_id} 所在整包持有人为 {parent_owner}；最外层只能装进同一持有人的其他装备",
            )
        if operator != parent_owner:
            raise DomainError(
                403,
                "OPERATOR_NOT_HOLDER",
                f"操作地址 {operator} 与本笔入账时点的持有人 {parent_owner} 不符；无效请求整笔退回",
            )

        # 成环判定：新增边 child -> parent 后，若从 parent 沿父链能走到 child 即成环。
        cur = parent_id
        seen: set[str] = set()
        while True:
            if cur == child_id:
                raise DomainError(
                    400,
                    "CYCLE_DETECTED",
                    f"装配会形成环：{child_id} 已在 {parent_id} 的下属链中，装配关系不能成环",
                )
            if cur in seen:
                raise DomainError(500, "ASSEMBLY_GRAPH_CORRUPT", "装配关系数据异常：父链已存在环")
            seen.add(cur)
            edge = active_edge(conn, cur)
            if edge is None:
                break
            cur = edge["parent_eq_id"]

        conn.execute(
            """INSERT INTO assembly_edges(
                   child_eq_id, parent_eq_id, attached_seq, attached_txn_no, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (child_id, parent_id, seq, txn_no, now),
        )
        payload = {"child_eq_id": child_id, "parent_eq_id": parent_id}
        view = chain_view(conn, child_id, seq)
        append_txn(
            conn,
            seq=seq,
            txn_no=txn_no,
            txn_type="ASSEMBLE",
            operator=operator,
            payload=payload,
            result={"root_eq_id": view["root_eq_id"], "holder": view["holder"]},
            now=now,
        )

    return {
        "ok": True,
        "txn_no": txn_no,
        "seq": seq,
        "type": "ASSEMBLE",
        "message": f"已将最外层装备 {child_id} 装入 {parent_id}（持有人 {view['holder']}）",
        "result": view,
    }


def detach(body: DetachIn) -> dict[str, Any]:
    """拆出一件：它和它的全部下属成为新的最外层整包，归属拆出前的持有人。"""
    operator = norm_address(body.operator, "operator")
    eq_id = body.eq_id.strip()

    with writing_conn() as conn:
        now = now_iso()
        seq = next_seq(conn)
        txn_no = txn_no_of(seq)

        get_equipment(conn, eq_id)
        edge = active_edge(conn, eq_id)
        if edge is None:
            raise DomainError(409, "NOT_ASSEMBLED", f"{eq_id} 当前已是最外层装备，没有可拆出的父件")

        parent_id = edge["parent_eq_id"]
        old_root = current_root(conn, eq_id)
        holder_before = current_owner(conn, old_root)
        if operator != holder_before:
            raise DomainError(
                403,
                "OPERATOR_NOT_HOLDER",
                f"操作地址 {operator} 与本笔入账时点的持有人 {holder_before} 不符；无效请求整笔退回",
            )

        # 闭掉该子件的当前边；其下属边全部保持有效 -> 整棵子树随它独立。
        conn.execute(
            "UPDATE assembly_edges SET detached_seq = ?, detached_txn_no = ? WHERE id = ?",
            (seq, txn_no, edge["id"]),
        )
        # 新根 eq_id 的首条归属版本：持有人 = 拆出前持有人（写入量 O(1)，与下属件数无关）。
        conn.execute(
            """INSERT INTO root_ownership(root_eq_id, owner, since_seq, txn_no, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (eq_id, holder_before, seq, txn_no, now),
        )

        payload = {
            "eq_id": eq_id,
            "former_parent_eq_id": parent_id,
            "former_root_eq_id": old_root,
            "new_root_eq_id": eq_id,
            "holder_before_split": holder_before,
        }
        view = chain_view(conn, eq_id, seq)
        append_txn(
            conn,
            seq=seq,
            txn_no=txn_no,
            txn_type="DETACH",
            operator=operator,
            payload=payload,
            result={"new_root_eq_id": eq_id, "holder": holder_before},
            now=now,
        )

    return {
        "ok": True,
        "txn_no": txn_no,
        "seq": seq,
        "type": "DETACH",
        "message": (
            f"已拆出 {eq_id}：它及其下属装备成为独立整包，"
            f"持有人沿用拆出前持有人 {holder_before}"
        ),
        "result": view,
    }


def transfer(body: TransferIn) -> dict[str, Any]:
    """整包过户：只有最外层根可过户；只追加根归属版本，子件随包换主。"""
    operator = norm_address(body.operator, "operator")
    to_holder = norm_address(body.to_address, "to_address")
    root_id = body.root_eq_id.strip()

    with writing_conn() as conn:
        now = now_iso()
        seq = next_seq(conn)
        txn_no = txn_no_of(seq)

        get_equipment(conn, root_id)
        edge = active_edge(conn, root_id)
        if edge is not None:
            raise DomainError(
                409,
                "NOT_OUTERMOST",
                f"{root_id} 不是最外层装备（当前装在 {edge['parent_eq_id']} 内）；"
                "只有最外层整包可以过户，子件随包换主，请先把目标件拆出",
            )

        holder = current_owner(conn, root_id)
        if operator != holder:
            raise DomainError(
                403,
                "OPERATOR_NOT_HOLDER",
                f"操作地址 {operator} 与入账时点持有人 {holder} 不符；无效请求整笔退回，"
                "未写入任何流水或归属",
            )

        # 唯一的状态写入：根装备新增一条持有人版本。不遍历、不更新包内任何子件。
        conn.execute(
            """INSERT INTO root_ownership(root_eq_id, owner, since_seq, txn_no, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (root_id, to_holder, seq, txn_no, now),
        )

        payload = {"root_eq_id": root_id, "from_holder": holder, "to_holder": to_holder}
        view = chain_view(conn, root_id, seq)
        append_txn(
            conn,
            seq=seq,
            txn_no=txn_no,
            txn_type="TRANSFER",
            operator=operator,
            payload=payload,
            result={"root_eq_id": root_id, "from_holder": holder, "holder": to_holder},
            now=now,
        )

    return {
        "ok": True,
        "txn_no": txn_no,
        "seq": seq,
        "type": "TRANSFER",
        "message": f"整包 {root_id} 已过户：{holder} -> {to_holder}（子件随包换主）",
        "result": view,
    }


# ---------------------------------------------------------------- 只读查询

def query_chain(equipment_id: str, txn_no: str) -> dict[str, Any]:
    """凭装备号 + 流水号，查该笔入账后的装配链与持有人（可在重启后查询）。"""
    equipment_id = equipment_id.strip()
    txn_no = txn_no.strip()
    conn = connect()
    try:
        txn = conn.execute("SELECT * FROM transactions WHERE txn_no = ?", (txn_no,)).fetchone()
        if txn is None:
            raise DomainError(404, "TXN_NOT_FOUND", f"流水号不存在：{txn_no}")

        eq = get_equipment(conn, equipment_id)
        if eq["created_seq"] > int(txn["seq"]):
            raise DomainError(
                409,
                "EQUIPMENT_NOT_YET_BOOKED",
                f"流水 {txn_no} 入账时装备 {equipment_id} 尚未合成"
                f"（该装备首笔入账为 {eq['created_txn_no']}），无法回溯到更早时点",
            )

        view = chain_view(conn, equipment_id, int(txn["seq"]))
        return {
            "ok": True,
            "txn": {
                "seq": txn["seq"],
                "txn_no": txn["txn_no"],
                "type": txn["type"],
                "operator": txn["operator"],
                "created_at": txn["created_at"],
                "payload": json.loads(txn["payload"]),
            },
            "query": {"equipment_id": equipment_id, "txn_no": txn_no},
            **view,
        }
    finally:
        conn.close()


def get_equipment_current(eq_id: str) -> dict[str, Any]:
    """装备当前状态：所在根、当前持有人、当前装配链与整包成员。"""
    eq_id = eq_id.strip()
    conn = connect()
    try:
        eq = get_equipment(conn, eq_id)
        root = current_root(conn, eq_id)
        holder = current_owner(conn, root)
        latest_seq = int(
            conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM transactions").fetchone()["s"]
        )
        view = chain_view(conn, eq_id, latest_seq)
        return {
            "ok": True,
            "equipment": dict(eq),
            "current_root_eq_id": root,
            "current_holder": holder,
            "result": view,
        }
    finally:
        conn.close()


def list_transactions(limit: int = 50, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    conn = connect()
    try:
        total = int(conn.execute("SELECT COUNT(*) AS c FROM transactions").fetchone()["c"])
        rows = conn.execute(
            "SELECT * FROM transactions ORDER BY seq DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item["payload"])
            item["result"] = json.loads(item["result"]) if item.get("result") else None
            items.append(item)
        return {"ok": True, "total": total, "limit": limit, "offset": offset, "items": items}
    finally:
        conn.close()


def get_transaction(txn_no: str) -> dict[str, Any]:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM transactions WHERE txn_no = ?", (txn_no.strip(),)).fetchone()
        if row is None:
            raise DomainError(404, "TXN_NOT_FOUND", f"流水号不存在：{txn_no}")
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        item["result"] = json.loads(item["result"]) if item.get("result") else None
        return {"ok": True, "transaction": item}
    finally:
        conn.close()


def list_equipment(limit: int = 100, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    conn = connect()
    try:
        total = int(conn.execute("SELECT COUNT(*) AS c FROM equipment").fetchone()["c"])
        rows = conn.execute(
            "SELECT eq_id, name, initial_holder, created_txn_no, created_at FROM equipment "
            "ORDER BY created_seq ASC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return {"ok": True, "total": total, "limit": limit, "offset": offset,
                "items": [dict(r) for r in rows]}
    finally:
        conn.close()


def health() -> dict[str, Any]:
    conn = connect()
    try:
        return {
            "status": "ok",
            "service": "nft-pack-ledger",
            "db_path": str(db_path()),
            "counts": {
                "equipment": int(conn.execute("SELECT COUNT(*) AS c FROM equipment").fetchone()["c"]),
                "transactions": int(conn.execute("SELECT COUNT(*) AS c FROM transactions").fetchone()["c"]),
                "assembly_edges": int(conn.execute("SELECT COUNT(*) AS c FROM assembly_edges").fetchone()["c"]),
                "ownership_versions": int(
                    conn.execute("SELECT COUNT(*) AS c FROM root_ownership").fetchone()["c"]
                ),
            },
        }
    finally:
        conn.close()
