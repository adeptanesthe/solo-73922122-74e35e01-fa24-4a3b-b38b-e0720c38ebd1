"""关键功能自测：规则、事务回滚、历史核对、重启持久化、写入量常数。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

ALICE = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
BOB = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
CAROL = "0xcccccccccccccccccccccccccccccccccccccccc"
DEAD = "0xdddddddddddddddddddddddddddddddddddddddd"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # 每个测试一个全新 SQLite 文件，模拟独立账本；env 在每次连接时读取。
    monkeypatch.setenv("NFT_DB_PATH", str(tmp_path / "nft-test.db"))
    app = create_app()
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- 辅助

def synth(client: TestClient, eq_id: str, holder: str = ALICE, name: str | None = None,
          operator: str | None = None):
    return client.post(
        "/api/equipment/synthesize",
        json={
            "eq_id": eq_id,
            "name": name or f"装备-{eq_id}",
            "initial_holder": holder,
            "operator": operator if operator is not None else holder,
        },
    )


def attach(client: TestClient, child: str, parent: str, operator: str = ALICE):
    return client.post("/api/assembly/attach",
                       json={"child_eq_id": child, "parent_eq_id": parent, "operator": operator})


def detach(client: TestClient, eq_id: str, operator: str):
    return client.post("/api/assembly/detach", json={"eq_id": eq_id, "operator": operator})


def transfer(client: TestClient, root: str, operator: str, to: str):
    return client.post("/api/transfer",
                      json={"root_eq_id": root, "operator": operator, "to_address": to})


def query_chain(client: TestClient, eq_id: str, txn_no: str):
    return client.get("/api/query/chain", params={"equipment_id": eq_id, "txn_no": txn_no})


def error_code(resp) -> str:
    return resp.json()["error"]["code"]


# ---------------------------------------------------------------- 基础

def test_health_and_openapi(client: TestClient):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["counts"]["equipment"] == 0
    assert client.get("/").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_synthesize_records_initial_holder_and_txn(client: TestClient):
    r = synth(client, "EQ-1", ALICE, name="玄铁战甲")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["txn_no"] == "TX-00000001"
    assert body["seq"] == 1
    assert body["result"]["holder"] == ALICE

    cur = client.get("/api/equipment/EQ-1").json()
    assert cur["current_root_eq_id"] == "EQ-1"
    assert cur["current_holder"] == ALICE
    assert cur["equipment"]["initial_holder"] == ALICE

    txn = client.get("/api/transactions/TX-00000001").json()["transaction"]
    assert txn["type"] == "SYNTHESIZE"
    assert txn["operator"] == ALICE
    assert txn["payload"]["initial_holder"] == ALICE


def test_duplicate_equipment_rejected_and_rolls_back(client: TestClient):
    assert synth(client, "EQ-1", ALICE).status_code == 201
    r = synth(client, "EQ-1", ALICE)
    assert r.status_code == 409
    assert error_code(r) == "EQUIPMENT_EXISTS"
    total = client.get("/api/transactions?limit=1").json()["total"]
    assert total == 1  # 失败请求没有落流水


# ---------------------------------------------------------------- 主场景：组合 -> 整包过户 -> 拆出 -> 再过户 -> 历史核对

def test_full_lifecycle_and_point_in_time_chain(client: TestClient):
    # 1) 期初合成（5 件，其中 RING 属于 Bob，用于持有人不一致的负例）
    t_armor = synth(client, "EQ-ARMOR", ALICE, "玄铁战甲").json()
    t_core = synth(client, "EQ-CORE", ALICE, "能量核心").json()
    t_gem = synth(client, "EQ-GEM", ALICE, "星辉宝石").json()
    t_cloak = synth(client, "EQ-CLOAK", ALICE, "疾风斗篷").json()
    t_ring = synth(client, "EQ-RING", BOB, "佣兵戒指").json()
    assert [t_armor["txn_no"], t_core["txn_no"], t_gem["txn_no"],
            t_cloak["txn_no"], t_ring["txn_no"]] == [
        f"TX-0000000{i}" for i in range(1, 6)
    ]

    # 2) 装配成 ARMOR -> CORE -> GEM 与 ARMOR -> CLOAK
    a_core = attach(client, "EQ-CORE", "EQ-ARMOR", ALICE)
    assert a_core.status_code == 200, a_core.text
    a_gem = attach(client, "EQ-GEM", "EQ-CORE", ALICE)
    assert a_gem.status_code == 200, a_gem.text
    a_cloak = attach(client, "EQ-CLOAK", "EQ-ARMOR", ALICE)
    assert a_cloak.status_code == 200, a_cloak.text

    q = query_chain(client, "EQ-GEM", a_gem.json()["txn_no"]).json()
    assert [n["eq_id"] for n in q["chain"]] == ["EQ-ARMOR", "EQ-CORE", "EQ-GEM"]
    assert {n["holder"] for n in q["chain"]} == {ALICE}
    assert q["holder"] == ALICE
    assert q["package"]["member_count"] == 3  # ARMOR/CORE/GEM

    # 3) 负例：重复装配已非最外层的 CORE
    r = attach(client, "EQ-CORE", "EQ-ARMOR", ALICE)
    assert r.status_code == 409 and error_code(r) == "CHILD_NOT_OUTERMOST"

    # 4) 负例：成环（把根 ARMOR 装进自己的下属 GEM）
    r = attach(client, "EQ-ARMOR", "EQ-GEM", ALICE)
    assert r.status_code == 400 and error_code(r) == "CYCLE_DETECTED"

    # 5) 负例：跨持有人装配（Bob 的 RING 不能装进 Alice 的包）
    r = attach(client, "EQ-RING", "EQ-ARMOR", BOB)
    assert r.status_code == 403 and error_code(r) == "HOLDER_MISMATCH"

    # 6) 负例：操作地址不是入账时点持有人（陌生地址尝试过户）
    r = transfer(client, "EQ-ARMOR", DEAD, BOB)
    assert r.status_code == 403 and error_code(r) == "OPERATOR_NOT_HOLDER"

    # 7) 正例：Alice 把整个 ARMOR 包过户给 Bob（一次写入根归属版本）
    tr1 = transfer(client, "EQ-ARMOR", ALICE, BOB)
    assert tr1.status_code == 200, tr1.text
    assert tr1.json()["result"]["holder"] == BOB

    # 8) 负例：子件 GEM 不是最外层，不能直接过户
    r = transfer(client, "EQ-GEM", BOB, CAROL)
    assert r.status_code == 409 and error_code(r) == "NOT_OUTERMOST"

    # 9) 负例：原持有人 Alice 的旧地址再操作 -> 核验失败、整笔退回
    r = transfer(client, "EQ-ARMOR", ALICE, CAROL)
    assert r.status_code == 403 and error_code(r) == "OPERATOR_NOT_HOLDER"
    cur_armor = client.get("/api/equipment/EQ-ARMOR").json()
    assert cur_armor["current_holder"] == BOB  # 未被失败请求改动

    # 10) Bob 拆出 CORE；CORE 与下属 GEM 成为独立包，归属拆出前持有人 Bob
    d_core = detach(client, "EQ-CORE", BOB)
    assert d_core.status_code == 200, d_core.text
    d_body = d_core.json()
    assert d_body["result"]["root_eq_id"] == "EQ-CORE"
    assert d_body["result"]["holder"] == BOB
    core_pkg = d_body["result"]["package"]
    assert {m["eq_id"] for m in core_pkg["members"]} == {"EQ-CORE", "EQ-GEM"}

    # 旧包 ARMOR 只剩 ARMOR + CLOAK，持有人仍 Bob
    q_armor_after_split = query_chain(client, "EQ-ARMOR", d_body["txn_no"]).json()
    assert [n["eq_id"] for n in q_armor_after_split["chain"]] == ["EQ-ARMOR"]
    assert {m["eq_id"] for m in q_armor_after_split["package"]["members"]} == {
        "EQ-ARMOR", "EQ-CLOAK"}
    assert q_armor_after_split["holder"] == BOB

    # 11) Bob 把拆出的 CORE 整包（含 GEM）过户给 Carol
    tr2 = transfer(client, "EQ-CORE", BOB, CAROL)
    assert tr2.status_code == 200, tr2.text

    # 12) 交割员凭装备号 GEM + 各笔流水号核对“当时归谁”
    #   装配入账后：Alice，完整三层链
    q_at_attach = query_chain(client, "EQ-GEM", a_gem.json()["txn_no"]).json()
    assert [n["eq_id"] for n in q_at_attach["chain"]] == ["EQ-ARMOR", "EQ-CORE", "EQ-GEM"]
    assert q_at_attach["holder"] == ALICE
    assert q_at_attach["txn"]["type"] == "ASSEMBLE"

    #   ARMOR 整包过户那笔之后：链不变，全员 Bob（子件随包换主，无需逐件写）
    q_at_tr1 = query_chain(client, "EQ-GEM", tr1.json()["txn_no"]).json()
    assert [n["eq_id"] for n in q_at_tr1["chain"]] == ["EQ-ARMOR", "EQ-CORE", "EQ-GEM"]
    assert q_at_tr1["holder"] == BOB
    assert all(n["holder"] == BOB for n in q_at_tr1["chain"])

    #   CORE 拆出那笔之后：链变为 CORE -> GEM，持有人仍是拆出前的 Bob
    q_at_detach = query_chain(client, "EQ-GEM", d_body["txn_no"]).json()
    assert [n["eq_id"] for n in q_at_detach["chain"]] == ["EQ-CORE", "EQ-GEM"]
    assert q_at_detach["root_eq_id"] == "EQ-CORE"
    assert q_at_detach["holder"] == BOB

    #   CORE 包过户给 Carol 之后：CORE -> GEM，全员 Carol
    q_at_tr2 = query_chain(client, "EQ-GEM", tr2.json()["txn_no"]).json()
    assert [n["eq_id"] for n in q_at_tr2["chain"]] == ["EQ-CORE", "EQ-GEM"]
    assert q_at_tr2["holder"] == CAROL
    assert all(n["holder"] == CAROL for n in q_at_tr2["chain"])

    # 13) 无效请求全部未落流水：5 合成 + 3 装配 + 2 过户 + 1 拆出 = 11
    total = client.get("/api/transactions?limit=200").json()["total"]
    assert total == 11


def test_wrong_operator_failure_is_atomic(client: TestClient):
    synth(client, "EQ-R", ALICE)
    before = client.get("/health").json()["counts"]

    r = transfer(client, "EQ-R", BOB, CAROL)  # Bob 不是持有人
    assert r.status_code == 403
    assert error_code(r) == "OPERATOR_NOT_HOLDER"

    after = client.get("/health").json()["counts"]
    assert after == before  # 流水/归属版本/边全部无新增
    assert client.get("/api/equipment/EQ-R").json()["current_holder"] == ALICE

    # 合成时 operator 与期初持有人不一致同样整笔退回
    r = synth(client, "EQ-X", ALICE, operator=BOB)
    assert r.status_code == 403 and error_code(r) == "OPERATOR_NOT_HOLDER"
    assert client.get("/api/equipment/EQ-X").status_code == 404


def test_transfer_write_volume_is_constant_in_package_size(client: TestClient):
    synth(client, "ROOT", ALICE)
    for k in range(1, 7):
        assert synth(client, f"C{k}", ALICE).status_code == 201
    # 混合结构：ROOT->C1->C2->C3 与 ROOT->C4->{C5,C6}，共 6 条边、7 件
    assert attach(client, "C1", "ROOT").status_code == 200
    assert attach(client, "C2", "C1").status_code == 200
    assert attach(client, "C3", "C2").status_code == 200
    assert attach(client, "C4", "ROOT").status_code == 200
    assert attach(client, "C5", "C4").status_code == 200
    assert attach(client, "C6", "C4").status_code == 200

    before = client.get("/health").json()["counts"]
    assert before["equipment"] == 7
    assert before["assembly_edges"] == 6
    assert before["ownership_versions"] == 7

    r = transfer(client, "ROOT", ALICE, BOB)
    assert r.status_code == 200, r.text

    after = client.get("/health").json()["counts"]
    assert after["transactions"] == before["transactions"] + 1
    assert after["ownership_versions"] == before["ownership_versions"] + 1  # 仅根 +1
    assert after["assembly_edges"] == before["assembly_edges"]                # 边零改动

    q = query_chain(client, "C3", r.json()["txn_no"]).json()
    assert [n["eq_id"] for n in q["chain"]] == ["ROOT", "C1", "C2", "C3"]
    assert q["holder"] == BOB
    q6 = query_chain(client, "C6", r.json()["txn_no"]).json()
    assert [n["eq_id"] for n in q6["chain"]] == ["ROOT", "C4", "C6"]
    assert q6["holder"] == BOB


def test_reattach_after_detach_versioned_edges(client: TestClient):
    """拆出闭边后可以重新装入；历史时点链按边的生效区间正确还原。"""
    synth(client, "R", ALICE)
    synth(client, "A", ALICE)
    synth(client, "B", ALICE)
    t1 = attach(client, "A", "R", ALICE).json()
    t2 = attach(client, "B", "A", ALICE).json()
    d = detach(client, "A", ALICE).json()          # A（含 B）拆出，成为新根
    t3 = attach(client, "A", "R", ALICE).json()    # 重新装回 R

    # 拆出那笔之后：B 的链是 A -> B，根 A，持有人 Alice
    q_det = query_chain(client, "B", d["txn_no"]).json()
    assert [n["eq_id"] for n in q_det["chain"]] == ["A", "B"]
    assert q_det["root_eq_id"] == "A"
    assert q_det["holder"] == ALICE

    # 重新装配那笔之后：链恢复 R -> A -> B
    q_re = query_chain(client, "B", t3["txn_no"]).json()
    assert [n["eq_id"] for n in q_re["chain"]] == ["R", "A", "B"]

    # 更早的装配时点仍然可查（第一条边的历史未被覆盖）
    q_old = query_chain(client, "B", t2["txn_no"]).json()
    assert [n["eq_id"] for n in q_old["chain"]] == ["R", "A", "B"]

    # 当前状态一致
    cur = client.get("/api/equipment/B").json()
    assert cur["current_root_eq_id"] == "R"
    assert cur["current_holder"] == ALICE

    # 有效边只有 3 条历史边（两次 A->R + 一次 B->A），但当前有效边为 2 条
    counts = client.get("/health").json()["counts"]
    assert counts["assembly_edges"] == 3


def test_query_old_txn_with_long_ledger_needs_no_replay(client: TestClient):
    t_root = synth(client, "R", ALICE).json()
    t_e = synth(client, "E", ALICE).json()
    t_att = attach(client, "E", "R", ALICE).json()

    # 20 次来回过户，制造很长的归属版本历史
    expected: list[tuple[str, str]] = []
    current = ALICE
    for _ in range(20):
        nxt = BOB if current == ALICE else ALICE
        r = transfer(client, "R", current, nxt)
        assert r.status_code == 200, r.text
        expected.append((r.json()["txn_no"], nxt))
        current = nxt

    # 最早的装配时点：Alice
    q_att = query_chain(client, "E", t_att["txn_no"]).json()
    assert q_att["holder"] == ALICE
    assert [n["eq_id"] for n in q_att["chain"]] == ["R", "E"]

    # 第一次过户后：Bob（直接按版本定位，不重放）
    q_first = query_chain(client, "E", expected[0][0]).json()
    assert q_first["holder"] == BOB

    # 最后一笔后：current
    q_last = query_chain(client, "E", expected[-1][0]).json()
    assert q_last["holder"] == current

    # 中间某笔
    mid_no, mid_owner = expected[9]
    assert query_chain(client, "E", mid_no).json()["holder"] == mid_owner


def test_query_error_cases(client: TestClient):
    synth(client, "EARLY", ALICE)
    late = synth(client, "LATE", ALICE).json()  # TX-00000002

    r = query_chain(client, "EARLY", "TX-99999999")
    assert r.status_code == 404 and error_code(r) == "TXN_NOT_FOUND"

    r = query_chain(client, "NO-SUCH-EQ", late["txn_no"])
    assert r.status_code == 404 and error_code(r) == "EQUIPMENT_NOT_FOUND"

    # 用更早的流水查尚未合成的装备
    r = query_chain(client, "LATE", "TX-00000001")
    assert r.status_code == 409 and error_code(r) == "EQUIPMENT_NOT_YET_BOOKED"


def test_validation_errors_are_unified(client: TestClient):
    r = client.post("/api/equipment/synthesize", json={"eq_id": "BAD ID!", "name": "x"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_REQUEST"

    r = client.post("/api/transfer", json={"root_eq_id": "R", "operator": "", "to_address": ALICE})
    assert r.status_code == 422

    r = client.get("/api/query/chain", params={"equipment_id": "R"})  # 缺 txn_no
    assert r.status_code == 422


def test_address_case_insensitive_normalization(client: TestClient):
    # 申报持有人写作 Alice，操作地址用 alice 也能通过同一性核验
    r = synth(client, "EQ-NORM", "Alice", name="归一测试", operator="alice")
    assert r.status_code == 201, r.text
    assert r.json()["result"]["holder"] == "alice"

    # 链上风格大小写混用也归一
    mixed = "0xAbCdEf0000000000000000000000000000000001"
    r2 = synth(client, "EQ-MIX", mixed, operator=mixed.upper())
    assert r2.status_code == 201, r2.text
    assert r2.json()["result"]["holder"] == mixed.lower()

    r3 = transfer(client, "EQ-NORM", "ALICE", "bob")
    assert r3.status_code == 200, r3.text
    assert r3.json()["result"]["holder"] == "bob"


def test_ledger_listing_and_txn_detail(client: TestClient):
    t = synth(client, "EQ-L", ALICE).json()
    lst = client.get("/api/transactions?limit=10").json()
    assert lst["total"] == 1 and lst["items"][0]["txn_no"] == t["txn_no"]
    detail = client.get(f"/api/transactions/{t['txn_no']}").json()["transaction"]
    assert detail["type"] == "SYNTHESIZE"
    assert detail["payload"]["eq_id"] == "EQ-L"
    assert client.get("/api/equipment").json()["total"] == 1


def test_persistence_survives_restart(tmp_path, monkeypatch):
    """模拟容器重启：关闭旧 app 的所有连接，用新 app 打开同一个 SQLite 文件。"""
    db_file = tmp_path / "nft-restart.db"
    monkeypatch.setenv("NFT_DB_PATH", str(db_file))

    app1 = create_app()
    with TestClient(app1) as c1:
        synth(c1, "EQ-ROOT", ALICE, "战甲")
        synth(c1, "EQ-CHILD", ALICE, "核心")
        a = attach(c1, "EQ-CHILD", "EQ-ROOT", ALICE)
        tr = transfer(c1, "EQ-ROOT", ALICE, BOB)
        txn_at_transfer = tr.json()["txn_no"]
        txn_at_attach = a.json()["txn_no"]
        assert db_file.exists()

    # “重启”：全新应用实例、全新连接，数据文件原样保留
    app2 = create_app()
    with TestClient(app2) as c2:
        h = c2.get("/health").json()
        assert h["counts"]["equipment"] == 2
        assert h["counts"]["transactions"] == 4  # 2 synth + 1 attach + 1 transfer

        q = c2.get("/api/query/chain",
                   params={"equipment_id": "EQ-CHILD", "txn_no": txn_at_transfer}).json()
        assert [n["eq_id"] for n in q["chain"]] == ["EQ-ROOT", "EQ-CHILD"]
        assert q["holder"] == BOB

        q_old = c2.get("/api/query/chain",
                       params={"equipment_id": "EQ-CHILD", "txn_no": txn_at_attach}).json()
        assert q_old["holder"] == ALICE

        # 重启后仍可继续操作（Bob 拆出）
        d = detach(c2, "EQ-CHILD", BOB)
        assert d.status_code == 200, d.text
        assert d.json()["result"]["holder"] == BOB
