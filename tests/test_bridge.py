"""End-to-end style tests for the dual-chain bridge API.

Run:  python -m pytest -v
A fresh temp data directory is used per test, simulating clean ledgers.
"""
from __future__ import annotations

import uuid

import pytest

TEST_DATA_ROOT = "data/_test"
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    """Fresh ledgers in a workspace temp dir per test; lifespan builds state."""
    from app import main
    from fastapi.testclient import TestClient

    data_dir = f"{TEST_DATA_ROOT}/{uuid.uuid4().hex}"
    monkeypatch.setenv("BRIDGE_DATA_DIR", data_dir)
    main.state = None
    with TestClient(main.app) as c:
        yield c


# ------------------------------------------------------------------ helpers
def _faucet(client, chain, account, amount):
    r = client.post(f"/chains/{chain}/faucet", json={"account": account, "amount": amount})
    assert r.status_code == 200, r.text
    return r.json()


def _balance(client, chain, account):
    return client.get(f"/chains/{chain}/accounts/{account}").json()["balance"]


def _advance(client, chain, steps):
    return client.post(f"/chains/{chain}/blocks/advance", params={"steps": steps}).json()


def _send(client, chain, payload):
    r = client.post(f"/chains/{chain}/orders", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def _full_send(client, chain, sender, receiver, amount, deadline, dest_chain):
    resp = _send(client, chain, {
        "sender": sender, "receiver": receiver, "amount": amount,
        "dest_chain": dest_chain, "deadline_block": deadline,
    })
    resp["_sender"] = sender
    resp["_receiver"] = receiver
    return resp


def _relay_receive(client, dest_chain, send_resp, src_chain):
    payload = {
        "order_id": send_resp["order_id"],
        "sender": send_resp["_sender"],
        "receiver": send_resp["_receiver"],
        "src_chain": src_chain,
        "amount": send_resp["amount"],
        "deadline_block": send_resp["deadline_block"],
    }
    r = client.post(f"/chains/{dest_chain}/receive", json=payload)
    assert r.status_code == 200, r.text
    return r.json(), payload


# --------------------------------------------------------------------- tests
def test_health_and_independent_block_heights(client):
    r = client.get("/health")
    assert r.status_code == 200
    info = {c["chain_id"]: c for c in r.json()["chains"]}
    assert info["chain-a"]["token"] == "TKA"
    assert info["chain-b"]["token"] == "TKB"
    assert info["chain-a"]["block_height"] == info["chain-b"]["block_height"] == 0

    _advance(client, "chain-a", 5)
    _advance(client, "chain-b", 2)
    r = client.get("/health").json()
    heights = {c["chain_id"]: c["block_height"] for c in r["chains"]}
    # chains advance independently
    assert heights == {"chain-a": 5, "chain-b": 2}


def test_forward_flow_locks_then_mints_and_receipt_completes(client):
    _faucet(client, "chain-a", "alice", 100)
    order = _full_send(client, "chain-a", "alice", "bob", 30, deadline=10,
                       dest_chain="chain-b")
    assert order["action"] == "locked"
    assert _balance(client, "chain-a", "alice") == 70  # locked immediately

    recv, _ = _relay_receive(client, "chain-b", order, src_chain="chain-a")
    assert recv["status"] == "delivered"
    assert recv["action"] == "minted"
    assert _balance(client, "chain-b", "bob") == 30  # mapped token minted

    # Receipt back to source
    r = client.post("/chains/chain-a/receipts", json={
        "order_id": order["order_id"], "dest_chain": "chain-b", "status": "delivered"})
    assert r.status_code == 200
    assert r.json()["order_status"] == "completed"

    # Source order remains locked (funds back the mapped supply)
    assert _balance(client, "chain-a", "alice") == 70
    audit_a = client.get("/chains/chain-a/audit").json()
    assert audit_a["locked_outbox"] == 0       # completed orders leave locked set
    assert audit_a["completed_outbox"] == 30


def test_received_assets_immediately_usable_for_next_order(client):
    _faucet(client, "chain-a", "alice", 100)
    first = _full_send(client, "chain-a", "alice", "bob", 40, deadline=10,
                       dest_chain="chain-b")
    recv, _ = _relay_receive(client, "chain-b", first, src_chain="chain-a")
    assert recv["status"] == "delivered"
    # bob immediately spends the freshly minted mapped tokens back to chain-a
    second = _full_send(client, "chain-b", "bob", "carol", 40, deadline=20,
                        dest_chain="chain-a")
    assert second["action"] == "burned"
    assert _balance(client, "chain-b", "bob") == 0
    recv2, _ = _relay_receive(client, "chain-a", second, src_chain="chain-b")
    assert recv2["action"] == "unlocked"
    assert recv2["status"] == "delivered"
    assert _balance(client, "chain-a", "carol") == 40


def test_roundtrip_redeem_returns_original_tokens(client):
    """到账后兑回: minted mapped token -> burn -> unlock original."""
    _faucet(client, "chain-a", "alice", 100)
    go = _full_send(client, "chain-a", "alice", "bob", 25, deadline=10,
                    dest_chain="chain-b")
    _relay_receive(client, "chain-b", go, src_chain="chain-a")
    assert _balance(client, "chain-b", "bob") == 25

    # return leg: burn TKB on chain-b
    back = _full_send(client, "chain-b", "bob", "alice", 25, deadline=30,
                      dest_chain="chain-a")
    assert back["action"] == "burned"
    recv, _ = _relay_receive(client, "chain-a", back, src_chain="chain-b")
    assert recv["action"] == "unlocked"
    assert _balance(client, "chain-a", "alice") == 100  # fully redeemed
    assert _balance(client, "chain-b", "bob") == 0

    # receipts on both sides close the orders
    for chain, oid, dest in (
        ("chain-a", go["order_id"], "chain-b"),
        ("chain-b", back["order_id"], "chain-a"),
    ):
        r = client.post(f"/chains/{chain}/receipts",
                        json={"order_id": oid, "dest_chain": dest, "status": "delivered"})
        assert r.json()["order_status"] == "completed"

    # conservation: mapped supply zero, all original tokens back in accounts
    assert client.get("/chains/chain-b/audit").json()["total_account_balance"] == 0
    assert client.get("/chains/chain-a/audit").json()["total_account_balance"] == 100


def test_past_deadline_first_receive_is_rejected(client):
    _faucet(client, "chain-a", "alice", 100)
    order = _full_send(client, "chain-a", "alice", "bob", 30, deadline=5,
                       dest_chain="chain-b")
    # advance destination past the deadline before first receive
    _advance(client, "chain-b", 6)
    recv, payload = _relay_receive(client, "chain-b", order, src_chain="chain-a")
    assert recv["status"] == "rejected"
    assert recv["action"] == "rejected_past_deadline"
    assert _balance(client, "chain-b", "bob") == 0

    # rejected receipt returns assets on the source side
    r = client.post("/chains/chain-a/receipts", json={
        "order_id": order["order_id"], "dest_chain": "chain-b", "status": "rejected"})
    assert r.json()["order_status"] == "rejected"
    assert _balance(client, "chain-a", "alice") == 100

    # re-sending the receive is a no-op, still rejected, no mint
    r2 = client.post("/chains/chain-b/receive", json=payload)
    assert r2.json()["status"] == "duplicate"
    assert _balance(client, "chain-b", "bob") == 0


def test_receive_at_exact_deadline_block_is_accepted(client):
    _faucet(client, "chain-a", "alice", 50)
    order = _full_send(client, "chain-a", "alice", "bob", 10, deadline=3,
                       dest_chain="chain-b")
    _advance(client, "chain-b", 3)  # height == deadline is still allowed
    recv, _ = _relay_receive(client, "chain-b", order, src_chain="chain-a")
    assert recv["status"] == "delivered"


def test_duplicate_receive_and_receipt_post_once(client):
    _faucet(client, "chain-a", "alice", 100)
    order = _full_send(client, "chain-a", "alice", "bob", 20, deadline=10,
                       dest_chain="chain-b")
    _, payload = _relay_receive(client, "chain-b", order, src_chain="chain-a")
    # second identical receive must not mint again
    r = client.post("/chains/chain-b/receive", json=payload)
    assert r.json()["status"] == "duplicate"
    assert _balance(client, "chain-b", "bob") == 20

    receipt = {"order_id": order["order_id"], "dest_chain": "chain-b",
               "status": "delivered"}
    first = client.post("/chains/chain-a/receipts", json=receipt)
    assert first.json()["order_status"] == "completed"
    second = client.post("/chains/chain-a/receipts", json=receipt)
    assert second.json()["status"] == "duplicate"
    # balance unaffected by the repeated receipt
    assert _balance(client, "chain-a", "alice") == 80


def test_lost_receipt_chain_keeps_advancing_and_sending(client):
    """回执传不通: chains still send orders and advance independently."""
    _faucet(client, "chain-a", "alice", 100)
    o1 = _full_send(client, "chain-a", "alice", "bob", 10, deadline=100,
                    dest_chain="chain-b")
    _relay_receive(client, "chain-b", o1, src_chain="chain-a")
    # receipt never delivered -> source stays locked, but life goes on:
    _advance(client, "chain-a", 7)
    _advance(client, "chain-b", 9)
    o2 = _full_send(client, "chain-a", "alice", "bob", 5, deadline=200,
                    dest_chain="chain-b")
    _relay_receive(client, "chain-b", o2, src_chain="chain-a")
    assert _balance(client, "chain-b", "bob") == 15
    # belated receipt for the first order still works
    r = client.post("/chains/chain-a/receipts", json={
        "order_id": o1["order_id"], "dest_chain": "chain-b", "status": "delivered"})
    assert r.json()["order_status"] == "completed"
    listing = client.get("/chains/chain-a/orders").json()
    statuses = {o["order_id"]: o["status"] for o in listing["outbox"]}
    assert statuses[o1["order_id"]] == "completed"
    assert statuses[o2["order_id"]] == "locked"


def test_timeout_refund_requires_non_arrival_proof(client):
    _faucet(client, "chain-a", "alice", 100)
    order = _full_send(client, "chain-a", "alice", "bob", 35, deadline=4,
                       dest_chain="chain-b")
    assert _balance(client, "chain-a", "alice") == 65

    # destination learns the deadline even though the receive message is lost
    reg = client.post("/chains/chain-b/orders/register",
                      json={"order_id": order["order_id"], "deadline_block": 4})
    assert reg.status_code == 200

    # before deadline, no attestation
    _advance(client, "chain-b", 4)
    r = client.post("/chains/chain-b/attestations/non-arrival",
                    json={"order_id": order["order_id"], "dest_chain": "chain-b"})
    assert r.status_code == 409 and r.json()["error"] == "deadline_not_reached"

    # without a proof, refund is rejected
    r = client.post("/chains/chain-a/refunds",
                    json={"order_id": order["order_id"], "non_arrival_proof": {}})
    assert r.status_code == 422 and r.json()["error"] == "bad_proof"

    # past deadline, destination confirms non-arrival
    _advance(client, "chain-b", 1)  # height 5 > deadline 4
    proof = client.post("/chains/chain-b/attestations/non-arrival",
                        json={"order_id": order["order_id"],
                              "dest_chain": "chain-b"}).json()
    assert proof["result"] == "not_arrived"

    refund = client.post("/chains/chain-a/refunds",
                         json={"order_id": order["order_id"],
                               "non_arrival_proof": proof}).json()
    assert refund["status"] == "refunded"
    assert refund["refunded_amount"] == 35
    assert _balance(client, "chain-a", "alice") == 100

    # replaying the refund does not credit twice
    again = client.post("/chains/chain-a/refunds",
                        json={"order_id": order["order_id"],
                              "non_arrival_proof": proof}).json()
    assert again["status"] == "duplicate"
    assert _balance(client, "chain-a", "alice") == 100


def test_proof_refused_when_order_actually_arrived(client):
    _faucet(client, "chain-a", "alice", 100)
    order = _full_send(client, "chain-a", "alice", "bob", 20, deadline=10,
                       dest_chain="chain-b")
    _relay_receive(client, "chain-b", order, src_chain="chain-a")
    _advance(client, "chain-b", 50)
    r = client.post("/chains/chain-b/attestations/non-arrival",
                    json={"order_id": order["order_id"], "dest_chain": "chain-b"})
    assert r.status_code == 409 and r.json()["error"] == "order_arrived"


def test_tampered_proof_is_rejected(client):
    _faucet(client, "chain-a", "alice", 100)
    order = _full_send(client, "chain-a", "alice", "bob", 15, deadline=2,
                       dest_chain="chain-b")
    client.post("/chains/chain-b/orders/register",
                json={"order_id": order["order_id"], "deadline_block": 2})
    _advance(client, "chain-b", 5)
    proof = client.post("/chains/chain-b/attestations/non-arrival",
                        json={"order_id": order["order_id"],
                              "dest_chain": "chain-b"}).json()
    # tamper the amount-bearing deadline
    proof["deadline_block"] = 999
    r = client.post("/chains/chain-a/refunds",
                    json={"order_id": order["order_id"], "non_arrival_proof": proof})
    assert r.status_code == 422 and r.json()["error"] == "bad_proof"
    assert _balance(client, "chain-a", "alice") == 85


def test_mapped_chain_has_no_faucet_and_insufficient_funds(client):
    r = client.post("/chains/chain-b/faucet",
                    json={"account": "bob", "amount": 10})
    assert r.status_code == 400 and r.json()["error"] == "faucet_unsupported"

    r = client.post("/chains/chain-b/orders", json={
        "sender": "bob", "receiver": "alice", "amount": 10,
        "dest_chain": "chain-a", "deadline_block": 10})
    assert r.status_code == 409 and r.json()["error"] == "insufficient_funds"


def test_amount_must_be_positive_integer(client):
    for bad in (0, -5, 1.5, "10"):
        r = client.post("/chains/chain-a/faucet",
                        json={"account": "alice", "amount": bad})
        assert r.status_code == 422, bad


def test_same_chain_transfer_rejected(client):
    _faucet(client, "chain-a", "alice", 50)
    r = client.post("/chains/chain-a/orders", json={
        "sender": "alice", "receiver": "bob", "amount": 10,
        "dest_chain": "chain-a", "deadline_block": 10})
    assert r.status_code == 422 and r.json()["error"] == "bad_dest"
    assert _balance(client, "chain-a", "alice") == 50


def test_order_progress_queryable_on_both_chains(client):
    _faucet(client, "chain-a", "alice", 100)
    order = _full_send(client, "chain-a", "alice", "bob", 12, deadline=10,
                       dest_chain="chain-b")
    _relay_receive(client, "chain-b", order, src_chain="chain-a")
    src = client.get(f"/chains/chain-a/orders/{order['order_id']}").json()
    dst = client.get(f"/chains/chain-b/orders/{order['order_id']}").json()
    assert src["outbox"]["status"] == "locked"
    assert dst["inbox"]["status"] == "delivered"
    assert dst["inbox"]["amount"] == 12


def test_durable_across_restart(monkeypatch):
    """Restart: same data dir, pending messages can still be relayed."""
    from app import main
    from fastapi.testclient import TestClient

    data_dir = f"{TEST_DATA_ROOT}/restart-{uuid.uuid4().hex}"
    monkeypatch.setenv("BRIDGE_DATA_DIR", data_dir)

    main.state = None
    with TestClient(main.app) as c:
        _faucet(c, "chain-a", "alice", 60)
        order = _full_send(c, "chain-a", "alice", "bob", 18, deadline=10,
                           dest_chain="chain-b")
        oid = order["order_id"]
        assert _balance(c, "chain-a", "alice") == 42

    # simulate process restart: new lifespan over the same on-disk ledgers
    main.state = None
    with TestClient(main.app) as c:
        # balances and order state survived
        assert _balance(c, "chain-a", "alice") == 42
        got = c.get(f"/chains/chain-a/orders/{oid}").json()
        assert got["outbox"]["status"] == "locked"

        # delayed receive still works after restart
        recv, payload = _relay_receive(c, "chain-b",
                                       {**order, "_sender": "alice", "_receiver": "bob"},
                                       src_chain="chain-a")
        assert recv["status"] == "delivered"
        assert _balance(c, "chain-b", "bob") == 18

        # duplicate receive after restart stays idempotent
        dup = c.post("/chains/chain-b/receive", json=payload).json()
        assert dup["status"] == "duplicate"

        # delayed receipt completes the order
        r = c.post("/chains/chain-a/receipts", json={
            "order_id": oid, "dest_chain": "chain-b", "status": "delivered"})
        assert r.json()["order_status"] == "completed"
