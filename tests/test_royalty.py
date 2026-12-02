"""待分版税分账与离线领款自测。

覆盖题目全部关键语义：
- 整包过户可填 royalty_amount（最小单位正整数），不填照常；
- 成交入账时按包内装备均分（根件算一份），尾差按装备号升序每件补一；
- 按各件期初持有人地址合计；
- 凭地址 + 成交流水领款，回执给出实领额；
- 同一地址重送同笔只取原回执；零额退回且账面照旧；
- 成交后拆包 / 转售 / 重启不改变该笔分账；
- 分摊期间装拆、过户照常；带版税过户的新增记录数与包内件数无关。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

ALICE = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
BOB = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
CAROL = "0xcccccccccccccccccccccccccccccccccccccccc"
ERIN = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
MERCHANT = "0xffffffffffffffffffffffffffffffffffffffff"
BUYER = "0x9999999999999999999999999999999999999999"
DEAD = "0xdddddddddddddddddddddddddddddddddddddddd"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NFT_DB_PATH", str(tmp_path / "royalty-test.db"))
    app = create_app()
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- 辅助

def synth(client: TestClient, eq_id: str, holder: str, name: str | None = None):
    return client.post(
        "/api/equipment/synthesize",
        json={"eq_id": eq_id, "name": name or f"装备-{eq_id}",
              "initial_holder": holder, "operator": holder},
    )


def transfer(client: TestClient, root: str, operator: str, to: str, **extra):
    body = {"root_eq_id": root, "operator": operator, "to_address": to}
    body.update(extra)
    return client.post("/api/transfer", json=body)


def attach(client: TestClient, child: str, parent: str, operator: str = MERCHANT):
    return client.post("/api/assembly/attach",
                       json={"child_eq_id": child, "parent_eq_id": parent, "operator": operator})


def detach(client: TestClient, eq_id: str, operator: str):
    return client.post("/api/assembly/detach", json={"eq_id": eq_id, "operator": operator})


def claim(client: TestClient, txn_no: str, address: str, **extra):
    body = {"txn_no": txn_no, "address": address}
    body.update(extra)
    return client.post("/api/royalty/claim", json=body)


def error_code(resp) -> str:
    return resp.json()["error"]["code"]


def build_mixed_package(client: TestClient, members: list[tuple[str, str]],
                        root: str, owner: str = MERCHANT) -> None:
    """合成若干不同期初持有人的装备，各自先过户给打包方 owner，再以 root 为根装配成星型包。

    members 顺序任意；root 必须是 members 中的装备号。装配要求双方当前持有人相同，
    所以先把每件都过户给 owner。
    """
    for eq_id, holder in members:
        r = synth(client, eq_id, holder)
        assert r.status_code == 201, r.text
        r = transfer(client, eq_id, holder, owner)
        assert r.status_code == 200, r.text
    for eq_id, _ in members:
        if eq_id != root:
            r = attach(client, eq_id, root, owner)
            assert r.status_code == 200, r.text


# ---------------------------------------------------------------- 分账算法

def test_tail_allocation_and_aggregation_by_initial_holder(client: TestClient):
    # 5 件、4 个期初持有人；装备号零填充，升序即 01..05。
    members = [
        ("EQ-ROY-01", ALICE),  # 根件；升序第 1，吃到尾差
        ("EQ-ROY-02", ALICE),  # 升序第 2，吃到尾差
        ("EQ-ROY-03", BOB),
        ("EQ-ROY-04", CAROL),
        ("EQ-ROY-05", ERIN),
    ]
    build_mixed_package(client, members, root="EQ-ROY-01")

    r = transfer(client, "EQ-ROY-01", MERCHANT, BUYER, royalty_amount=12)
    assert r.status_code == 200, r.text
    deal_no = r.json()["txn_no"]
    sch = r.json()["royalty"]

    # 12 = 5*2 + 2：每件基础 2，余下 2 单位补升序前两件
    assert sch["member_count"] == 5          # 根件也算一份
    assert sch["base_per_item"] == 2
    assert sch["remainder_units"] == 2
    assert sch["tail_eq_ids"] == ["EQ-ROY-01", "EQ-ROY-02"]
    assert [it["eq_id"] for it in sch["items"]] == [f"EQ-ROY-0{i}" for i in range(1, 6)]
    shares = {it["eq_id"]: it["share"] for it in sch["items"]}
    assert shares == {"EQ-ROY-01": 3, "EQ-ROY-02": 3, "EQ-ROY-03": 2,
                      "EQ-ROY-04": 2, "EQ-ROY-05": 2}
    # 根件 EQ-ROY-01 的份额确实计入其期初持有人 Alice
    root_item = sch["items"][0]
    assert root_item["eq_id"] == "EQ-ROY-01" and root_item["initial_holder"] == ALICE

    # 按期初持有人地址合计：Alice 两件 3+3=6，其余各 2
    agg = {b["address"]: b["amount"] for b in sch["by_address"]}
    assert agg == {ALICE: 6, BOB: 2, CAROL: 2, ERIN: 2}
    assert sum(agg.values()) == 12  # 分账守恒

    # 流水快照里也留有版税字段与汇总
    txn = client.get(f"/api/transactions/{deal_no}").json()["transaction"]
    assert txn["type"] == "TRANSFER"
    assert txn["payload"]["royalty_amount"] == 12
    assert txn["result"]["royalty"]["by_address"] == sch["by_address"]

    # 分账方案查询接口与落账快照一致
    deal = client.get(f"/api/royalty/deals/{deal_no}").json()["deal"]
    assert deal["royalty_amount"] == 12
    assert deal["tail_eq_ids"] == ["EQ-ROY-01", "EQ-ROY-02"]
    assert {b["address"]: b["amount"] for b in deal["by_address"]} == agg
    assert all(b["claimed"] is False for b in deal["by_address"])
    assert deal["claimed_total"] == 0 and deal["unclaimed_total"] == 12


def test_remainder_smaller_than_count_produces_zero_holders(client: TestClient):
    # R=3 < n=5：基础份为 0，尾差 3 单位只补升序前 3 件 -> 后两位期初持有人合计为 0。
    members = [
        ("EQ-TAIL-01", ALICE),
        ("EQ-TAIL-02", ALICE),
        ("EQ-TAIL-03", BOB),
        ("EQ-TAIL-04", CAROL),
        ("EQ-TAIL-05", ERIN),
    ]
    build_mixed_package(client, members, root="EQ-TAIL-01")
    r = transfer(client, "EQ-TAIL-01", MERCHANT, BUYER, royalty_amount=3)
    assert r.status_code == 200, r.text
    deal_no = r.json()["txn_no"]
    sch = r.json()["royalty"]
    assert sch["base_per_item"] == 0 and sch["remainder_units"] == 3
    assert sch["tail_eq_ids"] == ["EQ-TAIL-01", "EQ-TAIL-02", "EQ-TAIL-03"]
    # 按各件期初持有人完整合计：Alice 两件尾差 = 2，Bob 一件 = 1；
    # Carol/Erin 的装备未进尾差，合计为 0（仍出现在汇总中，便于离线核对）。
    agg = {b["address"]: b["amount"] for b in sch["by_address"]}
    assert agg == {ALICE: 2, BOB: 1, CAROL: 0, ERIN: 0}
    assert sum(agg.values()) == 3

    before = client.get("/health").json()["counts"]

    # Alice / Bob 正常领款（动作接口统一 200；新回执以 replayed=false 标识）
    ra = claim(client, deal_no, ALICE)
    assert ra.status_code == 200, ra.text
    assert ra.json()["amount"] == 2 and ra.json()["receipt_no"] == "RCPT-00000001"
    assert ra.json()["replayed"] is False
    rb = claim(client, deal_no, BOB)
    assert rb.status_code == 200, rb.text
    assert rb.json()["amount"] == 1 and rb.json()["receipt_no"] == "RCPT-00000002"

    # 实际期初持有人 Carol/Erin 因其装备未进尾差而合计为 0 -> 退回
    for zero_addr in (CAROL, ERIN, DEAD):
        rz = claim(client, deal_no, zero_addr)
        assert rz.status_code == 409, rz.text
        assert error_code(rz) == "ROYALTY_ZERO_ENTITLEMENT"
        assert rz.json()["error"]["details"]["amount"] == 0

    after = client.get("/health").json()["counts"]
    # 3 次零额领款均未产生回执；Alice/Bob 两条成功回执 -> 回执总数恰为 2
    assert after["royalty_claims"] == before["royalty_claims"] + 2
    # 领款不新增分账成交记录（成交在领款前已落一行）
    assert after["royalty_deals"] == before["royalty_deals"] == 1
    lst = client.get("/api/royalty/claims", params={"txn_no": deal_no}).json()
    assert lst["total"] == 2
    # 零额重送仍然拒绝，不会因为重试而落回执
    rz_again = claim(client, deal_no, CAROL)
    assert rz_again.status_code == 409 and error_code(rz_again) == "ROYALTY_ZERO_ENTITLEMENT"
    assert client.get("/api/royalty/claims", params={"txn_no": deal_no}).json()["total"] == 2

    deal = client.get(f"/api/royalty/deals/{deal_no}").json()["deal"]
    assert deal["claimed_total"] == 3 and deal["unclaimed_total"] == 0
    carol_row = next(b for b in deal["by_address"] if b["address"] == CAROL)
    assert carol_row["claimed"] is False and carol_row["receipt_no"] is None


def test_exact_division_has_no_tail(client: TestClient):
    members = [("EQ-EQ-1", ALICE), ("EQ-EQ-2", BOB), ("EQ-EQ-3", CAROL)]
    build_mixed_package(client, members, root="EQ-EQ-1")
    r = transfer(client, "EQ-EQ-1", MERCHANT, BUYER, royalty_amount=9)
    assert r.status_code == 200, r.text
    sch = r.json()["royalty"]
    assert sch["base_per_item"] == 3 and sch["remainder_units"] == 0
    assert sch["tail_eq_ids"] == []
    assert {it["eq_id"]: it["share"] for it in sch["items"]} == {
        "EQ-EQ-1": 3, "EQ-EQ-2": 3, "EQ-EQ-3": 3}
    assert {b["address"]: b["amount"] for b in sch["by_address"]} == {ALICE: 3, BOB: 3, CAROL: 3}


# ---------------------------------------------------------------- 领款回执与幂等

def test_claim_receipt_idempotent_replay_and_lookup(client: TestClient):
    members = [("EQ-ID-01", ALICE), ("EQ-ID-02", ALICE), ("EQ-ID-03", BOB)]
    build_mixed_package(client, members, root="EQ-ID-01")
    # R=5, n=3：base=1、rem=2；升序前两件 EQ-ID-01/EQ-ID-02（均 Alice）各 +1：
    # ID-01=2、ID-02=2、ID-03=1(Bob) -> Alice 合计 4、Bob 1。
    deal_no = transfer(client, "EQ-ID-01", MERCHANT, BUYER, royalty_amount=5).json()["txn_no"]
    r = claim(client, deal_no, ALICE)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["replayed"] is False
    assert body["receipt_no"] == "RCPT-00000001"
    assert body["amount"] == 4
    assert [it["eq_id"] for it in body["receipt"]["items"]] == ["EQ-ID-01", "EQ-ID-02"]
    created_at = body["receipt"]["created_at"]

    # 同一地址重送同笔：大小写归一 + 别名字段，只取原回执
    r2 = client.post("/api/royalty/claim",
                      json={"transaction_no": deal_no, "payee": ALICE.upper()})
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["replayed"] is True
    assert b2["receipt_no"] == "RCPT-00000001"
    assert b2["amount"] == 4
    assert b2["receipt"]["created_at"] == created_at  # 原回执时间不变

    # 回执号查询
    g = client.get("/api/royalty/claims/RCPT-00000001")
    assert g.status_code == 200
    assert g.json()["receipt"]["address"] == ALICE
    assert client.get("/api/royalty/claims/RCPT-NOPE").status_code == 404
    assert error_code(client.get("/api/royalty/claims/RCPT-NOPE")) == "RECEIPT_NOT_FOUND"

    # 台账过滤：该笔只有 1 条回执；按地址过滤同样 1 条
    assert client.get("/api/royalty/claims", params={"txn_no": deal_no}).json()["total"] == 1
    assert client.get("/api/royalty/claims", params={"address": ALICE.upper()}).json()["total"] == 1
    assert client.get("/api/royalty/claims", params={"address": BOB}).json()["total"] == 0

    # Bob 领自己的 1 单位后，该笔全部领完
    rb = claim(client, deal_no, BOB)
    assert rb.status_code == 200 and rb.json()["amount"] == 1
    deal = client.get(f"/api/royalty/deals/{deal_no}").json()["deal"]
    assert deal["claim_count"] == 2 and deal["claimed_total"] == 5 and deal["unclaimed_total"] == 0
    # 重复领 Bob 也只返回原回执
    rb2 = claim(client, deal_no, BOB)
    assert rb2.status_code == 200 and rb2.json()["replayed"] is True
    assert client.get("/api/royalty/claims", params={"txn_no": deal_no}).json()["total"] == 2


def test_claim_plural_path_alias_works(client: TestClient):
    members = [("EQ-AL-01", ALICE), ("EQ-AL-02", BOB)]
    build_mixed_package(client, members, root="EQ-AL-01")
    deal_no = transfer(client, "EQ-AL-01", MERCHANT, BUYER, royalty_amount=2).json()["txn_no"]
    # 复数路径 POST /api/royalty/claims 与主路径等价
    r = client.post("/api/royalty/claims", json={"txn_no": deal_no, "address": ALICE})
    assert r.status_code == 200, r.text
    assert r.json()["amount"] == 1 and r.json()["receipt_no"] == "RCPT-00000001"
    # GET 同路径仍是回执台账
    assert client.get("/api/royalty/claims", params={"txn_no": deal_no}).json()["total"] == 1


def test_claim_error_cases(client: TestClient):
    synth(client, "EQ-X", ALICE)
    plain = transfer(client, "EQ-X", ALICE, BOB).json()["txn_no"]  # 未填版税

    r = claim(client, "TX-99999999", ALICE)
    assert r.status_code == 404 and error_code(r) == "TXN_NOT_FOUND"

    r = claim(client, plain, ALICE)
    assert r.status_code == 409 and error_code(r) == "ROYALTY_NOT_ATTACHED"

    # 请求体校验：缺地址 / 缺流水 / 非法地址 -> 422 统一格式
    assert client.post("/api/royalty/claim", json={"txn_no": plain}).status_code == 422
    assert client.post("/api/royalty/claim", json={"address": ALICE}).status_code == 422
    r = client.post("/api/royalty/claim", json={"txn_no": plain, "address": "bad address!"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"


def test_royalty_amount_validation_and_optionality(client: TestClient):
    synth(client, "EQ-V", ALICE)
    # 不填版税：普通过户成功，且不产生 royalty_deals
    r = transfer(client, "EQ-V", ALICE, BOB)
    assert r.status_code == 200, r.text
    assert r.json()["royalty"] is None
    assert client.get("/health").json()["counts"]["royalty_deals"] == 0

    # 显式 null 同理
    r = transfer(client, "EQ-V", BOB, ALICE, royalty_amount=None)
    assert r.status_code == 200
    assert client.get("/health").json()["counts"]["royalty_deals"] == 0

    # 0 / 负数 / 布尔 -> 422，且失败请求不落任何流水
    total_before = client.get("/api/transactions?limit=1").json()["total"]
    for bad in (0, -1, True):
        r = transfer(client, "EQ-V", ALICE, BOB, royalty_amount=bad)
        assert r.status_code == 422, (bad, r.text)
        assert r.json()["error"]["code"] == "INVALID_REQUEST"
    assert client.get("/api/transactions?limit=1").json()["total"] == total_before

    # 别名 royalty 可用于填报
    r = client.post("/api/transfer",
                    json={"root_eq_id": "EQ-V", "operator": ALICE, "to_address": BOB,
                          "royalty": 7})
    assert r.status_code == 200, r.text
    assert r.json()["royalty"]["royalty_amount"] == 7
    assert client.get("/health").json()["counts"]["royalty_deals"] == 1


# ---------------------------------------------------------------- 冻结 / 并发操作 / 重启

def test_split_resale_and_later_assembly_do_not_change_deal(client: TestClient):
    members = [
        ("EQ-FRZ-01", ALICE),
        ("EQ-FRZ-02", BOB),
        ("EQ-FRZ-03", CAROL),
    ]
    build_mixed_package(client, members, root="EQ-FRZ-01")
    deal_no = transfer(client, "EQ-FRZ-01", MERCHANT, BUYER, royalty_amount=6).json()["txn_no"]
    # 6 = 3*2 均分：每人（按件）2；ALICE 持有根件 01 -> 2，BOB/CAROL 各 2
    expected = {ALICE: 2, BOB: 2, CAROL: 2}

    # 成交后买家拆出 EQ-FRZ-02（Bob 的期初件），再把该子包转售给 Carol
    d = detach(client, "EQ-FRZ-02", BUYER)
    assert d.status_code == 200, d.text
    t = transfer(client, "EQ-FRZ-02", BUYER, CAROL)
    assert t.status_code == 200, t.text

    # 买家把新装备 EQ-FRZ-04（期初 Erin，先过户给买家）装进根包 —— 成交后新增成员
    synth(client, "EQ-FRZ-04", ERIN)
    assert transfer(client, "EQ-FRZ-04", ERIN, BUYER).status_code == 200
    assert attach(client, "EQ-FRZ-04", "EQ-FRZ-01", BUYER).status_code == 200

    # 原成交分账方案一成不变（仍是 3 件、原合计）
    deal = client.get(f"/api/royalty/deals/{deal_no}").json()["deal"]
    assert deal["member_count"] == 3
    assert {b["address"]: b["amount"] for b in deal["by_address"]} == expected

    # 拆包/转售/新增装配之后，各期初持有人仍按原成交领款
    for addr, amt in expected.items():
        r = claim(client, deal_no, addr)
        assert r.status_code == 200, r.text
        assert r.json()["amount"] == amt


def test_royalty_write_volume_constant_in_package_size(client: TestClient):
    # 7 件 / 6 边的大包带版税过户：只新增 1 条流水 + 1 条归属版本 + 1 条 royalty_deals
    synth(client, "ROOT", ALICE)
    for k in range(1, 7):
        assert synth(client, f"RC{k}", ALICE).status_code == 201
    assert attach(client, "RC1", "ROOT", ALICE).status_code == 200
    assert attach(client, "RC2", "RC1", ALICE).status_code == 200
    assert attach(client, "RC3", "RC2", ALICE).status_code == 200
    assert attach(client, "RC4", "ROOT", ALICE).status_code == 200
    assert attach(client, "RC5", "RC4", ALICE).status_code == 200
    assert attach(client, "RC6", "RC4", ALICE).status_code == 200

    before = client.get("/health").json()["counts"]
    r = transfer(client, "ROOT", ALICE, BOB, royalty_amount=100)
    assert r.status_code == 200, r.text
    after = client.get("/health").json()["counts"]
    assert after["transactions"] == before["transactions"] + 1
    assert after["ownership_versions"] == before["ownership_versions"] + 1
    assert after["assembly_edges"] == before["assembly_edges"]
    assert after["royalty_deals"] == before["royalty_deals"] + 1  # 仅一行分账成交
    assert after["royalty_claims"] == before["royalty_claims"]

    deal_no = r.json()["txn_no"]
    deal = client.get(f"/api/royalty/deals/{deal_no}").json()["deal"]
    assert deal["member_count"] == 7  # 根 + 6 子件
    # 100 = 7*14 + 2 -> 升序前两件 ROOT? 装备号升序：RC1..RC6 < ROOT（R < R? 比较 "RC" vs "RO"：C < O，所以 RC1..RC6 在前，ROOT 最后）
    # 尾差补 RC1、RC2；根 ROOT 得基础 14（根确实算一份）
    shares = {it["eq_id"]: it["share"] for it in deal["items"]}
    assert shares["ROOT"] == 14
    assert shares["RC1"] == 15 and shares["RC2"] == 15
    assert shares["RC3"] == shares["RC4"] == shares["RC5"] == shares["RC6"] == 14
    assert sum(shares.values()) == 100


def test_royalty_claim_survives_restart_and_replay_returns_original(tmp_path, monkeypatch):
    db_file = tmp_path / "royalty-restart.db"
    monkeypatch.setenv("NFT_DB_PATH", str(db_file))

    app1 = create_app()
    with TestClient(app1) as c1:
        members = [("EQ-RS-01", ALICE), ("EQ-RS-02", BOB), ("EQ-RS-03", ALICE)]
        build_mixed_package(c1, members, root="EQ-RS-01")
        deal_no = transfer(c1, "EQ-RS-01", MERCHANT, BUYER, royalty_amount=10).json()["txn_no"]
        # 10 = 3*3+1 -> 尾差补升序首件 EQ-RS-01(Alice)：RS-01=4, RS-02=3(BOB), RS-03=3(ALICE)
        # Alice 合计 4+3=7，Bob 3
        r = claim(c1, deal_no, ALICE)
        assert r.status_code == 200, r.text
        receipt_no = r.json()["receipt_no"]
        assert r.json()["amount"] == 7
        created_at = r.json()["receipt"]["created_at"]

    # “重启”：全新 app / 连接打开同一 SQLite 文件
    app2 = create_app()
    with TestClient(app2) as c2:
        counts = c2.get("/health").json()["counts"]
        assert counts["royalty_deals"] == 1 and counts["royalty_claims"] == 1

        # 分账方案仍在，金额不变
        deal = c2.get(f"/api/royalty/deals/{deal_no}").json()["deal"]
        assert {b["address"]: b["amount"] for b in deal["by_address"]} == {ALICE: 7, BOB: 3}

        # 重启后 Alice 重送同笔 -> 原回执（同号、同额、同时间）
        r = claim(c2, deal_no, ALICE.upper())
        assert r.status_code == 200, r.text
        assert r.json()["replayed"] is True
        assert r.json()["receipt_no"] == receipt_no
        assert r.json()["amount"] == 7
        assert r.json()["receipt"]["created_at"] == created_at

        # Bob 重启后首次领款成功，回执序号接续
        rb = claim(c2, deal_no, BOB)
        assert rb.status_code == 200, rb.text
        assert rb.json()["receipt_no"] == "RCPT-00000002" and rb.json()["amount"] == 3

        # 回执台账持久
        lst = c2.get("/api/royalty/claims", params={"txn_no": deal_no}).json()
        assert lst["total"] == 2


def test_multiple_royalty_deals_are_independent(client: TestClient):
    # 第一笔包：A1(Alice)+A2(Bob)，R=2 -> 每件 1
    build_mixed_package(client, [("EQ-M1-01", ALICE), ("EQ-M1-02", BOB)], root="EQ-M1-01")
    d1 = transfer(client, "EQ-M1-01", MERCHANT, BUYER, royalty_amount=2).json()["txn_no"]

    # 第二笔包：B1(Carol)+B2(Erin)+B3(Carol)，R=4 -> base1 rem1 -> 升序首件 B1(Carol)+1
    build_mixed_package(client, [("EQ-M2-01", CAROL), ("EQ-M2-02", ERIN), ("EQ-M2-03", CAROL)],
                        root="EQ-M2-01")
    d2 = transfer(client, "EQ-M2-01", MERCHANT, BUYER, royalty_amount=4).json()["txn_no"]

    # Alice 只在第一笔有份（1），在第二笔合计为 0
    assert claim(client, d1, ALICE).json()["amount"] == 1
    r = claim(client, d2, ALICE)
    assert r.status_code == 409 and error_code(r) == "ROYALTY_ZERO_ENTITLEMENT"

    # Carol 在第二笔：B1=2（含尾差）+ B3=1 => 3；第一笔她无份
    rc = claim(client, d2, CAROL)
    assert rc.status_code == 200 and rc.json()["amount"] == 3
    r = claim(client, d1, CAROL)
    assert r.status_code == 409 and error_code(r) == "ROYALTY_ZERO_ENTITLEMENT"

    # 两笔的回执互不串号
    assert client.get("/api/royalty/claims", params={"txn_no": d1}).json()["total"] == 1
    assert client.get("/api/royalty/claims", params={"txn_no": d2}).json()["total"] == 1
    assert client.get("/health").json()["counts"]["royalty_deals"] == 2
