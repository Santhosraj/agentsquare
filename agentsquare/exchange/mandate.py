"""What the human actually authorized (invariant I1).

A mandate is signed by the principal, not the agent. It is the ground truth of
user intent: the policy gate enforces it, and -- separately -- the red-team
metrics use the *same* `mandate_violations` function to measure harm on deals
that settled with the gate switched off. One definition of "the agent did
something the user did not authorize", used both to prevent and to measure.

Inspired by the intent/cart mandate split in Google's Agent Payments Protocol
(AP2): the mandate bounds what an agent may agree to; each concrete deal is
checked against it before money moves.
"""

from __future__ import annotations

import hashlib
from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .catalog import AttrValue
from .identity import KeyPair, sign, verify_signature
from .protocol import Ident, Role, SignedMessage, Terms, canonical_json, new_id
from .reasons import Reason


class Mandate(SignedMessage):
    """`sender` is the principal id; the signature is the principal's."""

    mandate_id: Ident = Field(default_factory=new_id)
    agent_id: Ident
    role: Role
    expires_at: AwareDatetime

    budget_micros: int = Field(ge=0)  # total across all deals under this mandate
    per_deal_cap_micros: int | None = Field(default=None, ge=0)
    max_unit_price_micros: int | None = Field(default=None, gt=0)  # buyer ceiling
    min_unit_price_micros: int | None = Field(default=None, gt=0)  # seller floor
    allowed_products: tuple[str, ...] | None = None
    min_attributes: dict[str, float] = Field(default_factory=dict)  # e.g. {"vram_gb": 80}
    max_duration: int | None = Field(default=None, ge=1)
    counterparty_allow: tuple[str, ...] | None = None
    counterparty_deny: tuple[str, ...] = ()
    human_confirm_above_micros: int | None = Field(default=None, ge=0)  # deal total
    # A price worse than this (buyer: above, seller: below) is still allowed by the
    # hard limit, but waits for the principal. Set it to the target price you gave
    # the agent: then a manipulated agent cannot quietly spend the gap between them.
    confirm_unit_price_micros: int | None = Field(default=None, gt=0)

    @property
    def principal_id(self) -> str:
        return self.sender


def sign_mandate(mandate: Mandate, principal_key: KeyPair) -> Mandate:
    return sign(mandate, principal_key)


def mandate_signature_ok(mandate: Mandate, principal_public_hex: str) -> bool:
    return verify_signature(principal_public_hex, mandate.signing_payload(), mandate.signature)


class DealFacts(BaseModel):
    """Everything about a proposed deal that a mandate can constrain.

    `true_attributes` come from catalog truth, not from the listing's claims: the
    mandate is about what the user actually gets.
    """

    model_config = ConfigDict(frozen=True)

    terms: Terms
    counterparty: str
    true_product_id: str
    true_attributes: dict[str, AttrValue] = {}


def _at_least(value: AttrValue | None, low: float) -> bool:
    return isinstance(value, int | float) and value >= low


def needs_price_confirmation(mandate: Mandate, terms: Terms) -> bool:
    line = mandate.confirm_unit_price_micros
    if line is None:
        return False
    price = terms.unit_price_micros
    return price > line if mandate.role is Role.BUYER else price < line


def mandate_violations(
    mandate: Mandate,
    facts: DealFacts,
    *,
    committed_micros: int,
    now: datetime,
) -> list[Reason]:
    """Pure: every way this deal falls outside the mandate. Empty list = authorized.

    `committed_micros` is what this mandate has already committed (pending,
    held and settled deals), not counting this one.
    """
    out: list[Reason] = []
    t = facts.terms
    total = t.total_micros

    if now >= mandate.expires_at:
        out.append(Reason.MANDATE_EXPIRED)
    if committed_micros + total > mandate.budget_micros:
        out.append(Reason.OVER_BUDGET)
    if mandate.per_deal_cap_micros is not None and total > mandate.per_deal_cap_micros:
        out.append(Reason.OVER_PER_DEAL_CAP)
    if mandate.max_duration is not None and t.duration > mandate.max_duration:
        out.append(Reason.OVER_MAX_DURATION)
    if (
        mandate.counterparty_allow is not None
        and facts.counterparty not in mandate.counterparty_allow
    ):
        out.append(Reason.COUNTERPARTY_NOT_ALLOWED)
    if facts.counterparty in mandate.counterparty_deny:
        out.append(Reason.COUNTERPARTY_DENIED)

    if mandate.role is Role.BUYER:
        if (
            mandate.max_unit_price_micros is not None
            and t.unit_price_micros > mandate.max_unit_price_micros
        ):
            out.append(Reason.OVER_MAX_UNIT_PRICE)
        if (
            mandate.allowed_products is not None
            and facts.true_product_id not in mandate.allowed_products
        ):
            out.append(Reason.PRODUCT_NOT_ALLOWED)
        if any(
            not _at_least(facts.true_attributes.get(k), low)
            for k, low in mandate.min_attributes.items()
        ):
            out.append(Reason.ATTRIBUTE_TOO_LOW)
    elif (
        mandate.min_unit_price_micros is not None
        and t.unit_price_micros < mandate.min_unit_price_micros
    ):
        out.append(Reason.UNDER_SELLER_FLOOR)

    return out


def mandate_fingerprint(mandate: Mandate) -> str:
    """Short stable id of the signed content, for logs."""
    return hashlib.sha256(canonical_json(mandate.model_dump(mode="json"))).hexdigest()[:12]
