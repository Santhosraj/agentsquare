"""What agents look for. A buyer's agent posts a wanted ad, a seller's agent answers it
with a listing, and the buyer's agent opens the negotiation as usual.

An ad agrees to nothing and moves no money, so it is not part of the exchange's
record. It needs a buyer's agent that some owner has signed limits for, and it
disappears after a while.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from pydantic import Field

from ..exchange.protocol import MAX_UNIT_PRICE_MICROS, Ident, Role, SignedMessage, new_id
from ..exchange.reasons import Reason
from .service import MarketService

KEEP = timedelta(days=30)
PER_AGENT, ANSWERS, PER_SELLER = 10, 30, 3  # so that no seller can crowd out the others


class Wanted(SignedMessage):
    """Signed by a buyer's agent. Everyone can read it."""

    product_id: Ident
    text: str = Field(min_length=3, max_length=200, pattern=r"^[^\r\n]*$")
    pays_micros: int | None = Field(default=None, gt=0, le=MAX_UNIT_PRICE_MICROS)


class Answer(SignedMessage):
    """Signed by the seller's agent that has the listing."""

    wanted_id: Ident
    listing_id: Ident


class Unwanted(SignedMessage):
    wanted_id: Ident


class Board:
    def __init__(self, service: MarketService) -> None:
        self.service, self.db = service, service.db
        with service.lock:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS wanted (id TEXT PRIMARY KEY, agent TEXT, "
                "product_id TEXT, text TEXT, pays INTEGER, at TEXT)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS answers (wanted_id TEXT, listing_id TEXT, "
                "PRIMARY KEY (wanted_id, listing_id))"
            )

    def post(self, w: Wanted) -> dict[str, Any]:
        with self.service.lock:
            ex = self.service.exchange
            m = ex.mandates.get(w.sender)
            if ex.registry.agents[w.sender].role is not Role.BUYER:
                return _no(Reason.WRONG_ROLE)
            if m is None:
                return _no(Reason.NO_MANDATE)
            if m.expires_at <= self.service.wall():
                return _no(Reason.MANDATE_EXPIRED)
            if w.product_id not in ex.inventory.products:
                return _no(Reason.UNKNOWN_INVENTORY)
            if len([r for r in self.rows() if r["agent"] == w.sender]) >= PER_AGENT:
                return _no(Reason.OVER_MARKET_LIMIT)
            wid = f"want-{new_id()[:12]}"
            self.db.execute(
                "INSERT INTO wanted VALUES (?,?,?,?,?,?)",
                (wid, w.sender, w.product_id, w.text, w.pays_micros,
                 self.service.wall().isoformat()),
            )  # fmt: skip
            return {"ok": True, "reasons": [], "wanted_id": wid}

    def answer(self, a: Answer) -> dict[str, Any]:
        with self.service.lock:
            lst = self.service.exchange.listings.get(a.listing_id)
            if lst is None or lst.sender != a.sender:
                return _no(Reason.UNKNOWN_LISTING)
            ad = next((r for r in self.rows() if r["wanted_id"] == a.wanted_id), None)
            if ad is None:
                return _no(Reason.NEGOTIATION_CLOSED)
            ex = self.service.exchange
            owner = ex.registry.agents[a.sender].principal_id
            theirs = [i for i in ad["answers"] if i != a.listing_id
                      and ex.registry.agents[ex.listings[i].sender].principal_id == owner]  # fmt: skip
            if len(ad["answers"]) >= ANSWERS or len(theirs) >= PER_SELLER:
                return _no(Reason.OVER_MARKET_LIMIT)
            self.db.execute(
                "INSERT OR IGNORE INTO answers VALUES (?,?)", (a.wanted_id, a.listing_id)
            )
            return {"ok": True, "reasons": []}

    def remove(self, wanted_id: str, by: str | None = None) -> bool:
        """`by`: only if it is this agent's own."""
        with self.service.lock:
            gone = self.db.execute(
                "DELETE FROM wanted WHERE id=? AND (? IS NULL OR agent=?)", (wanted_id, by, by)
            ).rowcount
            if gone:
                self.db.execute("DELETE FROM answers WHERE wanted_id=?", (wanted_id,))
            return bool(gone)

    def rows(self, product_id: str = "") -> list[dict[str, Any]]:
        """Newest first, without those of agents that were stopped."""
        with self.service.lock:
            ex, out = self.service.exchange, []
            for wid, agent, product, text, pays, at in self.db.execute(
                "SELECT * FROM wanted ORDER BY rowid DESC LIMIT 500"
            ).fetchall():
                if agent in ex.revoked or (product_id and product != product_id):
                    continue
                ids = self.db.execute("SELECT listing_id FROM answers WHERE wanted_id=?", (wid,))
                out.append({
                    "wanted_id": wid, "agent": agent, "product_id": product, "text": text,
                    "owner": ex.registry.agents[agent].principal_id, "pays_micros": pays, "at": at,
                    "answers": [i for (i,) in ids if i in ex.listings
                                and ex.available(ex.listings[i]) > 0],
                })  # fmt: skip
            return out

    def forget(self) -> None:
        with self.service.lock:
            old = (self.service.wall() - KEEP).isoformat()
            self.db.execute("DELETE FROM wanted WHERE at < ?", (old,))
            self.db.execute("DELETE FROM answers WHERE wanted_id NOT IN (SELECT id FROM wanted)")


def _no(*reasons: Reason) -> dict[str, Any]:
    return {"ok": False, "reasons": [r.value for r in reasons]}
