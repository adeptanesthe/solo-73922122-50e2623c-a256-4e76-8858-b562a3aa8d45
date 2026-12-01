"""FastAPI application: dual-chain single bridge, offline relay-style API.

One process hosts two independent SQLite ledgers (one per chain). All
cross-chain messages are delivered explicitly through HTTP calls, so losing
a receipt or a receive request never blocks either chain: clients can keep
advancing block heights and sending new orders, then re-send the missing
message at any time (idempotent, durable across restarts).
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .config import CHAINS, ORIGINAL_CHAIN, chain_configs
from .db import Ledger, LedgerError
from .models import (
    AttestationRequest,
    AttestOrderRequest,
    FaucetRequest,
    ReceiptRequest,
    ReceiveRequest,
    RefundRequest,
    SendRequest,
    SettlementRequest,
)
from .settlement import SettlementCoordinator


class BridgeState:
    def __init__(self, data_dir: str | None = None):
        configs = chain_configs(data_dir)
        self.ledgers: dict[str, Ledger] = {
            chain_id: Ledger(cfg) for chain_id, cfg in configs.items()
        }
        self.settlements = SettlementCoordinator(self.ledgers)
        # Finish any settlement a previous process crash left half-applied,
        # before the service accepts new requests.
        recovered = self.settlements.recover()
        if recovered:
            print(
                f"startup recovery: completed {len(recovered)} interrupted "
                f"settlement(s): {', '.join(recovered)}"
            )

    def get(self, chain_id: str) -> Ledger:
        if chain_id not in self.ledgers:
            raise LedgerError(
                "unknown_chain", f"unknown chain {chain_id!r}; expected one of {CHAINS}",
                404,
            )
        return self.ledgers[chain_id]

    def close(self) -> None:
        for ledger in self.ledgers.values():
            ledger.close()


state: BridgeState | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global state
    state = BridgeState()
    yield
    state.close()


app = FastAPI(
    title="Dual-Chain Single Bridge (offline API)",
    version="1.0.0",
    description="Synthetic cross-chain bridge with two SQLite ledgers, "
    "hash-lock style deadlines and idempotent message relay.",
    lifespan=lifespan,
)


@app.exception_handler(LedgerError)
async def ledger_error_handler(_: Request, exc: LedgerError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "message": exc.message},
    )


def _state() -> BridgeState:
    assert state is not None, "application not initialised"
    return state


def _order_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


# ----------------------------------------------------------------- meta
@app.get("/health")
def health() -> dict[str, Any]:
    st = _state()
    return {"status": "ok", "chains": [st.get(c).chain_info() for c in CHAINS]}


@app.post("/chains/{chain_id}/blocks/advance")
def advance_block(chain_id: str, steps: int = 1) -> dict[str, Any]:
    return _state().get(chain_id).advance_block(steps)


@app.get("/chains/{chain_id}")
def chain_info(chain_id: str) -> dict[str, Any]:
    return _state().get(chain_id).chain_info()


@app.get("/chains/{chain_id}/audit")
def audit(chain_id: str) -> dict[str, Any]:
    return _state().get(chain_id).audit()


# ------------------------------------------------------------- accounts
@app.post("/chains/{chain_id}/faucet")
def faucet(chain_id: str, body: FaucetRequest) -> dict[str, Any]:
    """Mint test original tokens (chain-a only)."""
    return _state().get(chain_id).faucet(body.account, body.amount)


@app.get("/chains/{chain_id}/accounts/{account}")
def balance(chain_id: str, account: str) -> dict[str, Any]:
    return _state().get(chain_id).balance(account)


# ---------------------------------------------------------------- send
@app.post("/chains/{chain_id}/orders", status_code=201)
def send_order(chain_id: str, body: SendRequest) -> dict[str, Any]:
    """Create an outbound order.

    Original chain locks the original token; mapped chain burns mapped token.
    """
    ledger = _state().get(chain_id)
    order_id = _order_id("ord")
    return ledger.send(
        order_id=order_id,
        sender=body.sender,
        receiver=body.receiver,
        dest_chain=body.dest_chain,
        amount=body.amount,
        deadline_block=body.deadline_block,
    )


# ------------------------------------------------------------- receive
@app.post("/chains/{chain_id}/receive")
def receive_order(chain_id: str, body: ReceiveRequest) -> dict[str, Any]:
    """Relay an outbound order into the destination chain (first receive).

    Past the destination deadline block the receive is rejected and nothing
    is minted/unlocked. Re-sending the same order_id is a no-op (idempotent).
    """
    ledger = _state().get(chain_id)
    ledger.register_deadline(body.order_id, body.deadline_block)
    return ledger.receive(
        order_id=body.order_id,
        sender=body.sender,
        receiver=body.receiver,
        src_chain=body.src_chain,
        amount=body.amount,
        deadline_block=body.deadline_block,
    )


# -------------------------------------------------------------- receipt
@app.post("/chains/{chain_id}/receipts")
def deliver_receipt(chain_id: str, body: ReceiptRequest) -> dict[str, Any]:
    """Relay a destination-chain receipt back to the sender's chain."""
    return _state().get(chain_id).deliver_receipt(
        order_id=body.order_id,
        dest_chain=body.dest_chain,
        status=body.status,
    )


# ------------------------------------------------- timeout refund flow
@app.post("/chains/{chain_id}/orders/register")
def register_outbound_order(chain_id: str, body: AttestOrderRequest) -> dict[str, Any]:
    """Tell the destination chain about an order's deadline before it arrives.

    Needed when the receive message is lost: the destination can still issue
    a non-arrival proof once the deadline passes. Idempotent per order_id.
    """
    ledger = _state().get(chain_id)
    ledger.register_deadline(body.order_id, body.deadline_block)
    return {
        "chain_id": chain_id,
        "order_id": body.order_id,
        "deadline_block": body.deadline_block,
        "registered": True,
    }


@app.post("/chains/{chain_id}/attestations/non-arrival")
def attest_non_arrival(chain_id: str, body: AttestationRequest) -> dict[str, Any]:
    """Destination chain confirms an order never arrived after its deadline."""
    return _state().get(chain_id).attest_non_arrival(
        order_id=body.order_id, dest_chain=body.dest_chain
    )


@app.post("/chains/{chain_id}/refunds")
def claim_refund(chain_id: str, body: RefundRequest) -> dict[str, Any]:
    """Source chain unlocks/refunds assets against a verified non-arrival proof."""
    return _state().get(chain_id).claim_refund(
        order_id=body.order_id, proof=body.non_arrival_proof
    )


# --------------------------------------------------------------- query
@app.get("/chains/{chain_id}/orders")
def list_orders(chain_id: str) -> dict[str, Any]:
    return _state().get(chain_id).list_orders()


@app.get("/chains/{chain_id}/orders/{order_id}")
def get_order(chain_id: str, order_id: str) -> dict[str, Any]:
    return _state().get(chain_id).get_order(order_id)


# ---------------------------------------------------------- settlement
@app.post("/settlements", status_code=201)
def create_settlement(body: SettlementRequest, response: Response) -> dict[str, Any]:
    """Atomically settle an outbound order and a return order (交割).

    Both orders must be debited and unsettled (locked), unreceived on their
    payee chains, and within their deadline blocks. Each payee is credited
    the order's original amount on its chain and both orders are completed
    together. If any precondition fails the whole group is rejected and
    nothing is written, so the other order can still be relayed normally.

    Re-sending the same settlement_id with the same order pair returns the
    stored receipt (200, ``already_settled``); a different pair is rejected
    (409). After settlement, late receives/receipts/refunds for either
    order can no longer move the ledger.
    """
    receipt, created = _state().settlements.settle(
        body.settlement_id, body.order_ids
    )
    if not created:
        response.status_code = 200
    return {**receipt, "already_settled": not created}


@app.get("/settlements/{settlement_id}")
def get_settlement(settlement_id: str) -> dict[str, Any]:
    """Fetch the stored receipt of a completed settlement."""
    return _state().settlements.get(settlement_id)
