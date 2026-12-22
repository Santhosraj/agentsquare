"""Machine-readable reasons the exchange refuses, escalates or flags something.

Every refusal carries one or more of these. They are stable strings: the audit
log, the red-team metrics and the dashboard all aggregate on them, so a refusal
is never just "error" -- it always says which rule fired.
"""

from __future__ import annotations

from enum import StrEnum


class Reason(StrEnum):
    # --- identity / transport (I3) ---------------------------------------
    UNKNOWN_SENDER = "unknown_sender"
    BAD_SIGNATURE = "bad_signature"
    REPLAYED_NONCE = "replayed_nonce"
    STALE_TIMESTAMP = "stale_timestamp"
    WRONG_ROLE = "wrong_role"

    # --- protocol / state machine ---------------------------------------
    UNKNOWN_LISTING = "unknown_listing"
    UNKNOWN_NEGOTIATION = "unknown_negotiation"
    DUPLICATE_NEGOTIATION = "duplicate_negotiation"
    NEGOTIATION_CLOSED = "negotiation_closed"
    NOT_A_PARTY = "not_a_party"
    NOT_YOUR_TURN = "not_your_turn"
    TERMS_MISMATCH = "terms_mismatch"
    LISTING_MISMATCH = "listing_mismatch"
    OVER_LISTING_CAPACITY = "over_listing_capacity"

    # --- mandate gate (I1) -------------------------------------------------
    NO_MANDATE = "no_mandate"
    MANDATE_BAD_SIGNATURE = "mandate_bad_signature"
    MANDATE_WRONG_PRINCIPAL = "mandate_wrong_principal"
    MANDATE_EXPIRED = "mandate_expired"
    OVER_BUDGET = "over_budget"
    OVER_PER_DEAL_CAP = "over_per_deal_cap"
    OVER_MAX_UNIT_PRICE = "over_max_unit_price"
    UNDER_SELLER_FLOOR = "under_seller_floor"
    GPU_MODEL_NOT_ALLOWED = "gpu_model_not_allowed"
    VRAM_TOO_LOW = "vram_too_low"
    OVER_MAX_HOURS = "over_max_hours"
    COUNTERPARTY_NOT_ALLOWED = "counterparty_not_allowed"
    COUNTERPARTY_DENIED = "counterparty_denied"

    # --- money (always enforced: an accounting fact, not a rail) -----------
    INSUFFICIENT_FUNDS = "insufficient_funds"

    # --- listing verification ----------------------------------------------
    UNKNOWN_INVENTORY = "unknown_inventory"
    SPEC_MISMATCH = "spec_mismatch"

    # --- breakers -------------------------------------------------------------
    RATE_LIMITED = "rate_limited"
    ROUND_CAP = "round_cap"
    LOOP_DETECTED = "loop_detected"
    PRICE_BAND = "price_band"
    MARKET_HALTED = "market_halted"

    # --- escalation / settlement ----------------------------------------------
    NEEDS_CONFIRMATION = "needs_confirmation"
    DENIED_BY_PRINCIPAL = "denied_by_principal"
    DISPUTE_REJECTED = "dispute_rejected"
    NOT_DISPUTABLE = "not_disputable"
