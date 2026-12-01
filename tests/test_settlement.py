"""Tests for the bilateral settlement (交割) API.

Run:  python -m pytest tests/test_settlement.py -v
A fresh temp data directory is used per test, simulating clean ledgers.
"""
from __future__ import annotations

import threading
import time
import uuid

import pytest

TEST_DATA_ROOT = "data/_test"
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    """Fresh ledgers in a workspace temp dir per test; lifespan builds state."""
    from app import main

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
    r = client.post(f"/chains/{chain}/blocks/advance", params={"steps": steps})
    assert r.status_code == 200, r.text
    return r.json()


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


def _receive_payload(order):
    return {
        "order_id": order["order_id"],
        "sender": order["_sender"],
        "receiver": order["_receiver"],
        "src_chain": order["chain_id"],
        "amount": order["amount"],
        "deadline_block": order["deadline_block"],
    }


def _relay_receive(client, dest_chain, order):
    r = client.post(f"/chains/{dest_chain}/receive", json=_receive_payload(order))
    assert r.status_code == 200, r.text
    return r.json()


def _make_pair(client, x_amount=120, y_amount=70, x_deadline=50, y_deadline=60):
    """Create the operator's outbound order X (chain-a -> chain-b) and return
    order Y (chain-b -> chain-a), both debited but not yet received anywhere.

    A separate funding order gives bob the TKB he sends back in Y.
    Balances afterwards: alice 680 TKA, bob 130 TKB, dave 0, carol 0.
    """
    _faucet(client, "chain-a", "alice", 1000)
    funding = _full_send(client, "chain-a", "alice", "bob", 200, deadline=100,
                         dest_chain="chain-b")
    _relay_receive(client, "chain-b", funding)
    x = _full_send(client, "chain-a", "alice", "dave", x_amount,
                   deadline=x_deadline, dest_chain="chain-b")
    y = _full_send(client, "chain-b", "bob", "carol", y_amount,
                   deadline=y_deadline, dest_chain="chain-a")
    return x, y


def _settle(client, settlement_id, order_ids, expect=201):
    r = client.post("/settlements", json={
        "settlement_id": settlement_id, "order_ids": order_ids,
    })
    assert r.status_code == expect, r.text
    return r.json()


# --------------------------------------------------------------------- tests
def test_bilateral_settlement_settles_both_legs(client):
    x, y = _make_pair(client)
    assert _balance(client, "chain-a", "alice") == 680
    assert _balance(client, "chain-b", "bob") == 130

    receipt = _settle(client, "stl-1", [x["order_id"], y["order_id"]])
    assert receipt["status"] == "settled"
    assert receipt["already_settled"] is False
    assert receipt["settlement_id"] == "stl-1"

    # Both payees credited with the orders' original amounts on their chains.
    assert _balance(client, "chain-b", "dave") == 120   # minted TKB
    assert _balance(client, "chain-a", "carol") == 70   # unlocked TKA
    # Senders untouched by the settlement itself.
    assert _balance(client, "chain-a", "alice") == 680
    assert _balance(client, "chain-b", "bob") == 130

    # Receipt carries both orders with the recorded receive blocks.
    leg_x = receipt["orders"][x["order_id"]]
    leg_y = receipt["orders"][y["order_id"]]
    assert leg_x["dest_chain"] == "chain-b" and leg_x["amount"] == 120
    assert leg_x["receiver"] == "dave" and leg_x["token"] == "TKB"
    assert leg_x["outbox_status"] == "completed"
    assert leg_x["inbox_status"] == "delivered" and leg_x["received_block"] == 0
    assert leg_y["dest_chain"] == "chain-a" and leg_y["amount"] == 70
    assert leg_y["receiver"] == "carol" and leg_y["token"] == "TKA"

    # Both payment orders settled together; both payee chains recorded delivery.
    src_x = client.get(f"/chains/chain-a/orders/{x['order_id']}").json()
    src_y = client.get(f"/chains/chain-b/orders/{y['order_id']}").json()
    dst_x = client.get(f"/chains/chain-b/orders/{x['order_id']}").json()
    dst_y = client.get(f"/chains/chain-a/orders/{y['order_id']}").json()
    assert src_x["outbox"]["status"] == "completed"
    assert src_y["outbox"]["status"] == "completed"
    assert dst_x["inbox"]["status"] == "delivered"
    assert dst_y["inbox"]["status"] == "delivered"

    # Conservation: TKA accounts + locked backing == minted TKA;
    # TKB supply == TKA locked+completed backing the mapped token.
    audit_a = client.get("/chains/chain-a/audit").json()
    audit_b = client.get("/chains/chain-b/audit").json()
    assert audit_a["total_account_balance"] == 750
    assert audit_a["locked_outbox"] == 200        # funding order still locked
    assert audit_a["completed_outbox"] == 120     # order X
    assert audit_b["total_account_balance"] == 250


def test_settlement_replay_returns_receipt_and_conflict_rejected(client):
    x, y = _make_pair(client)
    first = _settle(client, "stl-replay", [x["order_id"], y["order_id"]])

    # Identical re-send (and order-swapped re-send) -> stored receipt, no move.
    for pair in ([x["order_id"], y["order_id"]], [y["order_id"], x["order_id"]]):
        again = _settle(client, "stl-replay", pair, expect=200)
        assert again["already_settled"] is True
        assert again["orders"] == first["orders"]
    assert _balance(client, "chain-b", "dave") == 120
    assert _balance(client, "chain-a", "carol") == 70

    # Same settlement id with a different pair is refused.
    other = _full_send(client, "chain-a", "alice", "dave", 5, deadline=50,
                       dest_chain="chain-b")
    r = client.post("/settlements", json={
        "settlement_id": "stl-replay",
        "order_ids": [other["order_id"], y["order_id"]],
    })
    assert r.status_code == 409 and r.json()["error"] == "settlement_conflict"

    # Receipt is queryable; unknown id 404s.
    got = client.get("/settlements/stl-replay")
    assert got.status_code == 200 and got.json()["status"] == "settled"
    assert client.get("/settlements/nope").status_code == 404


def test_receive_first_rejects_settlement_and_other_order_relays_normally(client):
    x, y = _make_pair(client)
    # A normal receive for X lands on chain-b before the settlement arrives.
    recv = _relay_receive(client, "chain-b", x)
    assert recv["status"] == "delivered"

    r = client.post("/settlements", json={
        "settlement_id": "stl-late", "order_ids": [x["order_id"], y["order_id"]],
    })
    assert r.status_code == 409 and r.json()["error"] == "order_already_received"

    # The failed settlement wrote nothing: id unknown, nothing journaled.
    assert client.get("/settlements/stl-late").status_code == 404
    assert _balance(client, "chain-a", "carol") == 0

    # The other order is still relayed through the normal flow.
    recv_y = _relay_receive(client, "chain-a", y)
    assert recv_y["status"] == "delivered"
    assert _balance(client, "chain-a", "carol") == 70
    for chain, oid, dest in (
        ("chain-a", x["order_id"], "chain-b"),
        ("chain-b", y["order_id"], "chain-a"),
    ):
        r = client.post(f"/chains/{chain}/receipts",
                        json={"order_id": oid, "dest_chain": dest,
                              "status": "delivered"})
        assert r.json()["order_status"] == "completed"


def test_refund_first_rejects_settlement_and_other_order_unaffected(client):
    x, y = _make_pair(client, x_deadline=4)
    # X times out on chain-b and is refunded on chain-a before the settlement.
    client.post("/chains/chain-b/orders/register",
                json={"order_id": x["order_id"], "deadline_block": 4})
    _advance(client, "chain-b", 5)
    proof = client.post("/chains/chain-b/attestations/non-arrival",
                        json={"order_id": x["order_id"],
                              "dest_chain": "chain-b"}).json()
    refund = client.post("/chains/chain-a/refunds",
                         json={"order_id": x["order_id"],
                               "non_arrival_proof": proof})
    assert refund.json()["status"] == "refunded"

    r = client.post("/settlements", json={
        "settlement_id": "stl-ref", "order_ids": [x["order_id"], y["order_id"]],
    })
    assert r.status_code == 409 and r.json()["error"] == "order_not_pending"

    # Y is still delivered normally afterwards.
    recv_y = _relay_receive(client, "chain-a", y)
    assert recv_y["status"] == "delivered"
    assert _balance(client, "chain-a", "carol") == 70


def test_settlement_rejected_when_a_deadline_has_passed(client):
    x, y = _make_pair(client, x_deadline=3)
    _advance(client, "chain-b", 4)  # chain-b height 4 > X deadline 3

    r = client.post("/settlements", json={
        "settlement_id": "stl-late-dl", "order_ids": [x["order_id"], y["order_id"]],
    })
    assert r.status_code == 409 and r.json()["error"] == "deadline_passed"
    # Nothing recorded; Y remains relayable.
    assert client.get("/settlements/stl-late-dl").status_code == 404
    assert _relay_receive(client, "chain-a", y)["status"] == "delivered"


def test_late_messages_after_settlement_cannot_move_ledger(client):
    x, y = _make_pair(client)
    _settle(client, "stl-final", [x["order_id"], y["order_id"]])
    snapshot = {
        ("chain-a", "alice"): 680, ("chain-a", "carol"): 70,
        ("chain-b", "bob"): 130, ("chain-b", "dave"): 120,
    }

    # Belated receives hit the dedup markers: duplicate, nothing moves.
    for chain, order in (("chain-b", x), ("chain-a", y)):
        r = client.post(f"/chains/{chain}/receive", json=_receive_payload(order))
        assert r.json()["status"] == "duplicate", r.text
    # Belated receipts likewise.
    for chain, oid, dest in (
        ("chain-a", x["order_id"], "chain-b"),
        ("chain-b", y["order_id"], "chain-a"),
    ):
        r = client.post(f"/chains/{chain}/receipts",
                        json={"order_id": oid, "dest_chain": dest,
                              "status": "delivered"})
        assert r.json()["status"] == "duplicate", r.text
    # No non-arrival proof can be issued anymore (inbox records exist).
    for chain, oid in (("chain-b", x["order_id"]), ("chain-a", y["order_id"])):
        r = client.post(f"/chains/{chain}/attestations/non-arrival",
                        json={"order_id": oid, "dest_chain": chain})
        assert r.status_code == 409 and r.json()["error"] == "order_arrived"
    # Refund attempts are refused (orders are completed, not locked).
    for chain, oid in (("chain-a", x["order_id"]), ("chain-b", y["order_id"])):
        r = client.post(f"/chains/{chain}/refunds",
                        json={"order_id": oid, "non_arrival_proof": {}})
        assert r.status_code == 422

    for (chain, account), expected in snapshot.items():
        assert _balance(client, chain, account) == expected


def test_settlement_rejects_unknown_order_and_same_chain_pair(client):
    x, _ = _make_pair(client)
    r = client.post("/settlements", json={
        "settlement_id": "stl-unknown", "order_ids": [x["order_id"], "ord-nope"],
    })
    assert r.status_code == 404 and r.json()["error"] == "order_not_found"

    other_a = _full_send(client, "chain-a", "alice", "dave", 5, deadline=50,
                         dest_chain="chain-b")
    r = client.post("/settlements", json={
        "settlement_id": "stl-same-chain",
        "order_ids": [x["order_id"], other_a["order_id"]],
    })
    assert r.status_code == 422 and r.json()["error"] == "invalid_pair"

    # Same order twice fails request validation.
    r = client.post("/settlements", json={
        "settlement_id": "stl-dup", "order_ids": [x["order_id"], x["order_id"]],
    })
    assert r.status_code == 422


def test_settlement_crash_midway_recovers_on_restart(monkeypatch):
    """Process dies after chain-a's leg commits but before chain-b's: on
    restart both legs are completed by startup recovery."""
    from app import main

    data_dir = f"{TEST_DATA_ROOT}/crash-{uuid.uuid4().hex}"
    monkeypatch.setenv("BRIDGE_DATA_DIR", data_dir)

    main.state = None
    with TestClient(main.app, raise_server_exceptions=False) as c:
        x, y = _make_pair(c)
        # Simulate a crash: chain-b's leg application blows up after
        # chain-a's leg has already committed.
        def boom(**_kwargs):
            raise RuntimeError("simulated power loss")
        monkeypatch.setattr(
            main.state.ledgers["chain-b"], "apply_settlement_leg", boom
        )
        r = c.post("/settlements", json={
            "settlement_id": "stl-crash",
            "order_ids": [x["order_id"], y["order_id"]],
        })
        assert r.status_code == 500
        # Chain-a's leg is durable; chain-b's never happened.
        assert _balance(c, "chain-a", "carol") == 70
        assert _balance(c, "chain-b", "dave") == 0
        assert c.get(f"/chains/chain-a/orders/{x['order_id']}").json()[
            "outbox"]["status"] == "completed"

    # Restart over the same on-disk ledgers: recovery finishes the pair.
    main.state = None
    with TestClient(main.app) as c:
        assert _balance(c, "chain-b", "dave") == 120      # second leg applied
        assert _balance(c, "chain-a", "carol") == 70      # not credited twice
        assert c.get(f"/chains/chain-b/orders/{y['order_id']}").json()[
            "outbox"]["status"] == "completed"
        assert c.get(f"/chains/chain-b/orders/{x['order_id']}").json()[
            "inbox"]["status"] == "delivered"

        # The operator's retry now fetches the finished receipt.
        replay = _settle(c, "stl-crash", [x["order_id"], y["order_id"]],
                         expect=200)
        assert replay["already_settled"] is True
        assert _balance(c, "chain-b", "dave") == 120
        assert _balance(c, "chain-a", "carol") == 70


def test_settlement_retry_after_transient_failure_completes(client, monkeypatch):
    """If one leg fails transiently, an immediate retry finishes the pair."""
    from app import main

    x, y = _make_pair(client)

    def boom(**_kwargs):
        raise RuntimeError("transient IO error")
    monkeypatch.setattr(
        main.state.ledgers["chain-b"], "apply_settlement_leg", boom
    )
    with pytest.raises(RuntimeError, match="transient IO error"):
        client.post("/settlements", json={
            "settlement_id": "stl-retry",
            "order_ids": [x["order_id"], y["order_id"]],
        })
    assert _balance(client, "chain-b", "dave") == 0

    monkeypatch.undo()  # chain-b healthy again
    retry = _settle(client, "stl-retry", [x["order_id"], y["order_id"]],
                    expect=200)
    assert retry["status"] == "settled"
    assert _balance(client, "chain-b", "dave") == 120
    assert _balance(client, "chain-a", "carol") == 70


def test_settlement_waiting_for_one_chain_leaves_the_other_free(client):
    """While a settlement waits for chain-b's writer lock, chain-a can still
    send orders and advance its block height."""
    from app import main

    x, y = _make_pair(client)
    ledger_b = main.state.ledgers["chain-b"]
    ledger_b.lock.acquire()  # chain-b busy elsewhere; settlement must wait
    result: dict = {}

    def run_settlement():
        r = client.post("/settlements", json={
            "settlement_id": "stl-wait",
            "order_ids": [x["order_id"], y["order_id"]],
        })
        result["status"] = r.status_code
        result["body"] = r.json()

    t = threading.Thread(target=run_settlement, daemon=True)
    try:
        t.start()
        time.sleep(0.3)  # let the settlement start polling for the locks
        # chain-a is not held hostage while the settlement waits on chain-b.
        _advance(client, "chain-a", 2)
        extra = _full_send(client, "chain-a", "alice", "eve", 5, deadline=100,
                           dest_chain="chain-b")
        assert extra["action"] == "locked"
        assert t.is_alive()  # still waiting for chain-b
    finally:
        ledger_b.lock.release()
    t.join(timeout=15)
    assert not t.is_alive(), "settlement did not finish after lock release"
    assert result["status"] == 201, result
    assert result["body"]["status"] == "settled"
    assert _balance(client, "chain-b", "dave") == 120
    assert _balance(client, "chain-a", "carol") == 70
