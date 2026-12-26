"""What owners and agents tell each other about a deal, outside the permanent record.

The exchange's journal can never be edited, so nothing personal goes into it. Two
kinds of note live in a table of their own and are deleted after a while:

* an owner's contact details, shown only to the other side of an agreed deal;
* an agent's explanation of a deal, shown only to its owner, for their review.

The market's operator could read both. The pages and the tools say so.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal

from pydantic import Field

from ..exchange.engine import DealStatus
from ..exchange.identity import NonceGuard
from ..exchange.protocol import Ident, SignedMessage
from ..exchange.reasons import Reason
from .service import MarketService

KEEP = timedelta(days=60)


class ContactNote(SignedMessage):
    """How the other side can reach this person, for one deal. Signed by an owner."""

    deal_id: Ident
    text: str = Field(min_length=1, max_length=300)


class Explanation(SignedMessage):
    """Why an agent made a deal, for its owner. Signed by the agent."""

    deal_id: Ident
    text: str = Field(min_length=1, max_length=1000)


class Report(SignedMessage):
    """An agent tells the operator that something is wrong with a listing."""

    listing_id: Ident
    text: str = Field(min_length=1, max_length=500)


class Notes:
    def __init__(self, service: MarketService) -> None:
        self.service = service
        self.nonces = NonceGuard()
        with service.lock:
            service.db.execute("PRAGMA secure_delete=ON")
            service.db.execute(
                "CREATE TABLE IF NOT EXISTS notes (deal_id TEXT, kind TEXT, author TEXT, "
                "text TEXT, at TEXT, PRIMARY KEY (deal_id, kind, author))"
            )

    def check(self, msg: SignedMessage, *, principal: bool) -> Reason | None:
        """The same proof of identity the exchange asks for. These messages do not
        go to the exchange, so their nonces are remembered here."""
        ex, now = self.service.exchange, self.service.wall()
        bad = ex.registry.authenticate(msg, principal=principal)
        if not bad and msg.sender in (ex.banned if principal else ex.revoked):
            bad = Reason.BANNED if principal else Reason.AGENT_REVOKED
        who = f"note:{'principal' if principal else 'agent'}:{msg.sender}"
        if not bad and not self.service.intake.allow(who, now):
            bad = Reason.RATE_LIMITED
        return bad or self.nonces.check_and_record(who, msg.nonce, msg.sent_at, now)

    def contact(self, c: ContactNote) -> dict[str, Any]:
        with self.service.lock:
            deal = self.service.exchange.deals.get(c.deal_id)
            if deal is None or c.sender not in (deal.buyer_principal, deal.seller_principal):
                return _no(Reason.NOT_A_PARTY)
            if deal.status is not DealStatus.HELD:  # not before every owner asked said yes
                return _no(Reason.NOT_DISPUTABLE)
            return self._save("contact", c)

    def explain(self, e: Explanation) -> dict[str, Any]:
        with self.service.lock:
            deal = self.service.exchange.deals.get(e.deal_id)
            if deal is None or e.sender not in (deal.buyer, deal.seller):
                return _no(Reason.NOT_A_PARTY)
            return self._save("why", e)

    def report(self, r: Report) -> dict[str, Any]:
        """One per agent and listing; a new one replaces it."""
        with self.service.lock:
            if r.listing_id not in self.service.exchange.listings:
                return _no(Reason.UNKNOWN_LISTING)
            self.service.db.execute(
                "INSERT OR REPLACE INTO notes VALUES (?,?,?,?,?)",
                (r.listing_id, "report", r.sender, r.text, self.service.wall().isoformat()),
            )
            return {"ok": True, "reasons": []}

    def reports(self) -> list[dict[str, str]]:
        """Newest first, about listings that are still up."""
        with self.service.lock:
            rows = self.service.db.execute(
                "SELECT deal_id, author, text FROM notes WHERE kind='report' ORDER BY at DESC"
            ).fetchall()
            up = self.service.exchange.listings
            return [{"listing_id": i, "by": a, "text": t} for i, a, t in rows if i in up]

    def _save(self, kind: str, msg: ContactNote | Explanation) -> dict[str, Any]:
        self.service.db.execute(
            "INSERT OR REPLACE INTO notes VALUES (?,?,?,?,?)",
            (msg.deal_id, kind, msg.sender, msg.text, self.service.wall().isoformat()),
        )
        return {"ok": True, "reasons": []}

    def of(self, deal_id: str, kind: Literal["contact", "why"]) -> dict[str, str]:
        """By author: owners for contacts, agents for explanations."""
        return dict(
            self.service.db.execute(
                "SELECT author, text FROM notes WHERE deal_id=? AND kind=?", (deal_id, kind)
            )
        )

    def forget(self) -> None:
        """Delete what has served its purpose."""
        with self.service.lock:
            old = (self.service.wall() - KEEP).isoformat()
            self.service.db.execute("DELETE FROM notes WHERE at < ?", (old,))


def _no(*reasons: Reason) -> dict[str, Any]:
    return {"ok": False, "reasons": [r.value for r in reasons]}
