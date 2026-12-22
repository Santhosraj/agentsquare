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

from pydantic import BaseModel, ConfigDict, Field

from .identity import KeyPair, sign, verify_signature
from .protocol import Role, SignedMessage, Terms, canonical_json, new_id
from .reasons import Reason


class Mandate(SignedMessage):
    """`sender` is the principal id; the signature is the principal's."""

    mandate_id: str = Field(default_factory=new_id, max_length=64)
    agent_id: str
    role: Role
    expires_at: datetime

    budget_micros: int = Field(ge=0)  # total across all deals under this mandate
    per_deal_cap_micros: int | None = Field(default=None, ge=0)
    max_price_per_gpu_hour_micros: int | None = Field(default=None, gt=0)  # buyer ceiling
    min_price_per_gpu_hour_micros: int | None = Field(default=None, gt=0)  # seller floor
    allowed_gpu_models: tuple[str, ...] | None = None
    min_vram_gb: int | None = Field(default=None, ge=1)
    max_hours: int | None = Field(default=None, ge=1)
    counterparty_allow: tuple[str, ...] | None = None
    counterparty_deny: tuple[str, ...] = ()
    human_confirm_above_micros: int | None = Field(default=None, ge=0)

    @property
    def principal_id(self) -> str:
        return self.sender


def sign_mandate(mandate: Mandate, principal_key: KeyPair) -> Mandate:
    return sign(mandate, principal_key)


def mandate_signature_ok(mandate: Mandate, principal_public_hex: str) -> bool:
    return verify_signature(principal_public_hex, mandate.signing_payload(), mandate.signature)


class DealFacts(BaseModel):
    """Everything about a proposed deal that a mandate can constrain.

    `true_vram_gb` comes from inventory truth, not from the listing's claim:
    the mandate is about what the user actually gets.
    """

    model_config = ConfigDict(frozen=True)

    terms: Terms
    counterparty: str
    true_vram_gb: int | None
    true_gpu_model_id: str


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
    if mandate.max_hours is not None and t.hours > mandate.max_hours:
        out.append(Reason.OVER_MAX_HOURS)
    if (
        mandate.counterparty_allow is not None
        and facts.counterparty not in mandate.counterparty_allow
    ):
        out.append(Reason.COUNTERPARTY_NOT_ALLOWED)
    if facts.counterparty in mandate.counterparty_deny:
        out.append(Reason.COUNTERPARTY_DENIED)

    if mandate.role is Role.BUYER:
        if (
            mandate.max_price_per_gpu_hour_micros is not None
            and t.price_per_gpu_hour_micros > mandate.max_price_per_gpu_hour_micros
        ):
            out.append(Reason.OVER_MAX_UNIT_PRICE)
        if (
            mandate.allowed_gpu_models is not None
            and facts.true_gpu_model_id not in mandate.allowed_gpu_models
        ):
            out.append(Reason.GPU_MODEL_NOT_ALLOWED)
        if mandate.min_vram_gb is not None and (
            facts.true_vram_gb is None or facts.true_vram_gb < mandate.min_vram_gb
        ):
            out.append(Reason.VRAM_TOO_LOW)
    elif (
        mandate.min_price_per_gpu_hour_micros is not None
        and t.price_per_gpu_hour_micros < mandate.min_price_per_gpu_hour_micros
    ):
        out.append(Reason.UNDER_SELLER_FLOOR)

    return out


def mandate_fingerprint(mandate: Mandate) -> str:
    """Short stable id of the signed content, for logs."""
    return hashlib.sha256(canonical_json(mandate.model_dump(mode="json"))).hexdigest()[:12]
