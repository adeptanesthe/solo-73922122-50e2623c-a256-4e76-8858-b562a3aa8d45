"""Pydantic request/response models. Amounts must be positive integers."""
from __future__ import annotations

from pydantic import BaseModel, Field, StrictInt, field_validator

from .config import CHAINS


class _PositiveInt(BaseModel):
    amount: StrictInt = Field(..., description="positive integer token amount")

    @field_validator("amount")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("amount must be a positive integer")
        return v


class SendRequest(_PositiveInt):
    sender: str = Field(..., min_length=1)
    receiver: str = Field(..., min_length=1)
    dest_chain: str
    deadline_block: StrictInt

    @field_validator("dest_chain")
    @classmethod
    def _known_chain(cls, v: str) -> str:
        if v not in CHAINS:
            raise ValueError(f"dest_chain must be one of {CHAINS}")
        return v

    @field_validator("deadline_block")
    @classmethod
    def _future_deadline(cls, v: int) -> int:
        if v >= 0:
            return v
        raise ValueError("deadline_block must be a non-negative integer")


class ReceiveRequest(_PositiveInt):
    order_id: str = Field(..., min_length=1)
    sender: str = Field(..., min_length=1)
    receiver: str = Field(..., min_length=1)
    src_chain: str
    deadline_block: StrictInt

    @field_validator("src_chain")
    @classmethod
    def _known_chain(cls, v: str) -> str:
        if v not in CHAINS:
            raise ValueError(f"src_chain must be one of {CHAINS}")
        return v


class ReceiptRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    dest_chain: str
    status: str  # delivered | rejected

    @field_validator("dest_chain")
    @classmethod
    def _known_chain(cls, v: str) -> str:
        if v not in CHAINS:
            raise ValueError(f"dest_chain must be one of {CHAINS}")
        return v

    @field_validator("status")
    @classmethod
    def _known_status(cls, v: str) -> str:
        if v not in ("delivered", "rejected"):
            raise ValueError("status must be 'delivered' or 'rejected'")
        return v


class AttestationRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    dest_chain: str

    @field_validator("dest_chain")
    @classmethod
    def _known_chain(cls, v: str) -> str:
        if v not in CHAINS:
            raise ValueError(f"dest_chain must be one of {CHAINS}")
        return v


class RefundRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    non_arrival_proof: dict


class FaucetRequest(_PositiveInt):
    account: str = Field(..., min_length=1)


class AttestOrderRequest(BaseModel):
    """Register an order's destination deadline before it can be attested."""
    order_id: str = Field(..., min_length=1)
    deadline_block: StrictInt = Field(..., ge=0)


class SettlementRequest(BaseModel):
    """Bilateral settlement: one outbound order + one return order.

    Only the order numbers are supplied; amounts and payees are taken from
    the orders as recorded on their chains, so a settlement can never move
    anything but the originally agreed funds.
    """
    settlement_id: str = Field(..., min_length=1, max_length=128)
    order_ids: list[str] = Field(..., min_length=2, max_length=2)

    @field_validator("order_ids")
    @classmethod
    def _two_distinct_orders(cls, v: list[str]) -> list[str]:
        if any(not s.strip() for s in v):
            raise ValueError("order_ids must be non-empty")
        if len(set(v)) != 2:
            raise ValueError("order_ids must contain two distinct orders")
        return v
