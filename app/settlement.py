"""Atomic bilateral settlement (交割) across the two chain ledgers.

A settlement pairs the operator's outbound order (living in one chain's
outbox) with a return order (living in the other chain's outbox) and
settles both in one shot:

  * each payee is credited on its own chain with the order's original
    amount (mint mapped token / unlock original token), exactly as a first
    receive would do;
  * both outbox orders move to ``completed`` together, exactly as delivered
    receipts would do.

Guarantees
----------
Preconditions
    Both orders must be debited and unsettled (outbox status ``locked``),
    neither payee chain may have recorded a receive for its order, and
    neither payee chain may be past the order's deadline block. If any
    check fails the whole group is rejected and NOTHING is written, so the
    other order can still be relayed through the normal receive/receipt
    flow.

Non-blocking wait
    The coordinator needs both chains' writer locks, but it never holds one
    chain's lock while waiting for the other: it try-acquires both and
    backs off, so while a settlement waits for one chain to free up, the
    other chain can still send orders and advance its block height.

Crash atomicity
    Each chain's leg commits together with a ``settlements`` journal row in
    that chain's own SQLite file (legs are committed in a fixed chain
    order). If the process dies mid-settlement, exactly one chain carries
    the journal row; startup recovery finds such half-applied settlements
    and completes the missing leg. After a restart, both legs are either
    done or neither was credited by this settlement.

Idempotency
    Re-sending the same settlement_id with the same order pair returns the
    stored receipt; the same settlement_id with a different pair is
    rejected. After a settlement, late receives/receipts hit the dedup
    markers and refunds are refused (order no longer locked), so no
    belated message can move the ledger again.
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .config import CHAINS
from .db import Ledger, LedgerError, _now

# How long to wait between try-lock rounds, and the overall budget before
# giving up with ``settlement_busy``. While waiting, NO chain lock is held.
POLL_INTERVAL_SECONDS = 0.05
LOCK_WAIT_BUDGET_SECONDS = 10.0


def _canonical_request(settlement_id: str, order_ids: list[str]) -> str:
    """Canonical form of a settlement request for replay/conflict checks."""
    return json.dumps(
        {"settlement_id": settlement_id, "order_ids": sorted(order_ids)},
        sort_keys=True,
    )


class SettlementCoordinator:
    def __init__(self, ledgers: dict[str, Ledger]):
        self.ledgers = ledgers

    # ------------------------------------------------------- locking
    @contextmanager
    def _both_locked(self) -> Iterator[None]:
        """Hold both chains' locks without ever blocking one chain on the other.

        Both locks are try-acquired; if the second is busy the first is
        released immediately and we back off. While waiting, this thread
        holds NO lock, so the other chain keeps accepting sends and block
        advances. Two concurrent settlements cannot deadlock either.
        """
        first = self.ledgers[CHAINS[0]].lock
        second = self.ledgers[CHAINS[1]].lock
        deadline = time.monotonic() + LOCK_WAIT_BUDGET_SECONDS
        while True:
            if first.acquire(blocking=False):
                if second.acquire(blocking=False):
                    break  # both held
                first.release()
            if time.monotonic() >= deadline:
                raise LedgerError(
                    "settlement_busy",
                    "could not get write access on both chains within "
                    f"{LOCK_WAIT_BUDGET_SECONDS:.0f}s; retry the settlement",
                    409,
                )
            time.sleep(POLL_INTERVAL_SECONDS)
        try:
            yield
        finally:
            second.release()
            first.release()

    # ------------------------------------------------------- public API
    def settle(self, settlement_id: str, order_ids: list[str]) -> tuple[dict, bool]:
        """Settle the pair, or replay/conflict on a known settlement_id.

        Returns ``(receipt, created)``; ``created`` is False when the
        settlement was already recorded and the stored receipt is returned.
        """
        canonical = _canonical_request(settlement_id, order_ids)
        with self._both_locked():
            rows = {
                cid: self.ledgers[cid].get_settlement(settlement_id)
                for cid in CHAINS
            }
            if all(rows.values()):
                stored = next(iter(rows.values()))
                if stored["request"] != canonical:
                    raise self._conflict(settlement_id)
                return json.loads(stored["receipt"]), False
            if any(rows.values()):
                # Half-applied by a crashed attempt (startup recovery normally
                # finishes these before serving; complete defensively here).
                stored = rows[CHAINS[0]] or rows[CHAINS[1]]
                if stored["request"] != canonical:
                    raise self._conflict(settlement_id)
                receipt = self._complete_missing_legs(settlement_id, rows)
                return receipt, False
            legs = self._validate(order_ids)
            receipt = self._apply(settlement_id, canonical, legs)
            return receipt, True

    def get(self, settlement_id: str) -> dict[str, Any]:
        """Return the stored settlement receipt (404 if unknown)."""
        for cid in CHAINS:
            ledger = self.ledgers[cid]
            with ledger.lock:
                row = ledger.get_settlement(settlement_id)
            if row:
                receipt = json.loads(row["receipt"])
                return {**receipt, "already_settled": True}
        raise LedgerError(
            "settlement_not_found",
            f"settlement {settlement_id!r} not found",
            404,
        )

    def recover(self) -> list[str]:
        """Complete settlements journaled on exactly one chain (crash recovery).

        Runs at startup before requests are served. Leg application is
        idempotent per chain (a chain applies its leg iff it has no journal
        row yet), so re-running recovery after another crash is safe.
        """
        with self._both_locked():
            per_chain = {
                cid: self.ledgers[cid].list_settlements() for cid in CHAINS
            }
            dangling = (
                set(per_chain[CHAINS[0]]) ^ set(per_chain[CHAINS[1]])
            )
            completed: list[str] = []
            for settlement_id in sorted(dangling):
                rows = {
                    cid: per_chain[cid].get(settlement_id) for cid in CHAINS
                }
                self._complete_missing_legs(settlement_id, rows)
                completed.append(settlement_id)
            return completed

    # ------------------------------------------------------- validation
    def _validate(self, order_ids: list[str]) -> list[tuple[str, dict]]:
        """Resolve and check both orders. Raises before anything is written."""
        legs: list[tuple[str, dict]] = []
        for order_id in order_ids:
            matches = [
                (cid, self.ledgers[cid].get_outbox(order_id)) for cid in CHAINS
            ]
            matches = [(cid, row) for cid, row in matches if row is not None]
            if not matches:
                raise LedgerError(
                    "order_not_found",
                    f"outbox order {order_id!r} not found on either chain",
                    404,
                )
            if len(matches) > 1:
                raise LedgerError(
                    "invalid_pair",
                    f"order {order_id!r} exists on both chains; ambiguous pair",
                    409,
                )
            legs.append((matches[0][0], dict(matches[0][1])))

        if legs[0][0] == legs[1][0]:
            raise LedgerError(
                "invalid_pair",
                "both orders live on "
                f"{legs[0][0]}; a settlement needs one outbound and one "
                "return order (one per chain)",
                422,
            )

        for src_chain, order in legs:
            order_id = order["order_id"]
            dest_chain = order["dest_chain"]
            dest = self.ledgers[dest_chain]
            if order["status"] != "locked":
                raise LedgerError(
                    "order_not_pending",
                    f"order {order_id!r} is {order['status']}; settlement "
                    "requires a debited, unsettled (locked) order",
                    409,
                )
            if dest.has_inbox(order_id) or dest.has_event("receive", order_id):
                raise LedgerError(
                    "order_already_received",
                    f"order {order_id!r} was already received on {dest_chain}; "
                    "the pair can no longer be settled as a group",
                    409,
                )
            height = dest.current_height()
            if height > order["deadline_block"]:
                raise LedgerError(
                    "deadline_passed",
                    f"{dest_chain} block height {height} is past order "
                    f"{order_id!r} deadline block {order['deadline_block']}",
                    409,
                )
        return legs

    # ------------------------------------------------------- apply
    def _apply(
        self,
        settlement_id: str,
        canonical: str,
        legs: list[tuple[str, dict]],
    ) -> dict[str, Any]:
        """Journal + apply both legs in fixed chain order (chain-a first)."""
        receipt = self._build_receipt(settlement_id, legs)
        receipt_json = json.dumps(receipt, sort_keys=True)
        for cid in CHAINS:
            incoming_src, incoming_order = next(
                (src, order) for src, order in legs if order["dest_chain"] == cid
            )
            outgoing_order = next(order for src, order in legs if src == cid)
            incoming = {
                "order_id": incoming_order["order_id"],
                "sender": incoming_order["sender"],
                "receiver": incoming_order["receiver"],
                "src_chain": incoming_src,
                "amount": incoming_order["amount"],
                "deadline_block": incoming_order["deadline_block"],
            }
            self.ledgers[cid].apply_settlement_leg(
                settlement_id=settlement_id,
                request_json=canonical,
                receipt_json=receipt_json,
                incoming=incoming,
                outgoing_id=outgoing_order["order_id"],
            )
        return receipt

    def _build_receipt(
        self, settlement_id: str, legs: list[tuple[str, dict]]
    ) -> dict[str, Any]:
        """Assemble the settlement receipt from the validated orders.

        Block heights are read while both chains' locks are held, so the
        recorded receive blocks are exact.
        """
        orders: dict[str, Any] = {}
        for src_chain, order in legs:
            dest_chain = order["dest_chain"]
            dest = self.ledgers[dest_chain]
            orders[order["order_id"]] = {
                "src_chain": src_chain,
                "dest_chain": dest_chain,
                "sender": order["sender"],
                "receiver": order["receiver"],
                "amount": order["amount"],
                "token": dest.cfg.token,
                "outbox_status": "completed",
                "inbox_status": "delivered",
                "received_block": dest.current_height(),
                "deadline_block": order["deadline_block"],
            }
        return {
            "settlement_id": settlement_id,
            "status": "settled",
            "orders": orders,
            "settled_at": _now(),
        }

    # ------------------------------------------------------- recovery
    def _complete_missing_legs(
        self, settlement_id: str, rows: dict[str, Any]
    ) -> dict[str, Any]:
        """Apply the leg(s) a crashed settlement left unapplied.

        The surviving journal row carries the canonical request and the
        receipt; the missing leg is rebuilt from the (still current) ledger
        state. Recovery runs before the service accepts requests, so block
        heights and order rows are exactly as they were at the crash.
        """
        stored = rows[CHAINS[0]] or rows[CHAINS[1]]
        canonical = stored["request"]
        receipt_json = stored["receipt"]
        receipt = json.loads(receipt_json)
        for cid in CHAINS:
            if rows[cid] is not None:
                continue  # this chain's leg is already durable
            incoming_id = next(
                oid for oid, o in receipt["orders"].items()
                if o["dest_chain"] == cid
            )
            outgoing_id = next(
                oid for oid, o in receipt["orders"].items()
                if o["src_chain"] == cid
            )
            src_chain = receipt["orders"][incoming_id]["src_chain"]
            incoming_row = self.ledgers[src_chain].get_outbox(incoming_id)
            incoming = {
                "order_id": incoming_row["order_id"],
                "sender": incoming_row["sender"],
                "receiver": incoming_row["receiver"],
                "src_chain": src_chain,
                "amount": incoming_row["amount"],
                "deadline_block": incoming_row["deadline_block"],
            }
            self.ledgers[cid].apply_settlement_leg(
                settlement_id=settlement_id,
                request_json=canonical,
                receipt_json=receipt_json,
                incoming=incoming,
                outgoing_id=outgoing_id,
            )
        return receipt

    # ------------------------------------------------------- errors
    @staticmethod
    def _conflict(settlement_id: str) -> LedgerError:
        return LedgerError(
            "settlement_conflict",
            f"settlement {settlement_id!r} was already recorded with a "
            "different order pair; re-send the original pair to fetch its "
            "receipt",
            409,
        )
