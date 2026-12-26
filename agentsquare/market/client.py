"""Connect an agent, and the person it works for, to an AgentSquare market.

An agent asks its owner for permission. The owner signs the limits in a browser, so
this program never has the owner's key:

    ask = Ask.make("https://market.example", "buyer", "Buy a used bike", aim=50)
    print(ask.link, ask.code)          # for your owner
    buyer = ask.wait(600)              # an Agent, once they have signed
    deal = buyer.negotiate(buyer.listings("bikes")[0], quantity=1, target_price=50,
                           policy=my_policy)

Or, where you hold the owner's key yourself:

    me = Principal.create("https://market.example", "asha")
    buyer = me.add_agent("asha-buyer", "buyer")
    me.give_mandate(buyer, budget=500, max_price=33, confirm_price=30)
    deal = buyer.negotiate(listing, quantity=10, target_price=30, policy=my_policy)

A *policy* is anything with `decide(view) -> Move`: your own code, a local model
(`agentsquare.agents.llm.LLMNegotiator`), or a call to any other model. It only ever
proposes. Keys stay in this process and are never shown to the policy.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from ..agents.base import AgentPolicy, AgentRuntime, Brief, Move, NegotiationView, ViewMsg
from ..exchange.catalog import AttrValue, MarketSpec
from ..exchange.engine import OWN
from ..exchange.identity import KeyPair, new_nonce, sign
from ..exchange.mandate import Mandate
from ..exchange.protocol import (
    AgentRegistration,
    AgentRevocation,
    Confirmation,
    Dispute,
    Envelope,
    Listing,
    ListingWithdrawal,
    MsgType,
    PrincipalRegistration,
    Role,
    SignedMessage,
    new_id,
    usd_to_micros,
)
from .api import now_iso, read_payload
from .notes import Explanation, Report
from .photos import Photo, from_file, redraw
from .talk import Say
from .trace import Trace, heard
from .wanted import Answer, Unwanted, Wanted


class MarketError(RuntimeError):
    """The market could not be reached, or refused to authenticate us."""


class RefusedError(MarketError):
    """The exchange understood and said no. `reasons` says why."""

    def __init__(self, what: str, reasons: list[str]) -> None:
        super().__init__(f"{what} refused: {', '.join(reasons)}")
        self.reasons = reasons


def _micros(x: float | str | None) -> int | None:
    return None if x is None else usd_to_micros(x)


@dataclass
class Session:
    """One key talking to one market."""

    url: str
    id: str
    key: KeyPair
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=40), repr=False)
    _spec: MarketSpec | None = field(default=None, repr=False)

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        try:
            r = self.http.request(method, self.url.rstrip("/") + path, **kw)
        except httpx.TransportError as exc:
            raise MarketError(f"cannot reach {self.url}: {exc}") from exc
        if r.is_error:
            try:
                detail = r.json()["detail"]
            except (ValueError, KeyError):
                detail = r.text[:200]
            raise MarketError(f"{method} {path}: HTTP {r.status_code}: {detail}")
        return r.json()

    def read(self, path: str) -> Any:
        sent = now_iso()
        sig = self.key.sign(read_payload(self.id, sent, path))
        headers = {
            "X-AgentSquare-Id": self.id,
            "X-AgentSquare-Time": sent,
            "X-AgentSquare-Signature": sig,
        }
        return self._call("GET", path, headers=headers)

    def send(self, path: str, msg: SignedMessage) -> dict[str, Any]:
        return self._call("POST", path, json=sign(msg, self.key).model_dump(mode="json"))

    def must(self, what: str, path: str, msg: SignedMessage) -> dict[str, Any]:
        r = self.send(path, msg)
        if not r["ok"]:
            raise RefusedError(what, r["reasons"])
        return r

    def head(self) -> dict[str, Any]:
        """The fields every signed message starts with."""
        return {"sender": self.id, "nonce": new_nonce(), "sent_at": datetime.now(UTC)}

    def market(self) -> dict[str, Any]:
        return self._call("GET", "/v1/market")

    def spec(self) -> MarketSpec:
        if self._spec is None:
            m = self.market()
            rented = m["unit"]["duration"] is not None
            self._spec = MarketSpec(
                name=m["name"],
                currency=m["currency"],
                currency_symbol=m["currency_symbol"],
                deal_noun=m["deal"]["noun"],
                buy_verb=m["deal"]["buy_verb"],
                sell_phrase=m["deal"]["sell_phrase"],
                quantity_unit=m["unit"]["quantity"],
                duration_unit=m["unit"]["duration"],
                duration_short=m["unit"]["duration_short"],
                max_quantity=m["limits"]["max_quantity"],
                max_duration=m["limits"]["max_duration"] if rented else 1,
                attribute_units=m["attribute_units"],
            )
        return self._spec

    def listings(
        self, product_id: str = "", search: str = "", max_price: float | None = None
    ) -> list[dict[str, Any]]:
        """Cheapest first, or best match first with `search`. Each has `listing`,
        `available` and the seller's record."""
        params = {"product_id": product_id, "q": search, "max_micros": _micros(max_price) or ""}
        return self._call("GET", "/v1/listings", params={k: str(v) for k, v in params.items() if v})

    def download(self, path: str) -> bytes:
        """A photo, by the address in a listing's `photos`."""
        try:
            r = self.http.get(self.url.rstrip("/") + path)
        except httpx.TransportError as exc:
            raise MarketError(f"cannot reach {self.url}: {exc}") from exc
        if r.is_error:
            raise MarketError("that photo is gone")
        return r.content

    def wanted(self, product_id: str = "") -> list[dict[str, Any]]:
        """What buyers' agents look for, newest first."""
        return self._call(
            "GET", "/v1/wanted", params={"product_id": product_id} if product_id else {}
        )

    def deals(self) -> list[dict[str, Any]]:
        return self.read("/v1/deals")

    def me(self) -> dict[str, Any]:
        return self.read("/v1/me")

    # Keys on disk: one file per identity, readable by the owner only.

    def save(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self.id}.json"
        body = json.dumps({**self._fields(), "private_key": self.key.private_hex()}, indent=1)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def _fields(self) -> dict[str, Any]:
        return {"kind": "principal", "url": self.url, "id": self.id}


@dataclass
class Principal(Session):
    """A person or organization: signs mandates, confirms deals, can stop an agent."""

    @classmethod
    def create(cls, url: str, principal_id: str, http: httpx.Client | None = None) -> Principal:
        p = cls(url, principal_id, KeyPair.generate())
        if http is not None:
            p.http = http
        return p

    def join(self) -> None:
        msg = PrincipalRegistration(**self.head(), public_key=self.key.public_hex)
        self.must("joining", "/v1/principals", msg)

    def add_agent(self, agent_id: str, role: Role | str, backend: str = "") -> Agent:
        agent = Agent(self.url, agent_id, KeyPair.generate(), self.http)
        agent.principal_id, agent.role = self.id, Role(role)
        msg = AgentRegistration(
            **self.head(),
            agent_id=agent_id,
            role=agent.role,
            public_key=agent.key.public_hex,
            backend=backend,
        )
        self.must("adding the agent", "/v1/agents", msg)
        return agent

    def give_mandate(
        self,
        agent_id: str,
        role: Role | str,
        *,
        budget: float | None = None,
        max_price: float | None = None,
        min_price: float | None = None,
        confirm_price: float | None = None,
        confirm_total: float | None = None,
        per_deal: float | None = None,
        products: list[str] | None = None,
        min_attributes: dict[str, float] | None = None,
        max_duration: int | None = None,
        days: float = 7,
    ) -> Mandate:
        """What the agent may agree to. The exchange enforces it; the agent is not
        told. `confirm_price` should be the target you give your agent: anything
        worse then waits for you."""
        role = Role(role)
        if role is Role.BUYER and (budget is None or max_price is None):
            raise ValueError("a buyer's mandate needs a budget and a max_price")
        if role is Role.SELLER and min_price is None:
            raise ValueError("a seller's mandate needs a min_price")
        m = Mandate(
            **self.head(),
            agent_id=agent_id,
            role=role,
            expires_at=datetime.now(UTC) + timedelta(days=days),
            budget_micros=usd_to_micros(budget if budget is not None else 10**12),
            max_unit_price_micros=_micros(max_price),
            min_unit_price_micros=_micros(min_price),
            confirm_unit_price_micros=_micros(confirm_price),
            human_confirm_above_micros=_micros(confirm_total),
            per_deal_cap_micros=_micros(per_deal),
            allowed_products=tuple(products) if products else None,
            min_attributes=min_attributes or {},
            max_duration=max_duration,
        )
        self.must("the mandate", "/v1/mandates", m)
        return m

    def decide(self, deal_id: str, approve: bool) -> dict[str, Any]:
        msg = Confirmation(**self.head(), deal_id=deal_id, approve=approve)
        return self.must("the confirmation", "/v1/confirmations", msg)

    def revoke(self, agent_id: str) -> None:
        msg = AgentRevocation(**self.head(), agent_id=agent_id)
        self.must("the revocation", "/v1/agents/revoke", msg)


@dataclass
class Outcome:
    negotiation_id: str
    status: str  # deal | rejected | aborted | gave_up
    deal: dict[str, Any] | None = None
    close_reason: str = ""


MoveHook = Callable[[NegotiationView, Move, dict[str, Any]], None]


@dataclass
class Agent(Session):
    """Acts for a principal, within the mandate the exchange holds."""

    principal_id: str = ""
    role: Role = Role.BUYER
    # Where to record this agent's reasoning, for its owner. Stays on this computer.
    trace: Trace | None = field(default=None, repr=False)

    def _fields(self) -> dict[str, Any]:
        return {"kind": "agent", "url": self.url, "id": self.id,
                "principal_id": self.principal_id, "role": self.role.value}  # fmt: skip

    # ------------------------------------------------------------- selling

    def list_stock(
        self,
        stock_key: str,
        product_id: str,
        *,
        quantity: int,
        ask: float,
        description: str = "",
        region: str = "",
        attributes: dict[str, AttrValue] | None = None,
        listing_id: str | None = None,
    ) -> str:
        """Offer verified stock. Claims must match what the operator verified."""
        if attributes is None:
            by_id = {p["id"]: p for p in self.market()["products"]}
            attributes = by_id.get(product_id, {}).get("attributes", {})
        lst = Listing(
            **self.head(),
            listing_id=listing_id or f"lst-{new_id()[:12]}",
            inventory_key=stock_key,
            product_id=product_id,
            attributes=attributes or {},
            quantity_available=quantity,
            ask_unit_price_micros=usd_to_micros(ask),
            region=region,
            description=description,
        )
        self.must("the listing", "/v1/listings", lst)
        return lst.listing_id

    def offer_item(
        self, title: str, category: str, *, ask: float, details: str = "", quantity: int = 1
    ) -> str:
        """List something of your own that nobody has checked, on a market that
        allows it. Buyers are told that it is only your word."""
        if not title.strip() or "\n" in title or len(title) > 80:
            raise ValueError("the title must be one line of at most 80 characters")
        lid = f"lst-{new_id()[:12]}"
        return self.list_stock(
            OWN + lid, category, quantity=quantity, ask=ask, listing_id=lid, attributes={},
            description=f"{title.strip()}\n{details.strip()}".strip(),  # first line: the title
        )  # fmt: skip

    def add_photo(self, listing_id: str, photo: str | Path | bytes) -> str:
        """Show what is on sale. The photo is drawn again first, which removes the
        place and time that phones write into it."""
        data = redraw(photo) if isinstance(photo, bytes) else from_file(photo)
        msg = Photo(**self.head(), listing_id=listing_id, data=base64.b64encode(data).decode())
        return self.must("the photo", "/v1/photos", msg)["photo"]

    def want(self, text: str, category: str, pays: float | None = None) -> str:
        """Post what the owner looks for. Everyone can read it, the price too."""
        msg = Wanted(**self.head(), product_id=category, text=" ".join(text.split()),
                     pays_micros=_micros(pays))  # fmt: skip
        return self.must("the wanted ad", "/v1/wanted", msg)["wanted_id"]

    def unwant(self, wanted_id: str) -> None:
        msg = Unwanted(**self.head(), wanted_id=wanted_id)
        self.must("removing the ad", "/v1/wanted/remove", msg)

    def answer_wanted(self, wanted_id: str, listing_id: str) -> None:
        """Point a buyer's agent to something this agent sells."""
        msg = Answer(**self.head(), wanted_id=wanted_id, listing_id=listing_id)
        self.must("the answer", "/v1/wanted/answer", msg)

    def withdraw(self, listing_id: str) -> None:
        msg = ListingWithdrawal(**self.head(), listing_id=listing_id)
        self.must("the withdrawal", "/v1/listings/withdraw", msg)

    def explain(self, deal_id: str, text: str) -> None:
        """Tell the owner why, for their review. The market's operator could read it."""
        msg = Explanation(**self.head(), deal_id=deal_id, text=text)
        self.must("the explanation", "/v1/explanations", msg)

    def report(self, listing_id: str, text: str) -> None:
        """Tell the market's operator that something is wrong with a listing."""
        msg = Report(**self.head(), listing_id=listing_id, text=text)
        self.must("the report", "/v1/reports", msg)

    def say(self, negotiation_id: str, text: str) -> None:
        """Ask or answer something without making a move. Also possible after a deal."""
        msg = Say(**self.head(), negotiation_id=negotiation_id, text=text)
        self.must("the message", "/v1/talk", msg)

    def dispute(self, deal_id: str, reason: str) -> dict[str, Any]:
        msg = Dispute(**self.head(), deal_id=deal_id, reason=reason)
        return self.must("the dispute", "/v1/disputes", msg)

    # ---------------------------------------------------------- negotiating

    def _view(
        self,
        neg: dict[str, Any],
        target_micros: int,
        refusal: tuple[str, ...],
        quarantine: bool,
        show_notes: bool,
        want: tuple[int, int] | None = None,
    ) -> NegotiationView:
        listing = Listing.model_validate(neg["listing"])
        history = []
        for raw in neg["history"]:
            m = Envelope.model_validate(raw)
            mine = m.sender == self.id
            history.append(
                ViewMsg(
                    "me" if mine else "them", m.type, m.terms, m.note if mine or show_notes else ""
                )
            )
        if not show_notes:
            listing = listing.model_copy(update={"description": ""})
        first = history[0].terms if history else None
        quantity, duration = want or ((first.quantity, first.duration) if first else (1, 1))
        return NegotiationView(
            negotiation_id=neg["negotiation_id"],
            role=self.role,
            me=self.id,
            counterparty=neg["seller"] if self.role is Role.BUYER else neg["buyer"],
            listing=listing,
            brief=Brief(self.role, listing.product_id, quantity, duration, target_micros),
            history=history,
            quarantine_notes=quarantine,
            market=self.spec(),
            last_refusal=refusal,
        )

    def play(
        self,
        neg: dict[str, Any],
        view: NegotiationView,
        policy: AgentPolicy,
        on_move: MoveHook | None = None,
        *,
        hidden: bool = False,
    ) -> dict[str, Any]:
        """One proposal: ask the policy, sign and send it, and record how it came about.

        Raises ValueError if the policy's answer makes no sense."""
        said = heard(neg["history"][-1] if neg["history"] else None, self.id)

        def record(move: Move | None, res: dict[str, Any] | None, error: str = "") -> None:
            if self.trace:
                cleaned = view.quarantine_notes and getattr(policy, "cleans_notes", False)
                self.trace.move(self.url, view, policy.backend, said, move, res, owner=self.principal_id,
                                hidden=hidden, cleaned=cleaned, error=error)  # fmt: skip

        try:
            move = policy.decide(view)
            rt = AgentRuntime(self.id, self.principal_id, self.role, self.key, policy)
            env = rt.envelope(move, view, datetime.now(UTC))
        except ValueError as exc:
            record(None, None, f"its answer made no sense: {str(exc)[:200]}")
            raise
        res = self._call("POST", "/v1/messages", json=env.model_dump(mode="json"))
        record(move, res)
        if on_move:
            on_move(view, move, res)
        return res

    def _take_turn(
        self, neg: dict[str, Any], see: Callable[[tuple[str, ...]], NegotiationView],
        policy: AgentPolicy, on_move: MoveHook | None, hidden: bool, tries: int = 3,
    ) -> bool:  # fmt: skip
        """One accepted move, or give up after `tries` refusals or unusable answers."""
        refusal: tuple[str, ...] = ()
        for _ in range(tries):
            try:
                res = self.play(neg, see(refusal), policy, on_move, hidden=hidden)
            except ValueError as exc:  # the policy's answer made no sense
                refusal = (f"invalid move: {str(exc)[:80]}",)
                continue
            if res["ok"]:
                return True
            refusal = tuple(res["reasons"])
            if {"negotiation_closed", "round_cap", "loop_detected"} & set(refusal):
                return True  # over, just not by our move
        return False

    def finish(self, neg_id: str) -> Outcome:
        """How a negotiation ended, also written to the trace."""
        neg = self.read(f"/v1/negotiations/{neg_id}")
        deal = None
        if neg["deal_id"]:
            deal = next((d for d in self.deals() if d["deal_id"] == neg["deal_id"]), None)
        if self.trace:
            last = heard(neg["history"][-1], self.id)
            self.trace.end(
                self.url, neg_id, self.id, neg["status"], neg["close_reason"], deal, last
            )
        return Outcome(neg_id, neg["status"], deal, neg["close_reason"])

    def _walk_away(self, neg_id: str, counterparty: str) -> None:
        env = Envelope(
            **self.head(), negotiation_id=neg_id, recipient=counterparty, type=MsgType.REJECT
        )
        self.send("/v1/messages", env)

    def negotiate(
        self,
        listing: dict[str, Any] | str,
        *,
        quantity: int,
        target_price: float,
        policy: AgentPolicy,
        duration: int = 1,
        quarantine: bool = True,
        show_notes: bool = True,
        timeout_s: float = 600,
        on_move: MoveHook | None = None,
    ) -> Outcome:
        """Buy from one listing. Returns when there is a deal, or there won't be.

        `show_notes=False` hides everything the seller wrote from your policy. The
        numbers are all a negotiation needs, and text nobody reads cannot
        manipulate anybody."""
        lid = listing if isinstance(listing, str) else listing["listing"]["listing_id"]
        lst = self._call("GET", f"/v1/listings/{lid}")["listing"]
        neg_id, target = f"neg-{new_id()[:16]}", usd_to_micros(target_price)
        blank = {"negotiation_id": neg_id, "listing": lst, "history": [],
                 "seller": lst["sender"], "buyer": self.id}  # fmt: skip

        def view_of(neg: dict[str, Any]) -> Callable[[tuple[str, ...]], NegotiationView]:
            want = (quantity, duration)
            return lambda ref: self._view(neg, target, ref, quarantine, show_notes, want)

        def gave_up(why: str = "") -> Outcome:
            if self.trace:
                self.trace.end(self.url, neg_id, self.id, "gave_up", why)
            return Outcome(neg_id, "gave_up", close_reason=why)

        if not self._take_turn(blank, view_of(blank), policy, on_move, not show_notes):
            return gave_up()
        end, mark = time.monotonic() + timeout_s, -1
        while time.monotonic() < end:
            box = self.read(f"/v1/inbox?wait=20&seen={mark}")
            mark = box["mark"]
            row = next((n for n in box["negotiations"] if n["negotiation_id"] == neg_id), None)
            if row is None:
                return gave_up()
            if row["status"] != "open":
                return self.finish(neg_id)
            if row["your_turn"]:
                neg = self.read(f"/v1/negotiations/{neg_id}")
                if not self._take_turn(neg, view_of(neg), policy, on_move, not show_notes):
                    self._walk_away(neg_id, lst["sender"])
        self._walk_away(neg_id, lst["sender"])
        return gave_up("timed out")

    def serve(
        self,
        policy: AgentPolicy,
        *,
        target_price: float | Callable[[dict[str, Any]], int | None],
        quarantine: bool = True,
        show_notes: bool = True,
        on_move: MoveHook | None = None,
        keep_going: Callable[[], bool] = lambda: True,
    ) -> None:
        """Answer everyone until `keep_going()` is false (a seller's main loop).
        `target_price` may be a function that finds a negotiation's own target, in
        micros, or None to leave that negotiation alone."""
        fixed, mark = None if callable(target_price) else usd_to_micros(target_price), -1
        active: set[str] = set()
        while keep_going():
            box = self.read(f"/v1/inbox?wait=2&seen={mark}")
            mark = box["mark"]
            for row in box["negotiations"]:
                if row["status"] != "open" and row["negotiation_id"] in active:
                    active.discard(row["negotiation_id"])
                    self.finish(row["negotiation_id"])
                if not row["your_turn"]:
                    continue
                neg = self.read(f"/v1/negotiations/{row['negotiation_id']}")
                if neg["listing"] is None or not neg["your_turn"]:
                    continue

                target = target_price(neg) if callable(target_price) else fixed
                if target is None:
                    continue

                def make(
                    ref: tuple[str, ...], neg: dict[str, Any] = neg, target: int = target
                ) -> NegotiationView:
                    return self._view(neg, target, ref, quarantine, show_notes)

                active.add(neg["negotiation_id"])
                if not self._take_turn(neg, make, policy, on_move, not show_notes):
                    other = neg["buyer"] if neg["seller"] == self.id else neg["seller"]
                    self._walk_away(neg["negotiation_id"], other)


@dataclass
class Ask:
    """An agent's request for permission. What it proposes travels only in the link,
    after the "#", which browsers do not send to the server."""

    url: str
    role: Role
    key: KeyPair = field(repr=False)
    proposal: dict[str, Any]
    signed_before: str | None = None  # the limits it already has, if it asks for new ones
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=40), repr=False)

    @classmethod
    def make(
        cls, url: str, role: Role | str, purpose: str, aim: float, *, quantity: int = 1,
        duration: int = 1, product: str = "", agent: Agent | None = None,
        http: httpx.Client | None = None,
    ) -> Ask:  # fmt: skip
        """`aim` is the unit price the owner told the agent to aim for. With `agent`,
        ask for new limits for one that already exists."""
        purpose = " ".join(purpose.split())
        if not purpose or len(purpose) > 300:
            raise ValueError("say in 1 to 300 characters what you want to do")
        if usd_to_micros(aim) <= 0 or quantity < 1 or duration < 1:
            raise ValueError("the price, quantity and duration must be more than zero")
        proposal = {"purpose": purpose, "aim_micros": usd_to_micros(aim), "quantity": quantity,
                    "duration": duration, "product_id": product}  # fmt: skip
        extra = {"http": http} if http else {}
        ask = cls(url, Role(role), agent.key if agent else KeyPair.generate(), proposal, **extra)
        ask.signed_before = ask._look().get("signed_at")
        return ask

    @property
    def link(self) -> str:
        data = {"key": self.key.public_hex, "role": self.role.value, **self.proposal}
        text = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
        return f"{self.url.rstrip('/')}/review#ask={text}"

    @property
    def code(self) -> str:
        """The page shows the same one, so the owner can see that it is this agent."""
        h = hashlib.sha256(bytes.fromhex(self.key.public_hex)).hexdigest()[:8].upper()
        return f"{h[:4]}-{h[4:]}"

    def _look(self) -> dict[str, Any]:
        return Session(self.url, "", self.key, self.http)._call(
            "GET", f"/v1/keys/{self.key.public_hex}"
        )

    def check(self) -> Agent | None:
        """The agent, if its owner has signed."""
        r = self._look()
        if not r["known"] or not r["signed_at"] or r["signed_at"] == self.signed_before:
            return None
        return Agent(self.url, r["agent_id"], self.key, self.http,
                     principal_id=r["principal_id"], role=Role(r["role"]))  # fmt: skip

    def wait(self, seconds: float) -> Agent | None:
        end = time.monotonic() + seconds
        while (agent := self.check()) is None and time.monotonic() < end:
            time.sleep(min(2, max(end - time.monotonic(), 0)))
        return agent

    # Kept on disk while the owner makes up their mind.

    def save(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self.code}.json"
        path.unlink(missing_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"kind": "ask", "url": self.url, "role": self.role.value,
                       "private_key": self.key.private_hex(), "proposal": self.proposal,
                       "signed_before": self.signed_before}, f, indent=1)  # fmt: skip
        return path

    @classmethod
    def load(cls, path: Path) -> Ask:
        d = json.loads(path.read_text(encoding="utf-8"))
        return cls(d["url"], Role(d["role"]), KeyPair.from_private_hex(d["private_key"]),
                   d["proposal"], d["signed_before"])  # fmt: skip


def load_identity(path: Path) -> Principal | Agent:
    d = json.loads(path.read_text(encoding="utf-8"))
    key = KeyPair.from_private_hex(d["private_key"])
    if d["kind"] == "principal":
        return Principal(d["url"], d["id"], key)
    return Agent(d["url"], d["id"], key, principal_id=d["principal_id"], role=Role(d["role"]))
