"""SQLite 连接与表结构。

设计要点（对应需求中的两条性能/审计约束）：

1. ``assembly_edges`` 用“带生效/失效流水序号”的版本化边表示装配关系：
   - 装入：插入一条 ``attached_seq = 本笔 seq``、``detached_seq IS NULL`` 的边；
   - 拆出：把该子件当前有效边的 ``detached_seq`` 闭为本笔 seq（不删历史）；
   - 同一子件至多一条有效边（部分唯一索引保证）。
   任意历史时点 S 的装配链都能用 ``attached_seq <= S < detached_seq`` 索引条件
   沿父指针逐跳还原，只走目标装备自己的链，不需要从头重放流水。

2. ``root_ownership`` 是“最外层根装备”的持有人版本表：
   - 每件装备合成时写第一条版本（期初持有人）；
   - 整包过户只向**根装备**追加一条持有人版本，写入量 O(1)，与包内件数无关；
   - 拆出时新成为根的子件追加一条版本，持有人取拆出前持有人（同样 O(1)）；
   - 历史持有人用 ``since_seq <= S`` 的最新版本定位，索引直达。

子件没有独立的当前持有人字段：它随所在根包换主，历史核对时由根的版本推导。
"""
from __future__ import annotations

import sqlite3

# 待分版税的分账成交（royalty_deals，一笔过户一行）与领款回执
# （royalty_claims，txn_no+address 唯一）见下方 SCHEMA 内的表注释。

from .config import db_path

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS equipment (
    eq_id           TEXT PRIMARY KEY,          -- 装备号
    name            TEXT NOT NULL,            -- 装备名称
    initial_holder  TEXT NOT NULL,            -- 期初持有人（合成时确定，永不改变）
    created_seq     INTEGER NOT NULL,          -- 合成入账的内部流水序号
    created_txn_no  TEXT NOT NULL,             -- 合成流水号
    created_at      TEXT NOT NULL
);

-- 入账流水：每笔被接受的操作一行；无效请求在事务回滚中，不会落表。
CREATE TABLE IF NOT EXISTS transactions (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,  -- 内部单调序号（同时作为历史版本时点）
    txn_no      TEXT NOT NULL UNIQUE,              -- 业务流水号 TX-00000001 ...
    type        TEXT NOT NULL CHECK (type IN ('SYNTHESIZE','ASSEMBLE','DETACH','TRANSFER')),
    operator    TEXT NOT NULL,                      -- 请求中的操作地址（入账时核验主体）
    payload     TEXT NOT NULL,                      -- 请求参数 JSON 快照
    result      TEXT,                               -- 关键结果 JSON（根/持有人/链）
    created_at  TEXT NOT NULL
);

-- 版本化装配边：child_eq_id 装入 parent_eq_id（child 是子件，parent 是容器）。
CREATE TABLE IF NOT EXISTS assembly_edges (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    child_eq_id      TEXT NOT NULL REFERENCES equipment(eq_id),
    parent_eq_id     TEXT NOT NULL REFERENCES equipment(eq_id),
    attached_seq     INTEGER NOT NULL,             -- 装入该边的流水 seq
    attached_txn_no  TEXT NOT NULL,
    detached_seq     INTEGER,                      -- 拆出闭边的流水 seq；NULL=当前有效
    detached_txn_no  TEXT,
    created_at       TEXT NOT NULL
);

-- 同一子件在任一时刻至多有一条有效装配边。
CREATE UNIQUE INDEX IF NOT EXISTS ux_edge_active_child
    ON assembly_edges(child_eq_id) WHERE detached_seq IS NULL;

-- 历史时点还原：按子件查某时点有效的边。
CREATE INDEX IF NOT EXISTS ix_edge_child_time
    ON assembly_edges(child_eq_id, attached_seq, detached_seq);

-- 环检测 / 按容器查下属。
CREATE INDEX IF NOT EXISTS ix_edge_parent_time
    ON assembly_edges(parent_eq_id, attached_seq, detached_seq);

-- 根装备持有人版本：每次合成/拆出立新根、每次过户追加版本。
CREATE TABLE IF NOT EXISTS root_ownership (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    root_eq_id   TEXT NOT NULL REFERENCES equipment(eq_id),
    owner        TEXT NOT NULL,                   -- 该版本起的持有人（地址已归一为小写）
    since_seq    INTEGER NOT NULL,                -- 自该流水 seq 起生效（含本笔）
    txn_no       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE (root_eq_id, since_seq)
);

CREATE INDEX IF NOT EXISTS ix_ownership_root_since
    ON root_ownership(root_eq_id, since_seq DESC, id DESC);

-- 待分版税成交记录：一笔带版税的整包过户一行（写入记录数与包内件数无关）。
-- allocation_json 是成交入账时点按“均分 + 装备号升序尾差补一 + 按期初持有人合计”
-- 算出的分账快照；分账时点固定为 seq，之后拆包/转售/重启均不改变。
CREATE TABLE IF NOT EXISTS royalty_deals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_no          TEXT NOT NULL UNIQUE,              -- 成交流水号（TRANSFER）
    seq             INTEGER NOT NULL UNIQUE,           -- 成交内部序号（历史分账时点）
    root_eq_id      TEXT NOT NULL,                     -- 被整包过户的最外层根装备
    royalty_amount  INTEGER NOT NULL CHECK (royalty_amount > 0),  -- 待分版税总额（最小单位正整数）
    member_count    INTEGER NOT NULL CHECK (member_count >= 1),   -- 成交时点包内件数（根算一份）
    allocation_json TEXT NOT NULL,                     -- 逐件分配 + 按期初持有人合计的快照
    created_at      TEXT NOT NULL
);

-- 版税领款回执：(成交流水, 领款地址) 唯一 -> 同地址重送同笔只返回原回执。
CREATE TABLE IF NOT EXISTS royalty_claims (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no  TEXT NOT NULL UNIQUE,                  -- 回执号 RCPT-00000001 ...
    txn_no      TEXT NOT NULL,                        -- 对应的成交流水号
    deal_seq    INTEGER NOT NULL,                     -- 成交内部序号
    address     TEXT NOT NULL,                         -- 领款地址（归一为小写）
    amount      INTEGER NOT NULL CHECK (amount > 0),   -- 实领额（该地址合计，恒为正）
    items_json  TEXT NOT NULL,                         -- 贡献明细：各装备分得单位数
    created_at  TEXT NOT NULL,
    UNIQUE (txn_no, address)
);

CREATE INDEX IF NOT EXISTS ix_royalty_claims_txn ON royalty_claims(txn_no);
CREATE INDEX IF NOT EXISTS ix_royalty_claims_address ON royalty_claims(address);
CREATE INDEX IF NOT EXISTS ix_royalty_deals_root ON royalty_deals(root_eq_id);
"""


def connect() -> sqlite3.Connection:
    """打开一个连接。

    使用 autocommit（isolation_level=None），由 service 层显式
    ``BEGIN IMMEDIATE`` 控制事务，保证“校验 + 多表写入”整笔原子。
    """
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db() -> None:
    """建表（幂等）。应用启动与测试均调用。"""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
