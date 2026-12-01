#!/usr/bin/env python3
"""End-to-end demo against a running bridge server (default http://127.0.0.1:8000).

Scenarios
---------
1. Forward transfer chain-a -> chain-b (lock TKA, mint TKB) with a LOST receipt:
   the receipt call is skipped on purpose. Both chains keep advancing blocks
   and sending other orders, then the missing receipt is re-sent and the
   order completes (idempotent duplicate is demonstrated too).
2. Round-trip redeem: received TKB is burned on chain-b, TKA unlocked on
   chain-a, proving assets received can immediately fund the next order.
3. Timeout refund: an order whose receive message is lost passes its
   deadline; the destination issues a non-arrival proof and the source
   chain refunds the locked assets. Replaying the refund credits once.

Usage:
    python scripts/demo_lost_receipt.py [base_url]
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


def main() -> None:
    print("=" * 70)
    print("DUAL-CHAIN SINGLE BRIDGE DEMO (lost receipt + round-trip + refund)")
    print("=" * 70)
    call("GET", "/health")

    # ------------------------------------------------------------- 0. funding
    call("POST", "/chains/chain-a/faucet",
         {"account": "alice", "amount": 1000})
    assert balance("chain-a", "alice") == 1000

    # ------------------------------------------- 1. forward transfer, receipt lost
    print("\n--- 1) chain-a -> chain-b, receipt deliberately lost ---")
    order1 = call("POST", "/chains/chain-a/orders", {
        "sender": "alice", "receiver": "bob", "amount": 100,
        "dest_chain": "chain-b", "deadline_block": 50,
    }, expect=201)
    oid1 = order1["order_id"]
    assert balance("chain-a", "alice") == 900  # locked at send time

    recv_payload = {
        "order_id": oid1, "sender": "alice", "receiver": "bob",
        "src_chain": "chain-a", "amount": 100, "deadline_block": 50,
    }
    call("POST", "/chains/chain-b/receive", recv_payload)
    assert balance("chain-b", "bob") == 100  # mapped TKB minted

    # *** SIMULATED LOST RECEIPT: we simply never call /receipts here. ***
    # Meanwhile both chains independently advance and take new orders.
    call("POST", "/chains/chain-a/blocks/advance", params={"steps": 7})
    call("POST", "/chains/chain-b/blocks/advance", params={"steps": 9})

    order2 = call("POST", "/chains/chain-a/orders", {
        "sender": "alice", "receiver": "bob", "amount": 20,
        "dest_chain": "chain-b", "deadline_block": 80,
    }, expect=201)
    call("POST", "/chains/chain-b/receive", {
        "order_id": order2["order_id"], "sender": "alice", "receiver": "bob",
        "src_chain": "chain-a", "amount": 20, "deadline_block": 80,
    })
    assert balance("chain-b", "bob") == 120

    # Re-send the LOST receipt (message replay after delay).
    receipt = {"order_id": oid1, "dest_chain": "chain-b", "status": "delivered"}
    call("POST", "/chains/chain-a/receipts", receipt)
    # Duplicate replay posts only once.
    dup = call("POST", "/chains/chain-a/receipts", receipt)
    assert dup["status"] == "duplicate"
    call("GET", f"/chains/chain-a/orders/{oid1}")

    # --------------------------------------------- 2. round-trip redeem (兑回)
    print("\n--- 2) bob redeems TKB back to TKA (burn -> unlock) ---")
    back = call("POST", "/chains/chain-b/orders", {
        "sender": "bob", "receiver": "alice", "amount": 120,
        "dest_chain": "chain-a", "deadline_block": 90,
    }, expect=201)
    assert back["action"] == "burned"
    call("POST", "/chains/chain-a/receive", {
        "order_id": back["order_id"], "sender": "bob", "receiver": "alice",
        "src_chain": "chain-b", "amount": 120, "deadline_block": 90,
    })
    # alice gets original tokens back: 900 - 20 (still locked for order2) + 120
    assert balance("chain-a", "alice") == 1000
    assert balance("chain-b", "bob") == 0
    call("POST", "/chains/chain-b/receipts",
         {"order_id": back["order_id"], "dest_chain": "chain-a",
          "status": "delivered"})

    # -------------------------------------------------- 3. timeout + refund
    print("\n--- 3) lost receive -> deadline passes -> non-arrival -> refund ---")
    order3 = call("POST", "/chains/chain-a/orders", {
        "sender": "alice", "receiver": "carol", "amount": 55,
        "dest_chain": "chain-b", "deadline_block": 30,
    }, expect=201)
    oid3 = order3["order_id"]
    before = balance("chain-a", "alice")
    # Destination knows the deadline even though the receive never arrives.
    call("POST", "/chains/chain-b/orders/register",
         {"order_id": oid3, "deadline_block": 30})
    # *** receive message lost: no /receive call for oid3 ***

    # Attestation before deadline is refused.
    call("POST", "/chains/chain-b/attestations/non-arrival",
         {"order_id": oid3, "dest_chain": "chain-b"}, expect=409)
    # Refund without proof is refused.
    call("POST", "/chains/chain-a/refunds",
         {"order_id": oid3, "non_arrival_proof": {}}, expect=422)

    # Advance chain-b past the deadline.
    call("POST", "/chains/chain-b/blocks/advance", params={"steps": 40})
    proof = call("POST", "/chains/chain-b/attestations/non-arrival",
                 {"order_id": oid3, "dest_chain": "chain-b"})
    refund = call("POST", "/chains/chain-a/refunds",
                  {"order_id": oid3, "non_arrival_proof": proof})
    assert refund["status"] == "refunded" and refund["refunded_amount"] == 55
    assert balance("chain-a", "alice") == before + 55
    # Replayed refund never double-credits.
    again = call("POST", "/chains/chain-a/refunds",
                 {"order_id": oid3, "non_arrival_proof": proof})
    assert again["status"] == "duplicate"
    assert balance("chain-a", "alice") == before + 55

    # ------------------------------------------------------------- invariants
    print("\n--- audit ---")
    call("GET", "/chains/chain-a/audit")
    call("GET", "/chains/chain-b/audit")
    print("\nALL DEMO CHECKS PASSED")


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
