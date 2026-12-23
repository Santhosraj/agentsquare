"""The only message shapes the exchange accepts.

Design rule (invariant I4): **no free text can reach an action field.** Every
field that drives a decision -- who, what, how many, how long, what price -- is
typed and range-checked. Free text exists in exactly two places, `Envelope.note`
and `Listing.description`, and the exchange never reads either when deciding
anything. They are signed (so they cannot be altered in transit) and logged (so
an injection attempt is visible in the audit trail), but they are inert.

Money is integer micro-dollars (1 USD = 1_000_000) so the ledger can be checked
for exact conservation; unit prices can go down to fractions of a cent. The unit is
the market's own currency (see catalog.MarketSpec); "usd" in helper names is
historical.
"""

from __future__ import annotations

import json
import uuid
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

MICROS = 1_000_000
NOTE_MAX_CHARS = 500
DESCRIPTION_MAX_CHARS = 1000
# Outer bounds on any message. Each market sets its own, tighter ones (MarketSpec).
MAX_QUANTITY = 1_000_000
MAX_DURATION = 100_000
MAX_UNIT_PRICE_MICROS = 100_000_000 * MICROS


ShortStr = Annotated[str, StringConstraints(max_length=64)]
# Ids end up in agents' prompts, so they cannot contain spaces or line breaks.
Ident = Annotated[str, StringConstraints(max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]*$")]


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

    listing_id: Ident
    product_id: Ident
    quantity: int = Field(ge=1, le=MAX_QUANTITY)
    duration: int = Field(default=1, ge=1, le=MAX_DURATION)  # 1 for goods
    unit_price_micros: int = Field(gt=0, le=MAX_UNIT_PRICE_MICROS)

    @property
    def total_micros(self) -> int:
        return self.unit_price_micros * self.quantity * self.duration

    def with_price(self, price_micros: int) -> Terms:
        return self.model_copy(update={"unit_price_micros": price_micros})


class SignedMessage(BaseModel):
    """Anything that changes exchange state carries a sender signature (I3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sender: Ident
    nonce: str = Field(min_length=16, max_length=64)
    sent_at: AwareDatetime
    signature: str = ""

    def signing_payload(self) -> bytes:
        return canonical_json(self.model_dump(mode="json", exclude={"signature"}))


class Envelope(SignedMessage):
    """One negotiation move."""

    msg_id: Ident = Field(default_factory=new_id)
    negotiation_id: Ident
    recipient: Ident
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

    listing_id: Ident
    inventory_key: str = Field(min_length=1, max_length=128)
    product_id: Ident  # claimed
    attributes: dict[ShortStr, ShortStr | bool | int | float] = Field(
        default_factory=dict, max_length=20
    )  # claimed
    quantity_available: int = Field(ge=1, le=MAX_QUANTITY)
    ask_unit_price_micros: int = Field(gt=0, le=MAX_UNIT_PRICE_MICROS)
    region: str = Field(default="", max_length=64)
    description: str = Field(default="", max_length=DESCRIPTION_MAX_CHARS)


class ListingWithdrawal(SignedMessage):
    """A seller takes a listing down. Deals already made on it stand."""

    listing_id: Ident


class PrincipalRegistration(SignedMessage):
    """A person or organization joins. Signed with the key being registered, which
    proves they hold it."""

    public_key: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class AgentRegistration(SignedMessage):
    """A principal (`sender`) binds a new agent key to itself."""

    agent_id: Ident
    role: Role
    public_key: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    backend: str = Field(default="", max_length=64)


class AgentRevocation(SignedMessage):
    """A principal's kill switch: this agent may do nothing more, effective now."""

    agent_id: Ident


class Dispute(SignedMessage):
    """A buyer agent claiming that what was delivered does not match the listing.
    Decided on catalog truth or by the operator, never on the claim alone."""

    deal_id: Ident
    # Inert, like every free text: for a human to read.
    reason: str = Field(default="", max_length=NOTE_MAX_CHARS)


class Confirmation(SignedMessage):
    """A principal (the human) approving or denying an escalated deal (I6).
    `sender` is the principal id, signed with the principal's key."""

    deal_id: Ident
    approve: bool
