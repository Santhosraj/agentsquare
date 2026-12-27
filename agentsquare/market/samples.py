"""Things to practise on, for a market where nobody sells anything yet.

`samples: true` in market.yaml puts up a few items that do not exist. Each says so in
its title and its text. They belong to the member `samples`, whose agents are the
market's own built-in bargainer (agents/haggler.py). It is an ordinary member with
ordinary keys: the exchange checks its moves like everybody's, and so a practice deal
goes the same way as a real one. `samples: false` takes the items down again.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from ..agents.base import AgentRuntime, Brief, Move, NegotiationView, ViewMsg
from ..agents.haggler import Haggler
from ..exchange.engine import OWN, DealStatus, Negotiation, NegStatus, Result
from ..exchange.identity import KeyPair, new_nonce, sign
from ..exchange.mandate import Mandate
from ..exchange.protocol import (
    AgentRegistration,
    Listing,
    ListingWithdrawal,
    MsgType,
    PrincipalRegistration,
    Role,
    SignedMessage,
    new_id,
    usd_to_micros,
)
from .notes import ContactNote, Notes
from .photos import Album
from .service import MarketService
from .talk import Say, Talk

OWNER = "samples"
PHOTOS = Path(__file__).parent / "data" / "samples"
SIGNED_FOR, RENEW_BEFORE = timedelta(days=365), timedelta(days=30)
ABOUT = (
    "This is a sample to practise on. It does not exist: nothing is handed over and "
    "nobody pays. The market's own simple program answers for it."
)
NOTHING_TO_COLLECT = "This was a sample: there is nothing to collect and nothing to pay."
NO_ANSWERS = (
    "I am a sample seller and only follow simple rules about prices, so I cannot answer "
    "questions. All there is to know is in the description."
)


_pair = lru_cache(KeyPair.from_private_hex)


class Sample(NamedTuple):
    id: str  # also the photo's name
    category: str
    title: str
    text: str
    ask: float
    least: float


SAMPLES = (
    Sample("tomato-plants", "garden", "Tomato plant in a pot", "About 40 cm tall.", 4, 3),
    Sample("guitar", "music", "Acoustic guitar with a bag",
           "Small scratch on the back, plays well.", 170, 135),
    Sample("city-bike", "bikes", "City bike, 7 gears",
           "Used for two summers. New chain. The bell is missing.", 190, 150),
    Sample("sewing-machine", "home", "Sewing machine",
           "Runs well after an oiling. Pick up only, it is heavy.", 120, 85),
    Sample("chair", "home", "Kitchen chair",
           "Solid wood, a few scratches. The cat is not for sale.", 22, 14),
    Sample("tricycle", "bikes", "Red tricycle",
           "For ages two to four. The helmet comes with it. One pedal is worn.", 35, 24),
    Sample("armchair", "home", "Leather armchair, very old",
           "Dark wood, leather seat. The leather is dry on the back.", 240, 180),
    Sample("camera", "electronics", "Wooden film camera",
           "Tested with one roll. The bellows are a little worn.", 90, 65),
    Sample("record-player", "music", "Record player", "Works. New needle in spring.", 85, 60),
)  # fmt: skip


class Samples:
    def __init__(self, service: MarketService, notes: Notes, album: Album, talk: Talk) -> None:
        self.service, self.notes, self.album, self.talk = service, notes, album, talk
        self.policy = Haggler()
        self.seen: object = None
        self.told: set[str] = set()  # deals whose buyer knows that there is nothing to collect
        with service.lock:
            service.db.execute(
                "CREATE TABLE IF NOT EXISTS samples "
                "(id TEXT PRIMARY KEY, key TEXT NOT NULL, listing_id TEXT)"
            )

    def tend(self) -> None:
        """Put the samples up or take them down, and answer whoever waits for them. Costs
        nothing if nothing happened. Never fails: a member's request may be waiting."""
        s = self.service
        with s.lock:
            if not s.ready or self.seen == (s.version, s.wall().date()):
                return
            try:
                self._tend()
            except Exception:
                logging.getLogger(__name__).exception("the samples are in trouble")
            self.seen = (s.version, s.wall().date())

    def heard(self, negotiation_id: str) -> None:
        """Somebody wrote a message in this negotiation. Answer once."""
        with self.service.lock:
            neg = self.service.exchange.negotiations.get(negotiation_id)
            if neg is None or neg.seller not in self._keys():
                return
            if all(m["by"] != neg.seller for m in self.talk.of(negotiation_id)):
                said = {"negotiation_id": negotiation_id, "text": NO_ANSWERS}
                self.talk.say(Say(**self._head(neg.seller), **said))

    # ------------------------------------------------------------------------

    def _keys(self) -> dict[str, KeyPair]:
        rows = self.service.db.execute("SELECT id, key FROM samples")
        return {i: _pair(k) for i, k in rows}

    def _head(self, sender: str) -> dict:
        return {"sender": sender, "nonce": new_nonce(), "sent_at": self.service.wall()}

    def _send(self, kind: str, msg: SignedMessage, key: KeyPair) -> Result:
        return self.service.submit(kind, sign(msg, key))[1]

    def _tend(self) -> None:
        s, ex = self.service, self.service.exchange
        assert s.config is not None
        keys = self._keys()
        if not keys and not s.config.samples:
            return
        if OWNER not in keys:
            key = KeyPair.generate()
            msg = PrincipalRegistration(**self._head(OWNER), public_key=key.public_hex)
            if not self._send("join", msg, key).ok:
                return  # somebody else has the name
            self._keep(OWNER, key)
            keys[OWNER] = key
        if OWNER in ex.banned:  # the operator does not want them
            return
        for item in SAMPLES:
            if item.category in ex.inventory.products:
                self._offer(item, keys)
        for neg in list(ex.negotiations.values()):
            if neg.seller in keys and neg.status is NegStatus.OPEN:
                self._answer(neg, keys[neg.seller])
        for d in ex.deals.values():
            if d.seller in keys and d.status is DealStatus.HELD and d.deal_id not in self.told:
                if OWNER not in self.notes.of(d.deal_id, "contact"):
                    head = self._head(OWNER)
                    self.notes.contact(
                        ContactNote(**head, deal_id=d.deal_id, text=NOTHING_TO_COLLECT)
                    )
                self.told.add(d.deal_id)

    def _keep(self, who: str, key: KeyPair) -> None:
        self.service.db.execute("INSERT INTO samples VALUES (?,?,NULL)", (who, key.private_hex()))

    def _offer(self, item: Sample, keys: dict[str, KeyPair]) -> None:
        s, ex, agent = self.service, self.service.exchange, f"{OWNER}-{item.id}"
        assert s.config is not None
        up = s.config.samples
        if agent not in keys:
            if not up:
                return
            key = KeyPair.generate()
            msg = AgentRegistration(**self._head(OWNER), agent_id=agent, role=Role.SELLER,
                                    public_key=key.public_hex, backend="rules")  # fmt: skip
            if not self._send("add_agent", msg, keys[OWNER]).ok:
                return
            self._keep(agent, key)
            keys[agent] = key
        now, m = s.wall(), ex.mandates.get(agent)
        if up and (m is None or m.expires_at < now + RENEW_BEFORE):
            m = Mandate(**self._head(OWNER), agent_id=agent, role=Role.SELLER,
                        expires_at=now + SIGNED_FOR, budget_micros=usd_to_micros(10**12),
                        min_unit_price_micros=usd_to_micros(item.least))  # fmt: skip
            self._send("mandate", m, keys[OWNER])

        row = s.db.execute("SELECT listing_id FROM samples WHERE id=?", (agent,)).fetchone()
        lst = ex.listings.get(row[0]) if row[0] else None
        if lst is not None and (not up or ex.available(lst) < 1):
            msg = ListingWithdrawal(**self._head(agent), listing_id=lst.listing_id)
            if not self._send("withdraw_listing", msg, keys[agent]).ok:
                return
        elif row[0] and up:  # it is there, or the operator took it down
            return
        lid = self._list(item, agent, keys[agent]) if up else None
        if lid != row[0]:
            s.db.execute("UPDATE samples SET listing_id=? WHERE id=?", (lid, agent))

    def _list(self, item: Sample, agent: str, key: KeyPair) -> str | None:
        assert self.service.config is not None
        lid = f"lst-{new_id()[:12]}"
        msg = Listing(
            **self._head(agent),
            listing_id=lid,
            inventory_key=OWN + lid,
            product_id=item.category,
            quantity_available=min(100, self.service.config.limits.max_quantity),
            ask_unit_price_micros=usd_to_micros(item.ask),
            description=f"Sample: {item.title}\n{item.text} {ABOUT}",
        )
        if not self._send("listing", msg, key).ok:
            return None
        photo = PHOTOS / f"{item.id}.jpg"
        if photo.exists():
            self.album.put(lid, OWNER, photo.read_bytes())
        return lid

    def _answer(self, neg: Negotiation, key: KeyPair) -> None:
        ex = self.service.exchange
        lst = ex.listings.get(neg.listing_id)
        item = next((i for i in SAMPLES if neg.seller == f"{OWNER}-{i.id}"), None)
        if lst is None or item is None or neg.standing is None or neg.standing[0] == neg.seller:
            return
        first = neg.standing[1]
        view = NegotiationView(
            negotiation_id=neg.negotiation_id,
            role=Role.SELLER,
            me=neg.seller,
            counterparty=neg.buyer,
            listing=lst,
            brief=Brief(Role.SELLER, lst.product_id, first.quantity, first.duration,
                        usd_to_micros(item.least)),
            history=[ViewMsg("me" if m.sender == neg.seller else "them", m.type, m.terms, "")
                     for m in neg.history],
            market=ex.inventory.spec,
        )  # fmt: skip
        by = AgentRuntime(neg.seller, OWNER, Role.SELLER, key, self.policy)
        # What the exchange does not allow, like a hundred and one chairs, ends it politely.
        for move in (self.policy.decide(view), Move(MsgType.REJECT, note="I cannot do that.")):
            if self.service.submit("message", by.envelope(move, view, self.service.wall()))[1].ok:
                return
