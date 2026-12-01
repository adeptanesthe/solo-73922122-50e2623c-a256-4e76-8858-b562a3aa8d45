"""SQLite-backed synthetic ledger for one chain.

Each chain gets its own SQLite database file, so the two chains are fully
independent: either side can keep sending orders and advancing its block
height while messages (receive / receipt) from the other side are delayed
or permanently lost.

State machines
--------------
Outbox (orders created by ``send``):
    locked   -> completed              (delivered receipt arrives)
    locked   -> refunded               (non-arrival proof verified, refund executed)
    locked   -> rejected               (rejected receipt arrives; funds return)

Inbox (orders first accepted by ``receive``):
    delivered / rejected (terminal, recorded once)

Cross-chain messages are made idempotent through a dedup_events table keyed
by (chain_id, event_type, order_id): re-sending a receive or receipt only
posts once, even across process restarts.

Bilateral settlement (交割)
---------------------------
A settlement pairs one outbound order living on one chain with one return
order living on the other chain and settles both atomically: each payee is
credited on its chain and both outbox orders are completed together. Each
ledger keeps its own ``settlements`` journal row (still exactly two SQLite
files): a row's presence means this chain's leg is fully applied, because
the leg effects and the journal row commit in one transaction. A settlement
interrupted by a process crash therefore shows up on exactly one chain and
is completed by startup recovery (see app/settlement.py), so after a
restart both legs are either done or untouched by this settlement.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from .config import ChainConfig

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    name     TEXT PRIMARY KEY,
    balance  INTEGER NOT NULL CHECK (balance >= 0)
);

CREATE TABLE IF NOT EXISTS outbox (
    order_id        TEXT PRIMARY KEY,
    sender          TEXT NOT NULL,
    receiver        TEXT NOT NULL,
    dest_chain      TEXT NOT NULL,
    amount          INTEGER NOT NULL CHECK (amount > 0),
    deadline_block  INTEGER NOT NULL,
    created_block   INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN
                        ('locked','completed','refunded','rejected')),
    proof           TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox (
    order_id        TEXT PRIMARY KEY,
    sender          TEXT NOT NULL,
    receiver        TEXT NOT NULL,
    src_chain       TEXT NOT NULL,
    amount          INTEGER NOT NULL CHECK (amount > 0),
    deadline_block  INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('delivered','rejected')),
    received_block  INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dedup_events (
    chain_id   TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('receive','receipt','refund')),
    order_id   TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chain_id, event_type, order_id)
);

-- Bilateral settlement journal. One row per chain per settlement; the row
-- commits in the same transaction as this chain's leg effects, so its
-- presence is a durable "this leg is done" marker used by crash recovery.
CREATE TABLE IF NOT EXISTS settlements (
    settlement_id TEXT PRIMARY KEY,
    request       TEXT NOT NULL,
    receipt       TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
"""


class LedgerError(Exception):
    """Business rule violation; mapped to HTTP 4xx by the API layer."""

    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Ledger:
    """Thread-safe wrapper around one chain's SQLite database."""

    def __init__(self, cfg: ChainConfig):
        self.cfg = cfg
        self.chain_id = cfg.chain_id
        os.makedirs(os.path.dirname(os.path.abspath(cfg.db_path)), exist_ok=True)
        # check_same_thread=False + our own lock serialises writers.
        self._conn = sqlite3.connect(cfg.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._lock = threading.RLock()
        self._init_schema()

    # ------------------------------------------------------------------ basics
    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('chain_id', ?)",
                (self.chain_id,),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('block_height', '0')"
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('token', ?)",
                (self.cfg.token,),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def lock(self) -> threading.RLock:
        """The ledger's writer lock, exposed for the settlement coordinator.

        The coordinator try-acquires both chains' locks (never holding one
        while waiting on the other) so a settlement can validate and apply
        atomically across the two ledgers.
        """
        return self._lock

    def current_height(self) -> int:
        """Current block height. Caller must hold ``self._lock``."""
        return self._block_height()

    def _meta_get(self, key: str) -> str:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        return row["value"]

    def _block_height(self) -> int:
        return int(self._meta_get("block_height"))

    # ------------------------------------------------------------- accounts
    def balance(self, account: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT name, balance FROM accounts WHERE name=?", (account,)
            ).fetchone()
            return {
                "chain_id": self.chain_id,
                "token": self.cfg.token,
                "account": account,
                "balance": row["balance"] if row else 0,
                "block_height": self._block_height(),
            }

    def faucet(self, account: str, amount: int) -> dict[str, Any]:
        """Mint test tokens. Only available on the original-token chain."""
        if self.cfg.kind != "original":
            raise LedgerError(
                "faucet_unsupported",
                f"{self.chain_id} carries the mapped token {self.cfg.token}; "
                "mapped tokens can only be minted through cross-chain receive",
                400,
            )
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO accounts(name, balance) VALUES(?, ?) "
                "ON CONFLICT(name) DO UPDATE SET balance = balance + excluded.balance",
                (account, amount),
            )
        return self.balance(account)

    def _debit(self, account: str, amount: int) -> None:
        row = self._conn.execute(
            "SELECT balance FROM accounts WHERE name=? ", (account,)
        ).fetchone()
        current = row["balance"] if row else 0
        if current < amount:
            raise LedgerError(
                "insufficient_funds",
                f"account {account!r} balance {current} < required {amount}",
                409,
            )
        self._conn.execute(
            "INSERT INTO accounts(name, balance) VALUES(?, ?) "
            "ON CONFLICT(name) DO UPDATE SET balance = balance - ?",
            (account, amount, amount),
        )

    def _credit(self, account: str, amount: int) -> None:
        self._conn.execute(
            "INSERT INTO accounts(name, balance) VALUES(?, ?) "
            "ON CONFLICT(name) DO UPDATE SET balance = balance + excluded.balance",
            (account, amount),
        )

    # ------------------------------------------------------------ blocks
    def advance_block(self, steps: int) -> dict[str, Any]:
        if not isinstance(steps, int) or isinstance(steps, bool) or steps <= 0:
            raise LedgerError("bad_request", "steps must be a positive integer", 422)
        with self._lock, self._conn:
            height = self._block_height() + steps
            self._conn.execute(
                "UPDATE meta SET value=? WHERE key='block_height'", (str(height),)
            )
        return {"chain_id": self.chain_id, "block_height": height}

    def chain_info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "chain_id": self.chain_id,
                "token": self.cfg.token,
                "token_kind": self.cfg.kind,
                "block_height": self._block_height(),
            }

    # -------------------------------------------------------------- send
    def send(
        self,
        order_id: str,
        sender: str,
        receiver: str,
        dest_chain: str,
        amount: int,
        deadline_block: int,
    ) -> dict[str, Any]:
        if dest_chain == self.chain_id:
            raise LedgerError(
                "bad_dest", "dest_chain must be the other chain", 422
            )
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT order_id FROM outbox WHERE order_id=?", (order_id,)
            ).fetchone()
            if existing:
                raise LedgerError(
                    "duplicate_order", f"order {order_id} already exists", 409
                )
            height = self._block_height()
            # Original chain locks its own token; mapped chain burns mapped token.
            self._debit(sender, amount)
            self._conn.execute(
                "INSERT INTO outbox(order_id, sender, receiver, dest_chain, amount,"
                " deadline_block, created_block, status, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?, 'locked', ?, ?)",
                (
                    order_id, sender, receiver, dest_chain, amount,
                    deadline_block, height, _now(), _now(),
                ),
            )
            action = "locked" if self.cfg.kind == "original" else "burned"
            return {
                "chain_id": self.chain_id,
                "order_id": order_id,
                "action": action,
                "status": "locked",
                "amount": amount,
                "token": self.cfg.token,
                "dest_chain": dest_chain,
                "deadline_block": deadline_block,
                "created_block": height,
            }

    # ----------------------------------------------------------- receive
    def receive(
        self,
        order_id: str,
        sender: str,
        receiver: str,
        src_chain: str,
        amount: int,
        deadline_block: int,
    ) -> dict[str, Any]:
        if src_chain == self.chain_id:
            raise LedgerError(
                "bad_src", "src_chain must be the other chain", 422
            )
        with self._lock, self._conn:
            # Idempotency: a relayed receive is accepted at most once.
            dup = self._conn.execute(
                "SELECT payload FROM dedup_events WHERE chain_id=? AND event_type='receive'"
                " AND order_id=?",
                (self.chain_id, order_id),
            ).fetchone()
            if dup:
                return {
                    "chain_id": self.chain_id,
                    "order_id": order_id,
                    "status": "duplicate",
                    "already_recorded": True,
                    "previous": json.loads(dup["payload"]),
                }

            height = self._block_height()
            accepted = height <= deadline_block
            status = "delivered" if accepted else "rejected"
            self._conn.execute(
                "INSERT INTO inbox(order_id, sender, receiver, src_chain, amount,"
                " deadline_block, status, received_block, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    order_id, sender, receiver, src_chain, amount,
                    deadline_block, status, height, _now(),
                ),
            )
            if accepted:
                # Original chain unlocks original token; mapped chain mints mapped token.
                self._credit(receiver, amount)
            self._conn.execute(
                "INSERT INTO dedup_events(chain_id, event_type, order_id, payload, created_at)"
                " VALUES(?, 'receive', ?, ?, ?)",
                (
                    self.chain_id, order_id,
                    json.dumps(
                        {
                            "order_id": order_id, "sender": sender, "receiver": receiver,
                            "src_chain": src_chain, "amount": amount,
                            "deadline_block": deadline_block, "status": status,
                        },
                        sort_keys=True,
                    ),
                    _now(),
                ),
            )
            action = (
                ("minted" if self.cfg.kind == "mapped" else "unlocked")
                if accepted else "rejected_past_deadline"
            )
            return {
                "chain_id": self.chain_id,
                "order_id": order_id,
                "action": action,
                "status": status,
                "amount": amount,
                "token": self.cfg.token,
                "receiver": receiver,
                "deadline_block": deadline_block,
                "received_block": height,
            }

    # ------------------------------------------------------------ receipt
    def deliver_receipt(
        self, order_id: str, dest_chain: str, status: str
    ) -> dict[str, Any]:
        if dest_chain == self.chain_id:
            raise LedgerError(
                "bad_dest", "dest_chain must be the other chain", 422
            )
        if status not in ("delivered", "rejected"):
            raise LedgerError("bad_status", "unknown receipt status", 422)
        with self._lock, self._conn:
            dup = self._conn.execute(
                "SELECT payload FROM dedup_events WHERE chain_id=? AND event_type='receipt'"
                " AND order_id=?",
                (self.chain_id, order_id),
            ).fetchone()
            if dup:
                return {
                    "chain_id": self.chain_id,
                    "order_id": order_id,
                    "status": "duplicate",
                    "already_recorded": True,
                    "previous": json.loads(dup["payload"]),
                }

            order = self._conn.execute(
                "SELECT * FROM outbox WHERE order_id=?", (order_id,)
            ).fetchone()
            if not order:
                raise LedgerError(
                    "order_not_found", f"outbox order {order_id} not found", 404
                )
            if order["status"] != "locked":
                raise LedgerError(
                    "order_not_pending",
                    f"order {order_id} is {order['status']}, receipt no longer accepted",
                    409,
                )

            if status == "delivered":
                new_status = "completed"
                note = "funds remain locked/burned; bridge obligation met"
            else:
                # Destination rejected (past deadline): return the sender's assets.
                self._credit(order["sender"], order["amount"])
                new_status = "rejected"
                note = "assets returned to sender"
            self._conn.execute(
                "UPDATE outbox SET status=?, updated_at=? WHERE order_id=?",
                (new_status, _now(), order_id),
            )
            payload = {"order_id": order_id, "dest_chain": dest_chain, "status": status}
            self._conn.execute(
                "INSERT INTO dedup_events(chain_id, event_type, order_id, payload, created_at)"
                " VALUES(?, 'receipt', ?, ?, ?)",
                (self.chain_id, order_id, json.dumps(payload, sort_keys=True), _now()),
            )
            return {
                "chain_id": self.chain_id,
                "order_id": order_id,
                "receipt_status": status,
                "order_status": new_status,
                "note": note,
            }

    # -------------------------------------------------- non-arrival + refund
    def attest_non_arrival(self, order_id: str, dest_chain: str) -> dict[str, Any]:
        """Destination chain attests that an order never arrived in time.

        Only issuable after the deadline block and when no inbox record exists.
        Deadlines are known either from a relayed ``receive`` or from an explicit
        ``/orders/register`` call (needed when the receive message is lost).
        """
        with self._lock, self._conn:
            height = self._block_height()
            inbox = self._conn.execute(
                "SELECT * FROM inbox WHERE order_id=?", (order_id,)
            ).fetchone()
            if inbox:
                raise LedgerError(
                    "order_arrived",
                    f"order {order_id} is recorded as {inbox['status']}; "
                    "non-arrival proof cannot be issued",
                    409,
                )
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key=?", (f"deadline:{order_id}",)
            ).fetchone()
            if not row:
                raise LedgerError(
                    "unknown_order",
                    f"no deadline registered for {order_id}; relay the order first",
                    404,
                )
            deadline = int(row["value"])
            if height <= deadline:
                raise LedgerError(
                    "deadline_not_reached",
                    f"current block {height} <= deadline {deadline}",
                    409,
                )
            proof = {
                "proof_type": "non_arrival",
                "order_id": order_id,
                "dest_chain": self.chain_id,
                "deadline_block": deadline,
                "checked_at_block": height,
                "issued_at": _now(),
                "result": "not_arrived",
            }
            return proof

    def register_deadline(self, order_id: str, deadline_block: int) -> None:
        """Record an order's destination deadline (used by receive / explicit relay)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)",
                (f"deadline:{order_id}", str(deadline_block)),
            )

    def claim_refund(self, order_id: str, proof: dict) -> dict[str, Any]:
        """Source chain refunds locked assets after verifying a non-arrival proof."""
        with self._lock, self._conn:
            # Idempotent refund claim.
            dup = self._conn.execute(
                "SELECT payload FROM dedup_events WHERE chain_id=? AND event_type='refund'"
                " AND order_id=?",
                (self.chain_id, order_id),
            ).fetchone()
            if dup:
                return {
                    "chain_id": self.chain_id,
                    "order_id": order_id,
                    "status": "duplicate",
                    "already_recorded": True,
                    "previous": json.loads(dup["payload"]),
                }

            order = self._conn.execute(
                "SELECT * FROM outbox WHERE order_id=?", (order_id,)
            ).fetchone()
            if not order:
                raise LedgerError(
                    "order_not_found", f"outbox order {order_id} not found", 404
                )
            self._verify_proof(order, proof)

            if order["status"] == "refunded":
                # Should be caught by dedup, but keep the invariant explicit.
                raise LedgerError("already_refunded", "order already refunded", 409)
            if order["status"] != "locked":
                raise LedgerError(
                    "order_not_refundable",
                    f"order {order_id} is {order['status']}",
                    409,
                )
            self._credit(order["sender"], order["amount"])
            self._conn.execute(
                "UPDATE outbox SET status='refunded', proof=?, updated_at=?"
                " WHERE order_id=?",
                (json.dumps(proof, sort_keys=True), _now(), order_id),
            )
            self._conn.execute(
                "INSERT INTO dedup_events(chain_id, event_type, order_id, payload, created_at)"
                " VALUES(?, 'refund', ?, ?, ?)",
                (
                    self.chain_id, order_id,
                    json.dumps({"order_id": order_id, "refunded": order["amount"]},
                               sort_keys=True),
                    _now(),
                ),
            )
            return {
                "chain_id": self.chain_id,
                "order_id": order_id,
                "status": "refunded",
                "refunded_amount": order["amount"],
                "token": self.cfg.token,
                "sender": order["sender"],
            }

    def _verify_proof(self, order: sqlite3.Row, proof: dict) -> None:
        required = {"proof_type", "order_id", "dest_chain", "deadline_block",
                    "checked_at_block", "result"}
        if not isinstance(proof, dict) or not required.issubset(proof):
            raise LedgerError("bad_proof", f"proof missing fields: {required}", 422)
        if proof["proof_type"] != "non_arrival" or proof["result"] != "not_arrived":
            raise LedgerError("bad_proof", "not a non-arrival proof", 422)
        if proof["order_id"] != order["order_id"]:
            raise LedgerError("bad_proof", "proof order_id mismatch", 422)
        if proof["dest_chain"] != order["dest_chain"]:
            raise LedgerError("bad_proof", "proof dest_chain mismatch", 422)
        if int(proof["deadline_block"]) != order["deadline_block"]:
            raise LedgerError("bad_proof", "proof deadline mismatch", 422)
        if int(proof["checked_at_block"]) <= int(proof["deadline_block"]):
            raise LedgerError(
                "bad_proof", "proof issued before/at deadline block", 422
            )

    # ---------------------------------------------------- settlement legs
    # The following helpers are used by app.settlement.SettlementCoordinator.
    # They do NOT take self._lock themselves: the coordinator holds both
    # chains' locks for the whole validate+apply critical section.
    def get_outbox(self, order_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM outbox WHERE order_id=?", (order_id,)
        ).fetchone()

    def has_inbox(self, order_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM inbox WHERE order_id=?", (order_id,)
        ).fetchone() is not None

    def has_event(self, event_type: str, order_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM dedup_events"
            " WHERE chain_id=? AND event_type=? AND order_id=?",
            (self.chain_id, event_type, order_id),
        ).fetchone() is not None

    def get_settlement(self, settlement_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM settlements WHERE settlement_id=?", (settlement_id,)
        ).fetchone()

    def list_settlements(self) -> dict[str, sqlite3.Row]:
        rows = self._conn.execute("SELECT * FROM settlements").fetchall()
        return {row["settlement_id"]: row for row in rows}

    def apply_settlement_leg(
        self,
        *,
        settlement_id: str,
        request_json: str,
        receipt_json: str,
        incoming: dict[str, Any],
        outgoing_id: str,
    ) -> None:
        """Apply this chain's half of a bilateral settlement in ONE transaction.

        Effects (all-or-nothing with the journal row):
          * inbox record + credit for the incoming order, exactly as a
            first ``receive`` would do (mint mapped token / unlock original);
          * the outgoing order's outbox row moves to ``completed``, exactly
            as a delivered receipt would do;
          * dedup markers for both, so a receive/receipt/refund relayed
            after the settlement can never move the ledger again;
          * the settlements journal row (commit marker for crash recovery).

        Caller must hold ``self._lock`` (the coordinator holds both chains'
        locks, so block heights cannot move while this runs).
        """
        now = _now()
        height = self._block_height()
        with self._conn:
            # --- incoming order: behave like an accepted first receive ---
            self._conn.execute(
                "INSERT INTO inbox(order_id, sender, receiver, src_chain, amount,"
                " deadline_block, status, received_block, created_at)"
                " VALUES(?,?,?,?,?,?, 'delivered', ?, ?)",
                (
                    incoming["order_id"], incoming["sender"], incoming["receiver"],
                    incoming["src_chain"], incoming["amount"],
                    incoming["deadline_block"], height, now,
                ),
            )
            self._credit(incoming["receiver"], incoming["amount"])
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)",
                (f"deadline:{incoming['order_id']}", str(incoming["deadline_block"])),
            )
            self._conn.execute(
                "INSERT INTO dedup_events(chain_id, event_type, order_id, payload,"
                " created_at) VALUES(?, 'receive', ?, ?, ?)",
                (
                    self.chain_id, incoming["order_id"],
                    json.dumps(
                        {
                            "order_id": incoming["order_id"],
                            "sender": incoming["sender"],
                            "receiver": incoming["receiver"],
                            "src_chain": incoming["src_chain"],
                            "amount": incoming["amount"],
                            "deadline_block": incoming["deadline_block"],
                            "status": "delivered",
                            "via": f"settlement:{settlement_id}",
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            # --- outgoing order: behave like a delivered receipt ---
            self._conn.execute(
                "UPDATE outbox SET status='completed', updated_at=?"
                " WHERE order_id=?",
                (now, outgoing_id),
            )
            self._conn.execute(
                "INSERT INTO dedup_events(chain_id, event_type, order_id, payload,"
                " created_at) VALUES(?, 'receipt', ?, ?, ?)",
                (
                    self.chain_id, outgoing_id,
                    json.dumps(
                        {
                            "order_id": outgoing_id,
                            "dest_chain": incoming["src_chain"],
                            "status": "delivered",
                            "via": f"settlement:{settlement_id}",
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            # --- journal row: this leg is now durable ---
            self._conn.execute(
                "INSERT INTO settlements(settlement_id, request, receipt, created_at)"
                " VALUES(?,?,?,?)",
                (settlement_id, request_json, receipt_json, now),
            )

    # ------------------------------------------------------------- queries
    def get_order(self, order_id: str) -> dict[str, Any]:
        with self._lock:
            out = self._conn.execute(
                "SELECT * FROM outbox WHERE order_id=?", (order_id,)
            ).fetchone()
            inb = self._conn.execute(
                "SELECT * FROM inbox WHERE order_id=?", (order_id,)
            ).fetchone()
            if not out and not inb:
                raise LedgerError(
                    "order_not_found", f"order {order_id} not found on {self.chain_id}",
                    404,
                )
            return {
                "chain_id": self.chain_id,
                "outbox": dict(out) if out else None,
                "inbox": dict(inb) if inb else None,
            }

    def list_orders(self) -> dict[str, Any]:
        with self._lock:
            outbox = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM outbox ORDER BY rowid"
                ).fetchall()
            ]
            inbox = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM inbox ORDER BY rowid"
                ).fetchall()
            ]
            return {"chain_id": self.chain_id, "outbox": outbox, "inbox": inbox}

    def audit(self) -> dict[str, Any]:
        """Bookkeeping invariants for self-tests."""
        with self._lock:
            total_balance = self._conn.execute(
                "SELECT COALESCE(SUM(balance),0) AS s FROM accounts"
            ).fetchone()["s"]
            locked = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) AS s FROM outbox"
                " WHERE status='locked'"
            ).fetchone()["s"]
            completed = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) AS s FROM outbox"
                " WHERE status='completed'"
            ).fetchone()["s"]
            refunded = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) AS s FROM outbox"
                " WHERE status='refunded'"
            ).fetchone()["s"]
            rejected = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) AS s FROM outbox"
                " WHERE status='rejected'"
            ).fetchone()["s"]
            return {
                "chain_id": self.chain_id,
                "token": self.cfg.token,
                "total_account_balance": total_balance,
                "locked_outbox": locked,
                "completed_outbox": completed,
                "refunded_outbox": refunded,
                "rejected_outbox": rejected,
                "block_height": self._block_height(),
            }
