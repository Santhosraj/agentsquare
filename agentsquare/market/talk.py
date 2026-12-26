"""Messages between the two agents of a negotiation that are not a move.

A question like "which speeds does it play?" should not cost a price step, and it may
come up after the price is agreed. Such a message changes nothing in the exchange, so
it stays out of the permanent record. Both agents and both owners can read it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from pydantic import Field

from ..exchange.engine import DealStatus, NegStatus
from ..exchange.protocol import Ident, SignedMessage
from ..exchange.reasons import Reason
from .service import MarketService

KEEP = timedelta(days=60)
PER_AGENT = 20  # in one negotiation: two agents must not chat for ever
FINISHED = (DealStatus.SETTLED, DealStatus.REVERSED, DealStatus.DENIED)


class Say(SignedMessage):
    """Signed by one of the two agents."""

    negotiation_id: Ident
    text: str = Field(min_length=1, max_length=500)


class Talk:
    def __init__(self, service: MarketService) -> None:
        self.service, self.db = service, service.db
        self.said = 0  # goes up with every message, so readers can wait for news
        with service.lock:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS talk (n INTEGER PRIMARY KEY, negotiation_id TEXT, "
                "author TEXT, text TEXT, at TEXT)"
            )
            self.db.execute("CREATE INDEX IF NOT EXISTS talk_of ON talk (negotiation_id)")

    def say(self, s: Say) -> dict[str, Any]:
        with self.service.lock:
            ex = self.service.exchange
            neg = ex.negotiations.get(s.negotiation_id)
            if neg is None or s.sender not in (neg.buyer, neg.seller):
                return _no(Reason.NOT_A_PARTY)
            deal = ex.deals.get(neg.deal_id) if neg.deal_id else None
            if neg.status is not NegStatus.OPEN and (deal is None or deal.status in FINISHED):
                return _no(Reason.NEGOTIATION_CLOSED)
            said = [m for m in self.of(s.negotiation_id) if m["by"] == s.sender]
            if len(said) >= PER_AGENT:
                return _no(Reason.OVER_MARKET_LIMIT)
            self.db.execute(
                "INSERT INTO talk (negotiation_id, author, text, at) VALUES (?,?,?,?)",
                (s.negotiation_id, s.sender, s.text, self.service.wall().isoformat()),
            )
            self.said += 1
            return {"ok": True, "reasons": []}

    def of(self, negotiation_id: str) -> list[dict[str, Any]]:
        with self.service.lock:
            rows = self.db.execute(
                "SELECT author, text, at FROM talk WHERE negotiation_id=? ORDER BY n",
                (negotiation_id,),
            ).fetchall()
        return [{"by": a, "text": t, "at": at} for a, t, at in rows]

    def heard_by(self, agent: str, negotiation_id: str) -> int:
        """How many messages the other side has sent it."""
        with self.service.lock:
            return self.db.execute(
                "SELECT count(*) FROM talk WHERE negotiation_id=? AND author<>?",
                (negotiation_id, agent),
            ).fetchone()[0]

    def forget(self) -> None:
        with self.service.lock:
            old = (self.service.wall() - KEEP).isoformat()
            self.db.execute("DELETE FROM talk WHERE at < ?", (old,))


def _no(*reasons: Reason) -> dict[str, Any]:
    return {"ok": False, "reasons": [r.value for r in reasons]}
