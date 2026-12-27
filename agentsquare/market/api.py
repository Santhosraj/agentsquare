"""The HTTP face of a market. Reference: docs/PROTOCOL.md.

Three kinds of caller:
  anyone               market facts and listings
  agents, principals   signed messages in; reads signed with the same keys
  the operator         a bearer token: funds, verified stock, disputes, halt

A refusal is a normal answer (`ok: false` with reasons, HTTP 200): the exchange
understood the message and said no. Failed authentication is 401, floods are 429.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import itertools
import secrets
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

from ..exchange.engine import Deal, DealStatus, Negotiation, NegStatus, Result
from ..exchange.escrow import wallet
from ..exchange.identity import verify_signature
from ..exchange.mandate import Mandate
from ..exchange.protocol import (
    AgentRegistration,
    AgentRevocation,
    Confirmation,
    Dispute,
    Envelope,
    Ident,
    Listing,
    ListingWithdrawal,
    PrincipalRegistration,
    SignedMessage,
    canonical_json,
    usd_to_micros,
)
from ..exchange.reasons import Reason
from .backup import TABLES, BackupError, Vault
from .config import StockCfg
from .explain import WHY, checks, why
from .notes import ContactNote, Explanation, Notes, Report
from .photos import MAX_BYTES, Album, Photo
from .samples import OWNER as SAMPLE_OWNER
from .samples import Samples
from .service import MarketService
from .talk import Say, Talk
from .wanted import Answer, Board, Unwanted, Wanted

TEMPLATES = Path(__file__).parent / "templates"
STATIC = Path(__file__).parent / "static"
MAX_BODY = 64 * 1024
READ_WINDOW = timedelta(seconds=60)
COOKIE = "agentsquare_operator"
SIGNED_IN = timedelta(hours=12)
# Names that a member could use to pass for the market itself.
RESERVED = {"operator", "exchange", "market", "admin", "administrator", "support", "agentsquare",
            "moderator", "system", "samples", "sample"}  # fmt: skip
# Pages quote strangers, and a member's key is one script away from them. So only
# our own script files run, and nothing loads from anywhere else.
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; "
    "base-uri 'none'"
)
# The simulation is one self-contained file with nothing from any member in it.
SIMULATION_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; "
    "img-src data:; "
    "frame-ancestors 'none'; base-uri 'none'"
)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FundBody(_Body):
    principal_id: Ident
    amount: float = Field(gt=0, le=1_000_000_000)


class PrincipalBody(_Body):
    principal_id: Ident
    public_key: str = Field(pattern="^[0-9a-f]{64}$")


class ResolveBody(_Body):
    deal_id: Ident
    refund: bool
    why: str = Field(default="", max_length=500)


class TakeDownBody(_Body):
    listing_id: Ident
    why: str = Field(default="", max_length=500)


class BanBody(_Body):
    principal_id: Ident
    why: str = Field(default="", max_length=500)


class HaltBody(_Body):
    halted: bool
    why: str = Field(default="", max_length=500)


class RowsBody(_Body):
    rows: list[list[Any]] = Field(max_length=1000)
    first: bool


class RestoreBody(_Body):
    code: str
    entries: int = Field(ge=1)
    head: str


class Sessions:
    """Browsers signed in as the operator. In the database, so a restart signs nobody
    out, but only as fingerprints: a copy of the database is not a way in. A new
    operator token signs everybody out."""

    def __init__(self, service: MarketService, token: str) -> None:
        self.service, self.db, self.token = service, service.db, token.encode()
        with service.lock:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, until TEXT NOT NULL)"
            )

    def start(self) -> str:
        sid = secrets.token_urlsafe(32)
        with self.service.lock:
            until = (self.service.wall() + SIGNED_IN).isoformat()
            self.db.execute("INSERT INTO sessions VALUES (?,?)", (self._key(sid), until))
        return sid

    def has(self, sid: str) -> bool:
        if not sid:
            return False
        with self.service.lock:
            row = self.db.execute(
                "SELECT until FROM sessions WHERE id=?", (self._key(sid),)
            ).fetchone()
            return bool(row) and row[0] > self.service.wall().isoformat()

    def end(self, sid: str) -> None:
        with self.service.lock:
            self.db.execute("DELETE FROM sessions WHERE id=?", (self._key(sid),))

    def forget(self) -> None:
        with self.service.lock:
            now = self.service.wall().isoformat()
            self.db.execute("DELETE FROM sessions WHERE until < ?", (now,))

    def _key(self, sid: str) -> str:
        return hmac.new(self.token, sid.encode(), hashlib.sha256).hexdigest()


def read_payload(who: str, sent: str, path: str) -> bytes:
    """What a caller signs to read its own data. `path` includes the query."""
    return canonical_json({"id": who, "path": path, "time": sent})


def _result(r: Result) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": r.ok, "reasons": [x.value for x in r.reasons]}
    if r.status is not None:
        out["status"] = r.status
    if r.deal_id is not None:
        out["deal_id"] = r.deal_id
    return out


def create_market_app(service: MarketService, operator_token: str) -> FastAPI:
    if len(operator_token) < 16:
        raise ValueError("operator token must be at least 16 characters")

    notes, board, album, talk = Notes(service), Board(service), Album(service), Talk(service)
    sessions = Sessions(service, operator_token)
    samples, vault = Samples(service, notes, album, talk), Vault(service)
    samples.tend()

    def forget() -> None:
        """Delete what is past its time. Once an hour is enough."""
        for part in (notes, board, album, talk, sessions):
            part.forget()

    async def ticker() -> None:
        for n in itertools.count():
            if n % 1800 == 0:  # about once an hour
                await run_in_threadpool(forget)
            await asyncio.sleep(2)
            await run_in_threadpool(service.tick)
            await run_in_threadpool(samples.tend)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        task = asyncio.create_task(ticker())
        yield
        task.cancel()

    app = FastAPI(title="AgentSquare market", version="1", lifespan=lifespan)
    app.state.forget, app.state.tend = forget, samples.tend  # for hosts with their own timer
    ex = lambda: service.exchange  # noqa: E731  (it is replaced if the journal is replayed)

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            size = request.headers.get("content-length", "")
            if not size.isdigit():
                return JSONResponse({"detail": "content-length required"}, 411)
            big = request.url.path.startswith(("/v1/photos", "/v1/operator/restore/"))
            most = MAX_BYTES * 3 // 2 if big else MAX_BODY
            if int(size) > most:
                return JSONResponse({"detail": "body too large"}, 413)
        res = await call_next(request)
        if request.url.path not in ("/docs", "/redoc"):  # those load FastAPI's own scripts
            res.headers.setdefault("Content-Security-Policy", CSP)
        res.headers["X-Content-Type-Options"] = "nosniff"
        res.headers["Referrer-Policy"] = "same-origin"
        return res

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # ---------------------------------------------------------------- public

    @app.get("/v1/market")
    def market() -> dict[str, Any]:
        with service.lock:
            c = service.config
            assert c is not None
            return {
                "protocol": 1,
                "name": c.name,
                "description": c.description,
                "currency": c.currency,
                "currency_symbol": c.currency_symbol,
                "registration": c.registration,
                "listings": c.listings,
                "payment": c.payment,
                "rules": c.rules,
                "contact": c.contact,
                "deal": c.deal.model_dump(),
                "unit": c.unit.model_dump(),
                "limits": c.limits.model_dump(),
                "safety": c.safety.model_dump(),
                "attribute_units": c.attribute_units,
                "products": [p.model_dump() for p in c.products],
                "halted": ex().halted,
            }

    def title(lst: Listing) -> str:
        if ex().is_checked(lst):
            p = ex().inventory.products.get(lst.product_id)
            return p.name if p else lst.product_id
        return lst.description.split("\n", 1)[0][:80]

    def listing_json(lst: Listing) -> dict[str, Any]:
        card = ex().reputation.card(lst.sender)
        return {
            "listing": lst.model_dump(mode="json"),
            "available": ex().available(lst),
            # False: only the seller's word for what it is.
            "checked": ex().is_checked(lst),
            "title": title(lst),
            "photos": album.of(lst.listing_id),
            "owner": ex().registry.agents[lst.sender].principal_id,
            "sample": ex().registry.agents[lst.sender].principal_id == SAMPLE_OWNER,
            "seller_deals_settled": card.deals_settled,
            "seller_deals_reversed": card.deals_reversed,
        }

    def found(r: dict[str, Any], q: str) -> int:
        """How many of the words in `q` this listing has."""
        lst = r["listing"]
        p = ex().inventory.products.get(lst["product_id"])
        text = f"{r['title']} {lst['description']} {p.name if p else ''}".lower()
        return sum(w in text for w in set(q.lower().split()[:12]))

    @app.get("/v1/listings")
    def listings(product_id: str = "", q: str = "", max_micros: int = 0) -> list[dict[str, Any]]:
        """Cheapest first, samples last. With `q`, first those with the most of its words."""
        with service.lock:
            rows = [
                listing_json(lst)
                for lst in ex().listings.values()
                if (not product_id or lst.product_id == product_id)
                and (not max_micros or lst.ask_unit_price_micros <= max_micros)
            ]
            hits = {id(r): found(r, q) for r in rows}
        rows = [r for r in rows if r["available"] > 0 and (not q.strip() or hits[id(r)])]
        return sorted(rows, key=lambda r: (r["sample"], -hits[id(r)],
                                           r["listing"]["ask_unit_price_micros"]))  # fmt: skip

    @app.get("/v1/wanted")
    def wanted(product_id: str = "") -> list[dict[str, Any]]:
        """What buyers' agents look for, newest first."""
        return board.rows(product_id)

    @app.get("/v1/listings/{listing_id}")
    def listing(listing_id: str) -> dict[str, Any]:
        with service.lock:
            lst = ex().listings.get(listing_id)
            if lst is None:
                raise HTTPException(404, "no such listing")
            return listing_json(lst)

    # ------------------------------------------------------- signed messages

    def signed(kind: str, msg: SignedMessage) -> dict[str, Any]:
        authentic, result = service.submit(kind, msg)
        if not authentic:
            code = 429 if Reason.RATE_LIMITED in result.reasons else 401
            raise HTTPException(code, [r.value for r in result.reasons])
        return _result(result)

    @app.post("/v1/principals")
    def join(msg: PrincipalRegistration):
        assert service.config is not None
        if service.config.registration != "open":
            raise HTTPException(403, "ask the operator to add you: registration is not open")
        name = msg.sender.lower()  # "Asha" must not be able to pass for "asha"
        with service.lock:
            if name in RESERVED or name in {p.lower() for p in ex().registry.principals}:
                return _result(Result.refused(Reason.ALREADY_REGISTERED))
            return signed("join", msg)

    @app.post("/v1/agents")
    def add_agent(msg: AgentRegistration):
        return signed("add_agent", msg)

    @app.post("/v1/agents/revoke")
    def revoke_agent(msg: AgentRevocation):
        return signed("revoke_agent", msg)

    @app.post("/v1/mandates")
    def mandate(msg: Mandate):
        return signed("mandate", msg)

    @app.post("/v1/listings")
    def post_listing(msg: Listing):
        return signed("listing", msg)

    @app.post("/v1/listings/withdraw")
    def withdraw_listing(msg: ListingWithdrawal):
        said = signed("withdraw_listing", msg)
        with service.lock:
            x = ex()
            dealt = any(d.listing_id == msg.listing_id for d in x.deals.values())
            if msg.listing_id not in x.listings and not dealt:
                album.remove(listing_id=msg.listing_id)  # else both owners may still need them
        return said

    @app.post("/v1/messages")
    def message(msg: Envelope):
        out = signed("message", msg)
        samples.tend()  # a sample answers at once
        return out

    @app.post("/v1/confirmations")
    def confirm(msg: Confirmation):
        out = signed("confirm", msg)
        samples.tend()
        return out

    @app.post("/v1/disputes")
    def dispute(msg: Dispute):
        return signed("dispute", msg)

    @app.post("/v1/disputes/owner")
    def dispute_by_owner(msg: Dispute):
        return signed("dispute_by_owner", msg)

    # Outside the exchange's permanent record: see notes.py.

    def private(msg: SignedMessage, principal: bool) -> None:
        with service.lock:
            bad = notes.check(msg, principal=principal)
        if bad:
            raise HTTPException(429 if bad is Reason.RATE_LIMITED else 401, [bad.value])

    @app.post("/v1/contacts")
    def contact(msg: ContactNote):
        private(msg, True)
        return notes.contact(msg)

    @app.post("/v1/explanations")
    def explain(msg: Explanation):
        private(msg, False)
        return notes.explain(msg)

    @app.post("/v1/reports")
    def report(msg: Report):
        private(msg, False)
        return notes.report(msg)

    @app.post("/v1/talk")
    def say(msg: Say):
        private(msg, False)
        out = talk.say(msg)
        if out["ok"]:
            samples.heard(msg.negotiation_id)
        return out

    @app.post("/v1/photos")
    def add_photo(msg: Photo):
        private(msg, False)
        return album.add(msg)

    @app.get("/photos/{name}")
    def photo(name: str) -> Response:
        data = album.read(name.removesuffix(".jpg"))
        if data is None:
            raise HTTPException(404, "no such photo")
        # The name is the photo's fingerprint, so it never changes. But a photo can be
        # taken down, so nobody should keep it for long.
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=3600"})  # fmt: skip

    @app.post("/v1/wanted")
    def want(msg: Wanted):
        private(msg, False)
        return board.post(msg)

    @app.post("/v1/wanted/answer")
    def answer_wanted(msg: Answer):
        private(msg, False)
        return board.answer(msg)

    @app.post("/v1/wanted/remove")
    def unwant(msg: Unwanted):
        private(msg, False)
        if board.remove(msg.wanted_id, msg.sender):
            return _result(Result(True))
        return _result(Result.refused(Reason.NOT_A_PARTY))

    @app.get("/v1/keys/{public_key}")
    def key(public_key: str) -> dict[str, Any]:
        """Has an owner signed limits for the agent with this key? An agent that asked
        its owner for permission finds out here who it is."""
        with service.lock:
            rec = next(
                (a for a in ex().registry.agents.values() if a.public_hex == public_key), None
            )
            if rec is None or rec.agent_id in ex().revoked:
                return {"known": False}
            m = ex().mandates.get(rec.agent_id)
            live = m is not None and m.expires_at > service.wall()
            return {
                "known": True,
                "agent_id": rec.agent_id,
                "principal_id": rec.principal_id,
                "role": rec.role.value,
                "signed_at": m.sent_at.isoformat() if m and live else None,
            }

    # ---------------------------------------------------------- signed reads

    def caller(request: Request) -> tuple[str, bool]:
        """(id, is_principal). Agents and principals are separate namespaces, so
        which one is speaking is decided by whose key made the signature."""
        h = request.headers
        who, sent = h.get("x-agentsquare-id", ""), h.get("x-agentsquare-time", "")
        sig = h.get("x-agentsquare-signature", "")
        path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        try:
            at = datetime.fromisoformat(sent)
            fresh = abs(service.wall() - at) <= READ_WINDOW
        except (ValueError, TypeError):
            fresh = False
        if not fresh:
            raise HTTPException(401, ["stale_timestamp"])
        reg, payload = ex().registry, read_payload(who, sent, path)
        agent, principal = reg.agents.get(who), reg.principals.get(who)
        if agent and verify_signature(agent.public_hex, payload, sig):
            if who in ex().revoked:
                raise HTTPException(401, [Reason.AGENT_REVOKED.value])
            return who, False
        if principal and verify_signature(principal.public_hex, payload, sig):
            return who, True
        raise HTTPException(401, [Reason.BAD_SIGNATURE.value])

    def side(who: str, principal: bool, agent_id: str) -> bool:
        return (ex().registry.agents[agent_id].principal_id if principal else agent_id) == who

    def neg_json(neg: Negotiation, me: str) -> dict[str, Any]:
        return {
            "negotiation_id": neg.negotiation_id,
            "listing_id": neg.listing_id,
            "buyer": neg.buyer,
            "seller": neg.seller,
            "status": neg.status.value,
            "close_reason": neg.close_reason,
            "deal_id": neg.deal_id,
            "messages": len(neg.history),
            "talk": talk.heard_by(me, neg.negotiation_id),
            "your_turn": neg.status is NegStatus.OPEN
            and neg.standing is not None
            and neg.standing[0] != me,
        }

    @app.get("/v1/inbox")
    async def inbox(
        who: tuple[str, bool] = Depends(caller), wait: float = 0, seen: int = -1
    ) -> dict[str, Any]:
        """The agent's negotiations. With `wait`, holds the answer (up to 25 s) until
        something in them changed since the `mark` passed as `seen`."""
        me, is_principal = who
        if is_principal:
            raise HTTPException(403, "agents only")

        def snapshot() -> dict[str, Any]:
            with service.lock:
                mine = [n for n in ex().negotiations.values() if me in (n.buyer, n.seller)]
                # Every accepted message and every ending moves this number.
                mark = sum(len(n.history) + (n.status is not NegStatus.OPEN) for n in mine)
                rows = [neg_json(n, me) for n in mine[-200:]]
                return {"mark": mark + sum(r["talk"] for r in rows), "negotiations": rows}

        end = asyncio.get_running_loop().time() + min(max(wait, 0), 25)
        while True:
            now = (service.version, talk.said)
            snap = await run_in_threadpool(snapshot)
            if snap["mark"] != seen:
                return snap
            # Looking costs a query for each negotiation, so look only after news.
            while now == (service.version, talk.said):
                if asyncio.get_running_loop().time() >= end:
                    return snap
                await asyncio.sleep(0.25)

    def owner(who: tuple[str, bool] = Depends(caller)) -> str:
        if not who[1]:
            raise HTTPException(403, "owners only")
        return who[0]

    @app.get("/v1/negotiations")
    def negotiations(me: str = Depends(owner)) -> list[dict[str, Any]]:
        """Every negotiation of an owner's agents, newest first."""
        with service.lock:
            out = []
            for n in ex().negotiations.values():
                mine = [a for a in (n.buyer, n.seller) if side(me, True, a)]
                if mine:
                    row = neg_json(n, mine[0])
                    lst = ex().listings.get(n.listing_id)
                    last = n.standing[1] if n.standing else None
                    out.append(row | {
                        "my_agent": mine[0],
                        "title": title(lst) if lst else "",
                        "last_at": (n.last_at or n.opened_at).isoformat(),
                        "last_price_micros": last.unit_price_micros if last else None,
                    })  # fmt: skip
            return sorted(out, key=lambda r: r["last_at"], reverse=True)[:100]

    @app.get("/v1/negotiations/{negotiation_id}")
    def negotiation(negotiation_id: str, who: tuple[str, bool] = Depends(caller)) -> dict[str, Any]:
        me, is_principal = who
        with service.lock:
            neg = ex().negotiations.get(negotiation_id)
            if neg is None or not (
                side(me, is_principal, neg.buyer) or side(me, is_principal, neg.seller)
            ):
                raise HTTPException(404, "no such negotiation")
            out = neg_json(neg, me)
            out["history"] = [m.model_dump(mode="json") for m in neg.history]
            out["said"] = talk.of(negotiation_id)
            lst = ex().listings.get(neg.listing_id)
            out["listing"] = lst.model_dump(mode="json") if lst else None
            return out

    def deal_json(d: Deal, *, buyer_side: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "deal_id": d.deal_id,
            "negotiation_id": d.negotiation_id,
            "listing_id": d.listing_id,
            "buyer": d.buyer,
            "seller": d.seller,
            "terms": d.terms.model_dump(),
            "total_micros": d.terms.total_micros,
            "status": d.status.value,
            "created_at": d.created_at.isoformat(),
            "settle_at": d.settle_at.isoformat() if d.settle_at else None,
            "paid_outside": d.paid_outside,
        }
        asks, mine = (d.escalations, "buyer") if buyer_side else (d.seller_asks, "seller")
        if d.status is DealStatus.PENDING_CONFIRMATION:
            out["waits_for"] = sorted(d.waits_for)
        out["waits_for_you"] = "waits_for" in out and mine in d.waits_for
        # Why an owner is asked is that side's business: it says something about
        # their limits.
        if buyer_side or asks:
            out["needs"] = [r.value for r in asks]
        if buyer_side:
            out["reference_price_micros"] = ex().band.reference.get(d.terms.product_id)
        return out

    @app.get("/v1/deals")
    def deals(who: tuple[str, bool] = Depends(caller)) -> list[dict[str, Any]]:
        me, is_principal = who
        with service.lock:
            out = []
            for d in ex().deals.values():
                buying = side(me, is_principal, d.buyer)
                if buying or side(me, is_principal, d.seller):
                    row = deal_json(d, buyer_side=buying)
                    lst = ex().listings.get(d.listing_id)
                    row["title"] = title(lst) if lst else d.terms.product_id
                    row["photos"] = album.of(d.listing_id)
                    if is_principal:  # an agent has no use for a phone number
                        them = d.seller_principal if buying else d.buyer_principal
                        given, said = notes.of(d.deal_id, "contact"), notes.of(d.deal_id, "why")
                        row |= {"my_contact": given.get(me), "their_contact": given.get(them),
                                "agent_says": said.get(d.buyer if buying else d.seller),
                                "buying": buying, "with": them}  # fmt: skip
                    out.append(row)
            return out

    @app.get("/v1/me")
    def me(who: tuple[str, bool] = Depends(caller)) -> dict[str, Any]:
        name, is_principal = who
        with service.lock:
            x = ex()
            if not is_principal:
                # An agent is not told its own limits: what it does not know, it
                # cannot leak or be talked out of.
                rec = x.registry.agents[name]
                has = name in x.mandates and x.mandates[name].expires_at > service.wall()
                return {"agent_id": name, "principal_id": rec.principal_id,
                        "role": rec.role.value, "has_mandate": has}  # fmt: skip
            agents = []
            for a in x.registry.agents.values():
                if a.principal_id != name:
                    continue
                m = x.mandates.get(a.agent_id)
                agents.append(
                    {
                        "agent_id": a.agent_id,
                        "role": a.role.value,
                        "revoked": a.agent_id in x.revoked,
                        "mandate": m.model_dump(mode="json", exclude={"signature", "nonce"})
                        if m
                        else None,
                        "committed_micros": x.committed.get(m.mandate_id, 0) if m else 0,
                    }
                )
            return {
                "principal_id": name,
                "balance_micros": x.ledger.balance(wallet(name)),
                "agents": agents,
            }

    # -------------------------------------------------------------- operator

    def is_token(value: str) -> bool:
        return hmac.compare_digest(value.encode(), operator_token.encode())

    def operator(request: Request) -> None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not is_token(token):
            raise HTTPException(401, "operator token required")

    op = [Depends(operator)]

    @app.post("/v1/operator/principals", dependencies=op)
    def add_principal(b: PrincipalBody):
        return _result(service.run("add_principal", b.model_dump()))

    @app.post("/v1/operator/fund", dependencies=op)
    def fund(b: FundBody):
        body = {"principal_id": b.principal_id, "amount_micros": usd_to_micros(b.amount)}
        return _result(service.run("fund", body))

    @app.post("/v1/operator/stock", dependencies=op)
    def stock(b: StockCfg):
        assert service.config is not None
        if b.product not in {p.id for p in service.config.products}:
            raise HTTPException(422, f"unknown product {b.product!r}")
        return _result(service.run("stock", b.model_dump()))

    @app.post("/v1/operator/resolve", dependencies=op)
    def resolve(b: ResolveBody):
        return _result(service.run("resolve", b.model_dump()))

    def removal(what: str, reason: str) -> dict[str, Any]:
        """A listing or a wanted ad."""
        if what.startswith("want-"):
            gone = board.remove(what)
            return _result(Result(True) if gone else Result.refused(Reason.UNKNOWN_LISTING))
        album.remove(listing_id=what)
        return _result(service.run("take_down", {"listing_id": what, "why": reason}))

    def banishment(who: str, reason: str) -> dict[str, Any]:
        album.remove(owner=who)
        return _result(service.run("ban", {"principal_id": who, "why": reason}))

    @app.post("/v1/operator/take-down", dependencies=op)
    def take_down(b: TakeDownBody):
        return removal(b.listing_id, b.why)

    @app.post("/v1/operator/ban", dependencies=op)
    def ban(b: BanBody):
        return banishment(b.principal_id, b.why)

    @app.post("/v1/operator/halt", dependencies=op)
    def halt(b: HaltBody):
        return _result(service.run("halt", b.model_dump()))

    @app.get("/v1/operator/audit", dependencies=op)
    def audit(after: int = 0, limit: int = 500) -> dict[str, Any]:
        with service.lock:
            log = ex().audit
            rows = log.part(max(after, 0), min(max(limit, 1), 5000))
            return {"head": log.head, "total": len(log),
                    "entries": [e.__dict__ for e in rows]}  # fmt: skip

    @app.get("/v1/operator/backup", dependencies=op)
    def backup() -> dict[str, Any]:
        return vault.about()

    def known(table: str) -> str:
        if table not in TABLES:
            raise HTTPException(404, "no such table")
        return table

    @app.get("/v1/operator/backup/{table}", dependencies=op)
    def backup_rows(table: str, after: int = 0) -> list[list[Any]]:
        return vault.rows(known(table), after)

    @app.post("/v1/operator/restore/{table}", dependencies=op)
    def restore_rows(table: str, b: RowsBody) -> dict[str, Any]:
        try:
            vault.put(known(table), b.rows, first=b.first)
        except (BackupError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None
        return {"ok": True}

    @app.post("/v1/operator/restore", dependencies=op)
    def restore(b: RestoreBody) -> dict[str, Any]:
        try:
            vault.finish(b.code, b.entries, b.head)
        except BackupError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"ok": True}

    # ----------------------------------------------------------------- pages

    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    env.globals.update(checks=checks, why=why)
    plain = Environment(loader=FileSystemLoader(TEMPLATES), trim_blocks=True, lstrip_blocks=True)

    def page(name: str, **ctx: Any) -> str:
        spec = ex().inventory.spec
        return env.get_template(name).render(
            market=service.config, spec=spec, money=spec.money, halted=ex().halted, **ctx
        )

    def on_sale() -> list[tuple[Listing, dict[str, Any]]]:
        """Newest first."""
        rows = [(lst, listing_json(lst)) for lst in reversed(ex().listings.values())]
        rows.sort(key=lambda r: r[1]["sample"])  # after what people really sell
        return [r for r in rows if r[1]["available"] > 0]

    def site(request: Request) -> str:
        return str(request.base_url).rstrip("/")

    @app.get("/", response_class=HTMLResponse)
    def home(
        request: Request, q: str = "", in_: str = Query("", alias="in"),
        most: str = Query("", alias="max"), sort: str = "new",
    ) -> str:  # fmt: skip
        """The shop window. People look around here; agents use /v1/listings."""
        q = " ".join(q.split())[:100]
        try:
            limit = max(usd_to_micros(most or 0), 0)
        except (ArithmeticError, ValueError):
            limit = 0
        with service.lock:
            products, everything = ex().inventory.products, on_sale()
            category = in_ if in_ in products else ""
            counts = Counter(lst.product_id for lst, _ in everything)
            rows = [r for r in everything if not category or r[0].product_id == category]
            rows = [r for r in rows if not limit or r[0].ask_unit_price_micros <= limit]
            if q:
                hits = {id(r): found(r[1], q) for r in rows}
                rows = sorted((r for r in rows if hits[id(r)]), key=lambda r: -hits[id(r)])
            if sort in ("low", "high"):
                rows.sort(key=lambda r: r[0].ask_unit_price_micros, reverse=sort == "high")
                rows.sort(key=lambda r: r[1]["sample"])
            ads = board.rows(category) if not q else []

            def here(**new: str) -> str:
                now = {"q": q, "in": category, "max": most if limit else "", "sort": sort}
                now |= {k.rstrip("_"): v for k, v in new.items()}
                kept = {k: v for k, v in now.items() if v and (k, v) != ("sort", "new")}
                return "/?" + urlencode(kept) if kept else "/"

            return page(
                "home.html", products=products, rows=rows[:300], total=len(everything), q=q,
                category=category, counts=counts, most=limit / 1e6, sort=sort, here=here,
                wanted=ads[:12], url=site(request),
            )  # fmt: skip

    @app.get("/item/{listing_id}", response_class=HTMLResponse)
    def item(listing_id: str, request: Request) -> Any:
        with service.lock:
            lst = ex().listings.get(listing_id)
            if lst is None:
                return HTMLResponse(page("gone.html", what="This is no longer on sale"), 404)
            product = ex().inventory.products[lst.product_id]
            more = [r for r in on_sale() if r[0].product_id == product.id and r[0] is not lst]
            return page("item.html", lst=lst, r=listing_json(lst), product=product,
                        more=more[:5], url=site(request))  # fmt: skip

    @app.get("/seller/{name}", response_class=HTMLResponse)
    def seller(name: str) -> Any:
        with service.lock:
            if name not in ex().registry.principals:
                return HTMLResponse(page("gone.html", what="Nobody here has that name"), 404)
            cards = [ex().reputation.card(a.agent_id) for a in ex().registry.agents.values()
                     if a.principal_id == name]  # fmt: skip
            return page("seller.html", who=name, rows=[r for r in on_sale() if r[1]["owner"] == name],
                        settled=sum(c.deals_settled for c in cards),
                        reversed=sum(c.deals_reversed for c in cards))  # fmt: skip

    @app.get("/review", response_class=HTMLResponse)
    def review() -> str:
        with service.lock:
            return page("review.html", reasons=WHY)

    @app.get("/llms.txt", response_class=PlainTextResponse)
    def for_agents(request: Request) -> str:
        """How an agent takes part, for an agent that was sent here by its owner."""
        with service.lock:
            return plain.get_template("llms.txt").render(
                market=service.config, spec=ex().inventory.spec, halted=ex().halted,
                url=str(request.base_url).rstrip("/"),
            )  # fmt: skip

    simulation: list[str] = []  # made once, when somebody first asks

    @app.get("/how", response_class=HTMLResponse)
    def how() -> HTMLResponse:
        from .simulation import page as simulation_page
        from .simulation import run_day

        if not simulation:
            simulation.append(simulation_page(run_day()))
        return HTMLResponse(simulation[0], headers={"Content-Security-Policy": SIMULATION_CSP})

    def signed_in(request: Request) -> bool:
        return sessions.has(request.cookies.get(COOKIE, ""))

    @app.get("/operator", response_class=HTMLResponse)
    def operator_page(request: Request, bad: int = 0) -> str:
        if not signed_in(request):
            return page("login.html", bad=bool(bad))
        with service.lock:
            x = ex()
            rank = {DealStatus.DISPUTED: 0, DealStatus.PENDING_CONFIRMATION: 1, DealStatus.HELD: 2}
            deals = sorted(x.deals.values(), key=lambda d: d.created_at, reverse=True)
            return page(
                "operator.html",
                deals=sorted(deals, key=lambda d: rank.get(d.status, 3))[:200],
                negotiations=sorted(
                    x.negotiations.values(), key=lambda n: n.last_at or n.opened_at, reverse=True
                )[:100],
                refusals=x.audit.refusals(30),
                chain_ok=x.audit.verify()[0],
                entries=len(x.audit),
                held=sum(v for k, v in x.ledger.balances.items() if k.startswith("escrow:")),
                principals=[
                    (p, x.ledger.balance(wallet(p)), [a for a in x.registry.agents.values()
                                                      if a.principal_id == p])
                    for p in x.registry.principals
                ],
                revoked=x.revoked,
                banned=x.banned,
                listings=[(lst, listing_json(lst)) for lst in x.listings.values()][-200:][::-1],
                wanted=board.rows()[:100],
                reports=notes.reports()[:100],
            )  # fmt: skip

    @app.get("/operator/n/{negotiation_id}", response_class=HTMLResponse)
    def operator_negotiation(negotiation_id: str, request: Request):
        if not signed_in(request):
            return RedirectResponse("/operator", 303)
        with service.lock:
            neg = ex().negotiations.get(negotiation_id)
            if neg is None:
                raise HTTPException(404, "no such negotiation")
            entries = ex().audit.by_negotiation(negotiation_id)
            return page("negotiation.html", said=talk.of(negotiation_id), neg=neg, entries=entries)

    @app.post("/operator/login")
    def login(request: Request, token: Annotated[str, Form()]):
        if not is_token(token.strip()):
            return RedirectResponse("/operator?bad=1", 303)
        sid = sessions.start()
        res = RedirectResponse("/operator", 303)
        # Strict: another site cannot make the operator's browser press these buttons.
        res.set_cookie(
            COOKIE,
            sid,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            max_age=SIGNED_IN.seconds,
        )
        return res

    @app.post("/operator/act")
    def act(
        request: Request,
        what: Annotated[str, Form()],
        deal_id: Annotated[str, Form()] = "",
        listing_id: Annotated[str, Form()] = "",
        principal_id: Annotated[str, Form()] = "",
        why: Annotated[str, Form()] = "",
    ):
        if not signed_in(request):
            raise HTTPException(401, "sign in first")
        if what in ("refund", "release"):
            body = {"deal_id": deal_id, "refund": what == "refund", "why": why[:500]}
            service.run("resolve", body)
        elif what == "take_down":
            removal(listing_id, why[:500])
        elif what == "ban":
            banishment(principal_id, why[:500])
        elif what in ("halt", "resume"):
            service.run("halt", {"halted": what == "halt", "why": why[:500]})
        elif what == "logout":
            sessions.end(request.cookies.get(COOKIE, ""))
        else:
            raise HTTPException(422, "unknown action")
        return RedirectResponse("/operator", 303)

    return app


def now_iso() -> str:
    return datetime.now(UTC).isoformat()
