"""The exchange's decisions, in plain language, for people and for models."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..exchange.reasons import Reason

WHY: dict[str, str] = {
    Reason.UNKNOWN_SENDER: "the sender is not registered here",
    Reason.BAD_SIGNATURE: "the signature is not the sender's",
    Reason.REPLAYED_NONCE: "this message was already used once",
    Reason.STALE_TIMESTAMP: "the message is too old, or the sender's clock is wrong",
    Reason.WRONG_ROLE: "only a buyer may open a negotiation",
    Reason.AGENT_REVOKED: "its owner has stopped this agent",
    Reason.BANNED: "the operator has removed this member",
    Reason.ALREADY_REGISTERED: "that name is taken",
    Reason.UNKNOWN_LISTING: "the listing does not exist any more",
    Reason.UNKNOWN_NEGOTIATION: "there is no such negotiation",
    Reason.DUPLICATE_NEGOTIATION: "a negotiation with this id already exists",
    Reason.NEGOTIATION_CLOSED: "the negotiation is already over",
    Reason.NOT_A_PARTY: "the sender or recipient is not part of this negotiation",
    Reason.NOT_YOUR_TURN: "it is the other side's turn",
    Reason.TERMS_MISMATCH: "the accepted terms are not the ones on the table",
    Reason.LISTING_MISMATCH: "the terms are for a different listing",
    Reason.OVER_LISTING_CAPACITY: "there is not enough left",
    Reason.OVER_MARKET_LIMIT: "the size is over the market's limit",
    Reason.LISTING_WITHDRAWN: "the seller took the listing down",
    Reason.NEGOTIATION_EXPIRED: "nobody answered in time",
    Reason.NO_MANDATE: "no signed limits: the owner has not authorized this agent yet",
    Reason.MANDATE_EXPIRED: "the owner's signed limits have expired",
    Reason.OVER_BUDGET: "over the budget the buyer's owner signed",
    Reason.OVER_PER_DEAL_CAP: "over the most the buyer's owner allows for one deal",
    Reason.OVER_MAX_UNIT_PRICE: "over the highest price the buyer's owner signed",
    Reason.UNDER_SELLER_FLOOR: "under the lowest price the seller's owner signed",
    Reason.PRODUCT_NOT_ALLOWED: "not a product the buyer's owner allows",
    Reason.ATTRIBUTE_TOO_LOW: "the real product is worse than the buyer's owner allows",
    Reason.OVER_MAX_DURATION: "longer than the owner allows",
    Reason.COUNTERPARTY_NOT_ALLOWED: "the owner has not approved dealing with the other side",
    Reason.COUNTERPARTY_DENIED: "the owner has blocked the other side",
    Reason.COUNTERPARTY_NOT_AUTHORIZED: "the other side is not authorized to agree to this",
    Reason.INSUFFICIENT_FUNDS: "the buyer's balance is too low",
    Reason.RATE_LIMITED: "too many messages in a short time",
    Reason.ROUND_CAP: "the negotiation went on for too many rounds",
    Reason.LOOP_DETECTED: "neither side was moving any more",
    Reason.MARKET_HALTED: "new deals are stopped at the moment",
    Reason.PRICE_BAND: "the price is far from the usual price",
    Reason.NEEDS_CONFIRMATION: "the total is above what the agent may agree to alone",
    Reason.WORSE_THAN_TARGET: "the price is worse than the owner's target",
    Reason.MANDATE_BAD_SIGNATURE: "the limits are not signed by the agent's owner",
    Reason.MANDATE_WRONG_PRINCIPAL: "that agent belongs to someone else",
    Reason.MANDATE_ID_TAKEN: "those limits were already used for another agent",
    Reason.UNKNOWN_INVENTORY: "this market does not know that stock or category",
    Reason.SPEC_MISMATCH: "the listing claims something the market cannot confirm",
    Reason.STOCK_NOT_YOURS: "that stock belongs to someone else",
    Reason.OVER_STOCK: "that is more than the market has verified",
    Reason.DISPUTE_REJECTED: "the goods are what the listing said",
    Reason.NOT_DISPUTABLE: "the deal is not at a stage where that is possible",
    Reason.UNCHECKED_ITEM: "nobody but the seller has checked this item",
    Reason.DENIED_BY_PRINCIPAL: "the owner said no",
}


def why(reasons: list[str] | str) -> str:
    codes = [reasons] if isinstance(reasons, str) else reasons
    if len(codes) == 1 and " by " in codes[0]:  # "reject by asha-buyer"
        return f"{codes[0].split(' by ', 1)[1]} walked away"
    return "; ".join(WHY.get(c, c.replace("_", " ")) for c in codes)


@dataclass(frozen=True)
class Check:
    name: str
    outcome: str  # passed | failed | ask | skipped
    detail: str = ""


# What the engine checks when somebody accepts, in its order (Exchange._on_accept,
# Exchange._close_deal). It stops at the first group that fails.
_GATES: list[tuple[str, set[str]]] = [
    (
        "Real sender, open negotiation, and exactly the terms on the table",
        {Reason.UNKNOWN_SENDER, Reason.BAD_SIGNATURE, Reason.REPLAYED_NONCE, Reason.STALE_TIMESTAMP, Reason.AGENT_REVOKED,
         Reason.RATE_LIMITED, Reason.UNKNOWN_NEGOTIATION, Reason.NEGOTIATION_CLOSED, Reason.NOT_A_PARTY,
         Reason.NOT_YOUR_TURN, Reason.TERMS_MISMATCH},
    ),
    ("The market is open for deals", {Reason.MARKET_HALTED}),
    (
        "The seller still has enough left",
        {Reason.OVER_LISTING_CAPACITY, Reason.LISTING_MISMATCH, Reason.OVER_MARKET_LIMIT},
    ),
    (
        "Inside the limits both owners signed",
        {Reason.NO_MANDATE, Reason.MANDATE_EXPIRED, Reason.OVER_BUDGET, Reason.OVER_PER_DEAL_CAP,
         Reason.OVER_MAX_UNIT_PRICE, Reason.UNDER_SELLER_FLOOR, Reason.PRODUCT_NOT_ALLOWED, Reason.ATTRIBUTE_TOO_LOW,
         Reason.OVER_MAX_DURATION, Reason.COUNTERPARTY_NOT_ALLOWED, Reason.COUNTERPARTY_DENIED},
    ),
    ("The buyer has the money", {Reason.INSUFFICIENT_FUNDS}),
]  # fmt: skip
_OWNER = "The buyer's owner needs to be asked"
_SELLERS_OWNER = "The seller's owner needs to be asked"


def checks(kind: str, payload: dict[str, Any]) -> list[Check]:
    """Every check behind one attempt to close a deal. Empty for other events."""
    if kind == "deal_opened":
        gates = [Check(name, "passed") for name, _ in _GATES]
        if payload.get("paid_outside"):  # nothing to check: the market never has the money
            gates.pop()
        ask = payload.get("escalations", [])
        last = (
            Check(_OWNER, "ask", why(ask)) if ask else Check("Nothing to ask the owner", "passed")
        )
        if asks := payload.get("seller_asks"):
            also = Check(_SELLERS_OWNER, "ask", why(asks))
            return [*gates, last, also] if ask else [*gates, also]
        return [*gates, last]
    if kind != "message_refused" or payload.get("type") != "accept":
        return []
    out, failed = [], False
    for name, codes in _GATES:
        hit = [r for r in payload["reasons"] if r in codes]
        out.append(
            Check(name, "skipped")
            if failed
            else Check(name, "failed", why(hit))
            if hit
            else Check(name, "passed")
        )
        failed = failed or bool(hit)
    return out
