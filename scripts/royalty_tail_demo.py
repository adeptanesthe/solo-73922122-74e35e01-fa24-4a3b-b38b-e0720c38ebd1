#!/usr/bin/env python3
"""待分版税「尾差分配 + 重送幂等」专项实测脚本（仅用 Python 标准库）。

用法：
    python3 scripts/royalty_tail_demo.py [BASE_URL]
    BASE_URL=http://127.0.0.1:8000 python3 scripts/royalty_tail_demo.py

本脚本专门试跑题目中最容易出错的边界：

  * 包内 n=5 件（根件算一份），待分版税 R=3 个最小单位（R < n）；
  * 每件基础均分 floor(3/5)=0；余下 3 单位按装备号升序每件补 1，
    即升序前 3 件 T-01/T-02/T-03 各得 1，T-04/T-05 得 0；
  * 再按各件期初持有人合计：Alice（T-01+T-02）= 2，Bob（T-03）= 1，
    Carol（T-04）= 0，Erin（T-05）= 0；
  * Alice 领款 -> 回执 RCPT-... 实领 2；同地址重送同笔 -> 200 原回执；
  * Bob 领款 -> 实领 1；Carol/Erin/陌生地址领款 -> 409 零额退回，账面不变；
  * 该笔成交共 2 份回执，claimed_total=3=总额。

装备号带时间戳批次后缀，可对同一服务反复运行；退出码 0 = 全部断言通过。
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
ERIN = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
DEAD = "0xdddddddddddddddddddddddddddddddddddddddd"
MERCHANT = "0xffffffffffffffffffffffffffffffffffffffff"
BUYER = "0x9999999999999999999999999999999999999999"

RUN = datetime.now(timezone.utc).strftime("%m%d%H%M%S")
PREFIX = f"TAIL{RUN}"

CHECKS = 0
FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'PASS' if condition else 'FAIL'}] {message}")
    if not condition:
        FAILURES.append(message)


def base_url() -> str:
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        return sys.argv[1].rstrip("/")
    return os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


BASE = base_url()


def call(method: str, path: str, body: dict | None = None,
         expect: int | tuple[int, ...] = (200, 201)) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    print(f"\n>>> {method} {path}")
    if body is not None:
        print("    REQ " + json.dumps(body, ensure_ascii=False))
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status, raw = resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read().decode("utf-8", errors="replace")
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {"_raw": raw}
    print(f"<<< HTTP {status}")
    print("    RESP " + json.dumps(payload, ensure_ascii=False, indent=2).replace("\n", "\n    "))
    expected = expect if isinstance(expect, tuple) else (expect,)
    check(status in expected, f"{method} {path} 返回 {status}（期望 {expected}）")
    return payload


def wait_for_health(timeout_s: int = 30) -> None:
    print(f"等待服务就绪：{BASE}/health")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=3) as resp:
                if resp.status == 200:
                    print("服务已就绪：" + resp.read().decode("utf-8"))
                    return
        except Exception:  # noqa: BLE001
            time.sleep(1)
    print(f"服务在 {timeout_s}s 内未就绪")
    sys.exit(2)


def main() -> int:
    print("=" * 78)
    print("版税尾差分配 + 重送幂等 · 专项实测（R=3 / n=5，含零额持有人）")
    print(f"目标服务 : {BASE}")
    print(f"运行批次 : {PREFIX}")
    print("=" * 78)
    wait_for_health()

    t01, t02, t03, t04, t05 = (f"{PREFIX}-T-0{i}" for i in range(1, 6))
    members = [
        (t01, ALICE, "尾差甲一（根）"),
        (t02, ALICE, "尾差甲二"),
        (t03, BOB, "尾差乙一"),
        (t04, CAROL, "尾差丙一"),
        (t05, ERIN, "尾差丁一"),
    ]

    for eq_id, holder, name in members:
        call("POST", "/api/equipment/synthesize",
             {"eq_id": eq_id, "name": name, "initial_holder": holder, "operator": holder}, 201)
    for eq_id, holder, _ in members:
        call("POST", "/api/transfer",
             {"root_eq_id": eq_id, "operator": holder, "to_address": MERCHANT})
    for child in (t02, t03, t04, t05):
        call("POST", "/api/assembly/attach",
             {"child_eq_id": child, "parent_eq_id": t01, "operator": MERCHANT})

    deal = call("POST", "/api/transfer",
                {"root_eq_id": t01, "operator": MERCHANT, "to_address": BUYER,
                 "royalty_amount": 3})
    deal_no = deal["txn_no"]
    sch = deal.get("royalty") or {}

    print("\n" + "-" * 78)
    print("尾差分配核对")
    print("-" * 78)
    check(sch.get("member_count") == 5, "包内件数 n=5（根件 T-01 算一份）")
    check(sch.get("base_per_item") == 0, "每件基础均分 floor(3/5)=0")
    check(sch.get("remainder_units") == 3, "尾差单位 rem=3")
    check(sch.get("tail_eq_ids") == [t01, t02, t03],
          "尾差按装备号升序补前 3 件：T-01 < T-02 < T-03")
    share = {it["eq_id"]: it["share"] for it in sch.get("items", [])}
    check(share == {t01: 1, t02: 1, t03: 1, t04: 0, t05: 0},
          f"逐件份额 {share}（前 3 件各 1，后 2 件 0）")
    agg = {b["address"]: b["amount"] for b in sch.get("by_address", [])}
    check(agg == {ALICE: 2, BOB: 1, CAROL: 0, ERIN: 0},
          f"按期初持有人合计 { {k[:10]: v for k, v in agg.items()} }（Alice=2 Bob=1 Carol=0 Erin=0）")

    # 领款 + 重送
    a1 = call("POST", "/api/royalty/claim", {"txn_no": deal_no, "address": ALICE}, (200,))
    check(a1.get("amount") == 2 and a1.get("receipt_no") and a1.get("replayed") is False,
          "Alice 首次领款回执实领 2")
    receipt_no = a1.get("receipt_no")

    a2 = call("POST", "/api/royalty/claim",
              {"txn_no": deal_no, "address": ALICE.upper()}, (200,))
    check(a2.get("replayed") is True and a2.get("receipt_no") == receipt_no
          and a2.get("amount") == 2,
          f"Alice 重送同笔 -> 原回执 {receipt_no}（200，replayed=true）")

    b1 = call("POST", "/api/royalty/claim", {"txn_no": deal_no, "address": BOB}, (200,))
    check(b1.get("amount") == 1, "Bob 首次领款回执实领 1")
    b2 = call("POST", "/api/royalty/claim", {"txn_no": deal_no, "address": BOB}, (200,))
    check(b2.get("receipt_no") == b1.get("receipt_no"), "Bob 重送同样只取原回执")

    # 零额：Carol / Erin 是包内装备的期初持有人但份额合计为 0；陌生地址同样为 0
    for label, addr in (("Carol(零份额期初持有人)", CAROL),
                       ("Erin(零份额期初持有人)", ERIN),
                       ("陌生地址", DEAD)):
        z = call("POST", "/api/royalty/claim", {"txn_no": deal_no, "address": addr}, (409,))
        check(z.get("error", {}).get("code") == "ROYALTY_ZERO_ENTITLEMENT"
              and z.get("error", {}).get("details", {}).get("amount") == 0,
              f"{label} 领款 -> 409 ROYALTY_ZERO_ENTITLEMENT（金额为零则退回）")
        z2 = call("POST", "/api/royalty/claim", {"txn_no": deal_no, "address": addr}, (409,))
        check(z2.get("error", {}).get("code") == "ROYALTY_ZERO_ENTITLEMENT",
              f"{label} 零额重送仍退回，账面照旧")

    receipts = call("GET", f"/api/royalty/claims?txn_no={deal_no}")
    check(receipts.get("total") == 2, "该笔成交只有 2 份回执（Alice/Bob；零额请求不落账）")
    deal_view = call("GET", f"/api/royalty/deals/{deal_no}")["deal"]
    check(deal_view["claimed_total"] == 3 and deal_view["unclaimed_total"] == 0
          and deal_view["claim_count"] == 2,
          "分账成交视图：已领合计 3 = 版税总额，未领 0，回执 2 份")

    print("\n" + "=" * 78)
    if FAILURES:
        print(f"TAIL DEMO RESULT: FAIL —— {len(FAILURES)} 项未通过（共 {CHECKS} 项）")
        for msg in FAILURES:
            print(f"  - {msg}")
        return 1
    print(f"TAIL DEMO RESULT: PASS —— 尾差分配与重送全部 {CHECKS} 项断言通过")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断")
        sys.exit(130)
