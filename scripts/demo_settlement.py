#!/usr/bin/env python3
"""Bilateral settlement (交割) demo against a running bridge server.

Scenario
--------
The bridge operator holds one outbound order (chain-a -> chain-b) and one
return order (chain-b -> chain-a). Instead of relaying two receives and two
receipts, a single POST /settlements settles the pair atomically: both
payees are credited on their own chains and both payment orders are
completed together. The demo then shows:

  * idempotent replay of the same settlement id (receipt, no double credit);
  * a settlement id reused with different orders is rejected;
  * late receives / receipts / refunds can no longer move the ledger;
  * a second pair where a normal receive lands first: the settlement is
    rejected as a group and the other order still relays normally.

Usage:
    python scripts/demo_settlement.py [base_url]
"""
from __future__ import annotations

import json
import sys
import time

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, json_body: dict | None = None,
         params: dict | None = None, expect: int = 200) -> dict:
    r = httpx.request(method, f"{BASE}{path}", json=json_body, params=params,
                      timeout=10)
    tag = f"{method} {path}"
    assert r.status_code == expect, f"{tag} -> {r.status_code}: {r.text}"
    data = r.json() if r.content else {}
    print(f"\n>>> {tag}")
    if json_body:
        print(f"    body: {json.dumps(json_body, ensure_ascii=False)}")
    print(f"    {r.status_code}: {json.dumps(data, ensure_ascii=False)}")
    return data


def balance(chain: str, account: str) -> int:
    return call("GET", f"/chains/{chain}/accounts/{account}")["balance"]


def send(chain: str, sender: str, receiver: str, amount: int,
         deadline: int, dest: str) -> dict:
    order = call("POST", f"/chains/{chain}/orders", {
        "sender": sender, "receiver": receiver, "amount": amount,
        "dest_chain": dest, "deadline_block": deadline,
    }, expect=201)
    order["_sender"], order["_receiver"] = sender, receiver
    return order


def receive_payload(order: dict) -> dict:
    return {
        "order_id": order["order_id"], "sender": order["_sender"],
        "receiver": order["_receiver"], "src_chain": order["chain_id"],
        "amount": order["amount"], "deadline_block": order["deadline_block"],
    }


def main() -> None:
    print("=" * 70)
    print("BILATERAL SETTLEMENT DEMO (交割: outbound + return, atomic)")
    print("=" * 70)
    call("GET", "/health")

    # ------------------------------------------------------- 0. funding
    call("POST", "/chains/chain-a/faucet", {"account": "alice", "amount": 1000})
    funding = send("chain-a", "alice", "bob", 200, deadline=100, dest="chain-b")
    call("POST", "/chains/chain-b/receive", receive_payload(funding))
    assert balance("chain-b", "bob") == 200

    # --------------------- 1. the operator's two orders (debited, unsettled)
    print("\n--- 1) outbound order X (a->b) and return order Y (b->a) ---")
    x = send("chain-a", "alice", "dave", 120, deadline=50, dest="chain-b")
    y = send("chain-b", "bob", "carol", 70, deadline=60, dest="chain-a")
    assert balance("chain-a", "alice") == 680   # 120 locked for X
    assert balance("chain-b", "bob") == 130     # 70 burned for Y

    # ------------------------------------------ 2. one-shot atomic settlement
    print("\n--- 2) POST /settlements settles both legs atomically ---")
    receipt = call("POST", "/settlements", {
        "settlement_id": "stl-demo-1",
        "order_ids": [x["order_id"], y["order_id"]],
    }, expect=201)
    assert receipt["status"] == "settled"
    assert balance("chain-b", "dave") == 120    # payee of X credited (mint)
    assert balance("chain-a", "carol") == 70    # payee of Y credited (unlock)
    for chain, oid in (("chain-a", x["order_id"]), ("chain-b", y["order_id"])):
        got = call("GET", f"/chains/{chain}/orders/{oid}")
        assert got["outbox"]["status"] == "completed"

    # --------------------------------------------- 3. idempotent replay/conflict
    print("\n--- 3) replay same settlement id -> receipt; new pair -> 409 ---")
    again = call("POST", "/settlements", {
        "settlement_id": "stl-demo-1",
        "order_ids": [x["order_id"], y["order_id"]],
    })
    assert again["already_settled"] is True
    assert balance("chain-b", "dave") == 120    # credited once only
    call("GET", "/settlements/stl-demo-1")
    other = send("chain-a", "alice", "dave", 5, deadline=50, dest="chain-b")
    call("POST", "/settlements", {
        "settlement_id": "stl-demo-1",
        "order_ids": [other["order_id"], y["order_id"]],
    }, expect=409)                               # settlement_conflict

    # ----------------------------- 4. belated messages cannot move the ledger
    print("\n--- 4) late receive/receipt/refund after settlement: no-ops ---")
    dup = call("POST", "/chains/chain-b/receive", receive_payload(x))
    assert dup["status"] == "duplicate"
    dup = call("POST", "/chains/chain-a/receipts", {
        "order_id": x["order_id"], "dest_chain": "chain-b", "status": "delivered"})
    assert dup["status"] == "duplicate"
    call("POST", "/chains/chain-a/refunds", {
        "order_id": x["order_id"], "non_arrival_proof": {}}, expect=422)
    assert balance("chain-b", "dave") == 120
    assert balance("chain-a", "carol") == 70

    # -------------------- 5. normal receive first: group rejected, other fine
    print("\n--- 5) receive beats settlement: group rejected, Y still relays ---")
    x2 = send("chain-a", "alice", "dave", 30, deadline=50, dest="chain-b")
    y2 = send("chain-b", "bob", "carol", 20, deadline=60, dest="chain-a")
    call("POST", "/chains/chain-b/receive", receive_payload(x2))  # normal receive
    call("POST", "/settlements", {
        "settlement_id": "stl-demo-2",
        "order_ids": [x2["order_id"], y2["order_id"]],
    }, expect=409)                               # order_already_received
    # the other order is unaffected and relays normally
    recv_y2 = call("POST", "/chains/chain-a/receive", receive_payload(y2))
    assert recv_y2["status"] == "delivered"
    call("POST", "/chains/chain-a/receipts", {
        "order_id": x2["order_id"], "dest_chain": "chain-b", "status": "delivered"})
    call("POST", "/chains/chain-b/receipts", {
        "order_id": y2["order_id"], "dest_chain": "chain-a", "status": "delivered"})

    # ------------------------------------------------------------- invariants
    print("\n--- audit ---")
    call("GET", "/chains/chain-a/audit")
    call("GET", "/chains/chain-b/audit")
    print("\nALL SETTLEMENT DEMO CHECKS PASSED")


if __name__ == "__main__":
    for attempt in range(20):
        try:
            httpx.get(f"{BASE}/health", timeout=2)
            break
        except httpx.TransportError:
            time.sleep(0.5)
    else:
        raise SystemExit(f"server not reachable at {BASE}")
    main()
