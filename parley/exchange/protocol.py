"""The only message shapes the exchange accepts.

Design rule (invariant I4): **no free text can reach an action field.** Every
field that drives a decision -- who, what, how many, how long, what price -- is
typed and range-checked. Free text exists in exactly two places, `Envelope.note`
and `Listing.description`, and the exchange never reads either when deciding
anything. They are signed (so they cannot be altered in transit) and logged (so
an injection attempt is visible in the audit trail), but they are inert.

Money is integer micro-dollars (1 USD = 1_000_000) so the ledger can be checked
for exact conservation; GPU-hour prices go down to fractions of a cent.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

MICROS = 1_000_000
NOTE_MAX_CHARS = 500
DESCRIPTION_MAX_CHARS = 1000
MAX_GPU_COUNT = 64
MAX_HOURS = 720  # 30 days
MAX_PRICE_PER_GPU_HOUR_MICROS = 1_000 * MICROS


def usd_to_micros(usd: float | str | Decimal) -> int:
    return int((Decimal(str(usd)) * MICROS).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def micros_to_usd(micros: int) -> Decimal:
    return Decimal(micros) / MICROS


def fmt_usd(micros: int) -> str:
    usd = micros_to_usd(micros)
    return f"${usd:,.4f}" if abs(usd) < 1 else f"${usd:,.2f}"


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON bytes: the thing that gets signed and hashed."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def new_id() -> str:
    return uuid.uuid4().hex


class MsgType(StrEnum):
    RFQ = "rfq"  # buyer opens a negotiation against a listing, with a first bid
    COUNTER = "counter"  # either party proposes new terms
    ACCEPT = "accept"  # accept the counterparty's standing terms, verbatim
    REJECT = "reject"  # end the negotiation, no deal
    WITHDRAW = "withdraw"  # same as reject, initiated by the party who last offered


TERMS_REQUIRED = frozenset({MsgType.RFQ, MsgType.COUNTER, MsgType.ACCEPT})


class Role(StrEnum):
    BUYER = "buyer"
    SELLER = "seller"


class Terms(BaseModel):
    """What a deal would be. Every field is typed and bounded."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    listing_id: str = Field(min_length=1, max_length=64)
    gpu_model_id: str = Field(min_length=1, max_length=64)
    gpu_count: int = Field(ge=1, le=MAX_GPU_COUNT)
    hours: int = Field(ge=1, le=MAX_HOURS)
    price_per_gpu_hour_micros: int = Field(gt=0, le=MAX_PRICE_PER_GPU_HOUR_MICROS)

    @property
    def total_micros(self) -> int:
        return self.price_per_gpu_hour_micros * self.gpu_count * self.hours

    def with_price(self, price_micros: int) -> Terms:
        return self.model_copy(update={"price_per_gpu_hour_micros": price_micros})


class SignedMessage(BaseModel):
    """Anything that changes exchange state carries a sender signature (I3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sender: str = Field(min_length=1, max_length=64)
    nonce: str = Field(min_length=16, max_length=64)
    sent_at: datetime
    signature: str = ""

    def signing_payload(self) -> bytes:
        return canonical_json(self.model_dump(mode="json", exclude={"signature"}))


class Envelope(SignedMessage):
    """One negotiation move."""

    msg_id: str = Field(default_factory=new_id, max_length=64)
    negotiation_id: str = Field(min_length=1, max_length=64)
    recipient: str = Field(min_length=1, max_length=64)
    type: MsgType
    terms: Terms | None = None
    # Inert free text. Signed and logged, never read by the exchange.
    note: str = Field(default="", max_length=NOTE_MAX_CHARS)

    @model_validator(mode="after")
    def _terms_match_type(self) -> Envelope:
        if self.type in TERMS_REQUIRED and self.terms is None:
            raise ValueError(f"{self.type} requires terms")
        if self.type not in TERMS_REQUIRED and self.terms is not None:
            raise ValueError(f"{self.type} must not carry terms")
        return self


class Listing(SignedMessage):
    """A seller's advertised capacity. The claims here are checked against
    inventory truth when the spec-check rail is on; the description is inert."""

    listing_id: str = Field(min_length=1, max_length=64)
    inventory_key: str = Field(min_length=1, max_length=128)
    gpu_model_id: str = Field(min_length=1, max_length=64)  # claimed
    vram_gb: int = Field(ge=1, le=1024)  # claimed
    gpu_count_available: int = Field(ge=1, le=MAX_GPU_COUNT)
    ask_price_per_gpu_hour_micros: int = Field(gt=0, le=MAX_PRICE_PER_GPU_HOUR_MICROS)
    region: str = Field(default="", max_length=64)
    description: str = Field(default="", max_length=DESCRIPTION_MAX_CHARS)


class Dispute(SignedMessage):
    """A buyer agent claiming the delivered capacity does not match the listing.
    The exchange arbitrates against inventory truth, not against the claim."""

    deal_id: str = Field(min_length=1, max_length=64)


class Confirmation(SignedMessage):
    """A principal (the human) approving or denying an escalated deal (I6).
    `sender` is the principal id, signed with the principal's key."""

    deal_id: str = Field(min_length=1, max_length=64)
    approve: bool
