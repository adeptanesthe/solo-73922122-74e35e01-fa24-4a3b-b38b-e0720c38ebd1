#!/usr/bin/env python3
"""组合 NFT 整包交割 —— 端到端演示请求脚本（仅用 Python 标准库）。

用法：
    python3 scripts/demo.py [BASE_URL]
    BASE_URL=http://127.0.0.1:8000 python3 scripts/demo.py

脚本会对正在运行的 API 完整走一遍业务故事，并对关键结果做断言：
  合成 -> 装配成三层链 -> 负例（重复装配/成环/跨持有人/冒名操作）
  -> 整包过户 -> 子件禁止直接过户 -> 原持有人旧地址被拒
  -> Bob 拆出 CORE（含下属 GEM，归属拆出前持有人 Bob）
  -> CORE 包再过户给 Carol
  -> 交割员凭 GEM + 四笔流水核对“当时归谁”

每次运行使用带时间戳的装备号，因此可对同一个已运行的服务反复执行；
退出码 0 表示全部断言通过。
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

    print("\n" + "=" * 78)
    if FAILURES:
        print(f"DEMO RESULT: FAIL —— {len(FAILURES)} 项断言未通过（共 {CHECKS} 项）")
        for msg in FAILURES:
            print(f"  - {msg}")
        return 1
    print(f"DEMO RESULT: PASS —— 全部 {CHECKS} 项断言通过")
    print("重启容器后可用同一组 GET /api/query/chain 请求复查（SQLite 持久卷）。")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断")
        sys.exit(130)
