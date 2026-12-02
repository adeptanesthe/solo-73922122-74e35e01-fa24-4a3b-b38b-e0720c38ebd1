#!/usr/bin/env python3
"""组合 NFT 整包交割 + 待分版税分账领款 —— 端到端演示请求脚本（仅用 Python 标准库）。

用法：
    python3 scripts/demo.py [BASE_URL]
    BASE_URL=http://127.0.0.1:8000 python3 scripts/demo.py

脚本会对正在运行的 API 完整走一遍业务故事，并对关键结果做断言：
  合成 -> 装配成三层链 -> 负例（重复装配/成环/跨持有人/冒名操作）
  -> 整包过户 -> 子件禁止直接过户 -> 原持有人旧地址被拒
  -> Bob 拆出 CORE（含下属 GEM，归属拆出前持有人 Bob）
  -> CORE 包再过户给 Carol
  -> 交割员凭 GEM + 四笔流水核对“当时归谁”
  -> 第 9 章：混合期初持有人的 5 件组合带 12 单位版税整包出售
     （均分 2/件 + 尾差 2 按装备号升序补 RT-A1/RT-A2，Alice 合计 6）
     -> 成交后拆出 RT-C1 并转售 -> 各期初持有人凭流水领款
     -> Alice 重送只取原回执 -> 零额地址退回且账面不变

每次运行使用带时间戳的装备号，因此可对同一个已运行的服务反复执行；
退出码 0 表示全部断言通过。尾差 R<n 的零持有人边界另见 scripts/royalty_tail_demo.py。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

ALICE = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
BOB = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
CAROL = "0xcccccccccccccccccccccccccccccccccccccccc"
DEAD = "0xdddddddddddddddddddddddddddddddddddddddd"
ERIN = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"   # 版税场景：第五位期初持有人
MERCHANT = "0xffffffffffffffffffffffffffffffffffffffff"  # 版税场景：打包出售的卖方
BUYER = "0x9999999999999999999999999999999999999999"    # 版税场景：整包受让方

RUN = datetime.now(timezone.utc).strftime("%m%d%H%M%S")
PREFIX = f"DEMO{RUN}"  # 装备号前缀，保证可重复运行

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, message: str) -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {message}")
    if not condition:
        FAILURES.append(message)


def base_url() -> str:
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        return sys.argv[1].rstrip("/")
    return os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


BASE = base_url()


def call(method: str, path: str, body: dict | None = None,
          expect: int | tuple[int, ...] = (200, 201)) -> dict:
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    print(f"\n>>> {method} {path}")
    if body is not None:
        print("    REQ " + json.dumps(body, ensure_ascii=False))
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8", errors="replace")
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {"_raw": raw}
    print(f"<<< HTTP {status}")
    print("    RESP " + json.dumps(payload, ensure_ascii=False, indent=2)
          .replace("\n", "\n    "))
    expected = expect if isinstance(expect, tuple) else (expect,)
    check(status in expected, f"{method} {path} 返回 {status}（期望 {expected}）")
    return payload


def wait_for_health(timeout_s: int = 30) -> None:
    print(f"等待服务就绪：{BASE}/health")
    deadline = time.time() + timeout_s
    last_err = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=3) as resp:
                if resp.status == 200:
                    print("服务已就绪：" + resp.read().decode("utf-8"))
                    return
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            time.sleep(1)
    print(f"服务在 {timeout_s}s 内未就绪：{last_err}")
    sys.exit(2)


def chain_ids(view: dict) -> list[str]:
    return [n["eq_id"] for n in view["chain"]]


def main() -> int:
    print("=" * 78)
    print("组合 NFT 整包交割账本 · 端到端演示")
    print(f"目标服务 : {BASE}")
    print(f"运行批次 : {PREFIX}（装备号带批次后缀，可重复运行）")
    print("=" * 78)
    wait_for_health()

    armor = f"{PREFIX}-ARMOR"
    core = f"{PREFIX}-CORE"
    gem = f"{PREFIX}-GEM"
    cloak = f"{PREFIX}-CLOAK"
    ring = f"{PREFIX}-RING"

    # 1) 合成五件装备（期初持有人入账）
    t_armor = call("POST", "/api/equipment/synthesize",
                   {"eq_id": armor, "name": "玄铁战甲", "initial_holder": ALICE, "operator": ALICE}, 201)
    t_core = call("POST", "/api/equipment/synthesize",
                  {"eq_id": core, "name": "能量核心", "initial_holder": ALICE, "operator": ALICE}, 201)
    t_gem = call("POST", "/api/equipment/synthesize",
                 {"eq_id": gem, "name": "星辉宝石", "initial_holder": ALICE, "operator": ALICE}, 201)
    t_cloak = call("POST", "/api/equipment/synthesize",
                   {"eq_id": cloak, "name": "疾风斗篷", "initial_holder": ALICE, "operator": ALICE}, 201)
    t_ring = call("POST", "/api/equipment/synthesize",
                  {"eq_id": ring, "name": "佣兵戒指", "initial_holder": BOB, "operator": BOB}, 201)

    # 2) 装配：ARMOR -> CORE -> GEM；ARMOR -> CLOAK
    a_core = call("POST", "/api/assembly/attach",
                  {"child_eq_id": core, "parent_eq_id": armor, "operator": ALICE})
    a_gem = call("POST", "/api/assembly/attach",
                 {"child_eq_id": gem, "parent_eq_id": core, "operator": ALICE})
    a_cloak = call("POST", "/api/assembly/attach",
                   {"child_eq_id": cloak, "parent_eq_id": armor, "operator": ALICE})
    check(chain_ids(a_gem["result"]) == [armor, core, gem], "装配后 GEM 的链为 ARMOR->CORE->GEM")

    # 3) 负例集合（全部应被拒绝且整笔退回）
    r = call("POST", "/api/assembly/attach",
             {"child_eq_id": core, "parent_eq_id": armor, "operator": ALICE}, 409)
    check(r["error"]["code"] == "CHILD_NOT_OUTERMOST", "重复装配已非最外层的 CORE 被拒")

    r = call("POST", "/api/assembly/attach",
             {"child_eq_id": armor, "parent_eq_id": gem, "operator": ALICE}, 400)
    check(r["error"]["code"] == "CYCLE_DETECTED", "成环装配被拒（CYCLE_DETECTED）")

    r = call("POST", "/api/assembly/attach",
             {"child_eq_id": ring, "parent_eq_id": armor, "operator": BOB}, 403)
    check(r["error"]["code"] == "HOLDER_MISMATCH", "跨持有人装配被拒（HOLDER_MISMATCH）")

    r = call("POST", "/api/transfer",
             {"root_eq_id": armor, "operator": DEAD, "to_address": BOB}, 403)
    check(r["error"]["code"] == "OPERATOR_NOT_HOLDER", "陌生地址冒名过户被拒（OPERATOR_NOT_HOLDER）")

    # 4) Alice 整包过户给 Bob：只写根归属版本
    tr1 = call("POST", "/api/transfer",
               {"root_eq_id": armor, "operator": ALICE, "to_address": BOB})
    check(tr1["result"]["holder"] == BOB, "ARMOR 整包持有人变为 Bob")
    check(all(n["holder"] == BOB for n in tr1["result"]["chain"]), "链上子件随包换主为 Bob")

    r = call("POST", "/api/transfer",
             {"root_eq_id": gem, "operator": BOB, "to_address": CAROL}, 409)
    check(r["error"]["code"] == "NOT_OUTERMOST", "子件 GEM 非最外层，直接过户被拒")

    r = call("POST", "/api/transfer",
             {"root_eq_id": armor, "operator": ALICE, "to_address": CAROL}, 403)
    check(r["error"]["code"] == "OPERATOR_NOT_HOLDER", "原持有人 Alice 的旧地址后续操作被拒")

    cur = call("GET", f"/api/equipment/{armor}")
    check(cur["current_holder"] == BOB, "失败的旧地址过户未改动当前持有人（仍为 Bob）")

    # 5) Bob 拆出 CORE（含下属 GEM）
    d_core = call("POST", "/api/assembly/detach",
                  {"eq_id": core, "operator": BOB})
    check(d_core["result"]["root_eq_id"] == core, "拆出后 CORE 成为新的最外层根")
    check({m["eq_id"] for m in d_core["result"]["package"]["members"]} == {core, gem},
          "拆出包包含 CORE 及其下属 GEM")
    check(d_core["result"]["holder"] == BOB, "拆出件归属拆出前持有人 Bob")

    # 旧包 ARMOR 只剩 ARMOR+CLOAK
    q_old_pkg = call("GET", f"/api/query/chain?equipment_id={armor}&txn_no={d_core['txn_no']}")
    check({m["eq_id"] for m in q_old_pkg["package"]["members"]} == {armor, cloak},
          "拆出后旧包仅剩 ARMOR 与 CLOAK")

    # 6) Bob 把 CORE 包（含 GEM）过户给 Carol
    tr2 = call("POST", "/api/transfer",
               {"root_eq_id": core, "operator": BOB, "to_address": CAROL})
    check(tr2["result"]["holder"] == CAROL, "CORE 整包过户给 Carol")

    # 7) 交割员核对：凭 GEM 装备号 + 四笔流水号查历史
    print("\n" + "=" * 78)
    print(f"交割核对表：装备 {gem} 在各笔入账后的装配链与持有人")
    print("=" * 78)
    history = [
        ("装配 GEM 入 CORE", a_gem["txn_no"], [armor, core, gem], ALICE),
        ("ARMOR 整包过户 Alice->Bob", tr1["txn_no"], [armor, core, gem], BOB),
        ("Bob 拆出 CORE", d_core["txn_no"], [core, gem], BOB),
        ("CORE 整包过户 Bob->Carol", tr2["txn_no"], [core, gem], CAROL),
    ]
    for label, txn_no, expect_chain, expect_holder in history:
        q = call("GET", f"/api/query/chain?equipment_id={gem}&txn_no={txn_no}")
        got_chain = chain_ids(q)
        print(f"\n-- {label} | 流水 {txn_no}")
        print(f"   装配链: {' -> '.join(got_chain)}")
        print(f"   持有人: {q['holder']}")
        check(got_chain == expect_chain, f"{label}：装配链为 {' -> '.join(expect_chain)}")
        check(q["holder"] == expect_holder, f"{label}：持有人为 {expect_holder}")

    # 8) 流水台账总数（本批次外还有历史批次时只校验本批次关键流水可查）
    ledger = call("GET", "/api/transactions?limit=200")
    txn_nos = {item["txn_no"] for item in ledger["items"]}
    for _, txn_no, _, _ in history:
        check(txn_no in txn_nos, f"流水 {txn_no} 可在台账中检索到")

    # 9) 组合出售 + 待分版税：混合期初持有人的 5 件装备 -> 归集给商户 -> 装包
    #    -> 带版税整包过户 -> 拆包/转售 -> 各期初持有人凭流水领款（含尾差与重送）
    print("\n" + "=" * 78)
    print("第 9 章 · 组合 NFT 出售：待分版税均分 + 尾差补一 + 按期初持有人合计 + 拆包后领款")
    print("=" * 78)
    rt_a1 = f"{PREFIX}-RT-A1"
    rt_a2 = f"{PREFIX}-RT-A2"
    rt_b1 = f"{PREFIX}-RT-B1"
    rt_c1 = f"{PREFIX}-RT-C1"
    rt_e1 = f"{PREFIX}-RT-E1"
    rt_members = [
        (rt_a1, ALICE, "版税甲一"),
        (rt_a2, ALICE, "版税甲二"),
        (rt_b1, BOB, "版税乙一"),
        (rt_c1, CAROL, "版税丙一"),
        (rt_e1, ERIN, "版税丁一"),
    ]
    for eq_id, holder, name in rt_members:
        call("POST", "/api/equipment/synthesize",
             {"eq_id": eq_id, "name": name, "initial_holder": holder, "operator": holder}, 201)

    # 各期初持有人先把自己的单件卖给打包商户（此刻每件都是独立最外层根）
    for eq_id, holder, _ in rt_members:
        call("POST", "/api/transfer",
             {"root_eq_id": eq_id, "operator": holder, "to_address": MERCHANT})

    # 商户把 5 件装成以 RT-A1 为根的星型包（根件 RT-A1 本身也算一份）
    for child in (rt_a2, rt_b1, rt_c1, rt_e1):
        call("POST", "/api/assembly/attach",
             {"child_eq_id": child, "parent_eq_id": rt_a1, "operator": MERCHANT})

    # 9.1 商户整包出售给买家，填报待分版税 12（代币最小单位）
    #     n=5：12 = 5*2 + 2 -> 每件基础 2；余下 2 单位按装备号升序补 RT-A1、RT-A2
    royalty_total = 12
    dr = call("POST", "/api/transfer",
              {"root_eq_id": rt_a1, "operator": MERCHANT, "to_address": BUYER,
               "royalty_amount": royalty_total})
    deal_no = dr["txn_no"]
    sch = dr.get("royalty") or {}
    print(f"\n-- 版税成交 {deal_no}：总额 {royalty_total}，分账方案")
    for it in sch.get("items", []):
        print(f"   {it['eq_id']:<22} 期初持有人 {it['initial_holder'][:10]}… "
              f"基础 {it['base_share']} + 尾差 {it['tail_extra']} = {it['share']}")
    print("   按地址合计：" + ", ".join(
        f"{b['address'][:10]}…={b['amount']}" for b in sch.get("by_address", [])))
    check(sch.get("member_count") == 5, "版税分账按成交时点包内 5 件（根件 RT-A1 算一份）")
    check(sch.get("base_per_item") == 2 and sch.get("remainder_units") == 2,
          "尾差算法：12 / 5 每件基础 2，余 2 单位")
    check(sch.get("tail_eq_ids") == [rt_a1, rt_a2],
          "余下 2 单位按装备号升序每件补一：RT-A1、RT-A2")
    agg = {b["address"]: b["amount"] for b in sch.get("by_address", [])}
    check(agg.get(ALICE) == 6, "按期初持有人合计：Alice 两件（3+3）= 6")
    check(agg.get(BOB) == 2 and agg.get(CAROL) == 2 and agg.get(ERIN) == 2,
          "Bob / Carol / Erin 各合计 2")
    check(sum(agg.values()) == royalty_total, "逐件分配合计守恒 = 待分版税总额")

    # 9.2 成交后拆包：买家拆出 RT-C1，再把该子包转售给 Carol —— 该笔分账不动
    d_rt = call("POST", "/api/assembly/detach", {"eq_id": rt_c1, "operator": BUYER})
    check(d_rt["result"]["root_eq_id"] == rt_c1, "成交后买家拆出 RT-C1（拆包照常入账）")
    t_rt = call("POST", "/api/transfer",
                {"root_eq_id": rt_c1, "operator": BUYER, "to_address": CAROL})
    check(t_rt["result"]["holder"] == CAROL, "拆出的 RT-C1 包转售给 Carol（过户照常入账）")
    deal_view = call("GET", f"/api/royalty/deals/{deal_no}")
    agg_after = {b["address"]: b["amount"] for b in deal_view["deal"]["by_address"]}
    check(agg_after == agg, "拆包 + 转售后，仍按该笔成交原方案分账")

    # 9.3 拆包后，各期初持有人凭自己的地址 + 成交流水在离线账本领款
    c_alice = call("POST", "/api/royalty/claim",
                   {"txn_no": deal_no, "address": ALICE})
    check(c_alice.get("amount") == 6 and c_alice.get("receipt_no")
          and c_alice.get("replayed") is False, "Alice 领款回执给出实领额 6（新回执，replayed=false）")
    alice_receipt = c_alice.get("receipt_no")

    # 同一地址重送同笔（大写归一）：只取原回执
    c_alice2 = call("POST", "/api/royalty/claim",
                    {"txn_no": deal_no, "address": ALICE.upper()}, (200,))
    check(c_alice2.get("replayed") is True
          and c_alice2.get("receipt_no") == alice_receipt
          and c_alice2.get("amount") == 6,
          "Alice 重送同笔领款只取原回执（同回执号、同实领额，HTTP 200）")

    c_bob = call("POST", "/api/royalty/claim",
                {"txn_no": deal_no, "address": BOB})
    check(c_bob.get("amount") == 2, "Bob 凭流水领款，实领 2")
    c_carol = call("POST", "/api/royalty/claim",
                   {"txn_no": deal_no, "address": CAROL})
    check(c_carol.get("amount") == 2,
          "Carol 领款实领 2（她虽已转售拿回 RT-C1，版税仍按成交时的期初持有人分账）")
    c_erin = call("POST", "/api/royalty/claim",
                  {"txn_no": deal_no, "address": ERIN})
    check(c_erin.get("amount") == 2, "Erin 凭流水领款，实领 2")

    # 零额地址（与本笔包内装备无关的陌生地址）：退回且账面照旧
    c_zero = call("POST", "/api/royalty/claim",
                  {"txn_no": deal_no, "address": DEAD}, (409,))
    check(c_zero.get("error", {}).get("code") == "ROYALTY_ZERO_ENTITLEMENT",
          "零额领款被退回（409 ROYALTY_ZERO_ENTITLEMENT），不产生回执")
    c_zero2 = call("POST", "/api/royalty/claim",
                   {"txn_no": deal_no, "address": DEAD}, (409,))
    check(c_zero2.get("error", {}).get("code") == "ROYALTY_ZERO_ENTITLEMENT",
          "零额领款重送仍退回，账本无新增回执")

    claims = call("GET", f"/api/royalty/claims?txn_no={deal_no}")
    check(claims.get("total") == 4, "该笔成交共 4 份领款回执（零额请求不落回执）")
    rcpt = call("GET", f"/api/royalty/claims/{alice_receipt}")
    check(rcpt.get("receipt", {}).get("amount") == 6, f"按回执号 {alice_receipt} 可查 Alice 实领 6")

    # 未填版税的过户照常办理，但没有分账可领
    plain = call("POST", "/api/transfer",
                 {"root_eq_id": rt_a1, "operator": BUYER, "to_address": BUYER})
    c_none = call("POST", "/api/royalty/claim",
                  {"txn_no": plain["txn_no"], "address": ALICE}, (409,))
    check(c_none.get("error", {}).get("code") == "ROYALTY_NOT_ATTACHED",
          "未填版税的过户照常办理；对其领款返回 ROYALTY_NOT_ATTACHED")

    print("\n" + "=" * 78)
    if FAILURES:
        print(f"DEMO RESULT: FAIL —— {len(FAILURES)} 项断言未通过（共 {CHECKS} 项）")
        for msg in FAILURES:
            print(f"  - {msg}")
        return 1
    print(f"DEMO RESULT: PASS —— 全部 {CHECKS} 项断言通过")
    print("重启容器后可用同一组 GET /api/query/chain 与 GET /api/royalty/deals/... 请求复查"
          "（SQLite 持久卷；领款回执同样持久，重送仍只取原回执）。")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断")
        sys.exit(130)
