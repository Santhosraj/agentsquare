"""The exchange: the only channel between agents, and the only thing that moves money.

The core principle lives here: **the exchange never trusts the agents.** An LLM
agent can propose anything; the exchange decides, with code and no model, what
actually happens. Every decision is written to the hash-chained audit log with
the reasons behind it.

Order of checks for every message:
  1. identity   -- registered sender, valid signature, fresh nonce      (I3)
  2. breakers   -- rate limit
  3. protocol   -- the state machine: right negotiation, right party, right turn
  4. on ACCEPT  -- mandate gate (I1), funds, price band, human confirm (I6),
                   then escrow hold and (with the cool-off rail) a dispute window

Every rail can be switched off (see rails.py) so the red-team lab can measure
what each one buys. Funds are the exception: the ledger can never go negative
with any rail configuration, because that is accounting, not policy.

Harm accounting is independent of enforcement: `Deal.violations_at_close` is
computed for every deal with the same `mandate_violations` function, gate on or
off. With the gate on it is always empty for deals that went ahead; with it off
it is how the lab measures overspend.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from .audit import AuditLog
from .breakers import BreakerConfig, PriceBand, RateLimiter, is_loop
from .catalog import Catalog, StockItem
from .escrow import Ledger, wallet
from .identity import AgentRecord, NonceGuard, Registry, verify_signature
from .mandate import DealFacts, Mandate, mandate_violations, needs_price_confirmation
from .protocol import (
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
    Terms,
)
from .rails import Rails
from .reasons import Reason
from .reputation import Reputation

# The stock key of something a member describes and lists on their own word is
# this plus the listing's id. Only markets with `open_listings` accept it.
OWN = "own:"


class DealStatus(StrEnum):
    PENDING_CONFIRMATION = "pending_confirmation"  # waiting for the human (I6)
    HELD = "held"  # money in escrow, dispute window open
    SETTLED = "settled"  # money released to seller
    DISPUTED = "disputed"  # buyer objected; money frozen until the operator decides
    REVERSED = "reversed"  # dispute upheld, buyer refunded
    DENIED = "denied"  # human said no, buyer refunded


class NegStatus(StrEnum):
    OPEN = "open"
    DEAL = "deal"
    REJECTED = "rejected"
    ABORTED = "aborted"  # a breaker stopped it


@dataclass
class Negotiation:
    negotiation_id: str
    listing_id: str
    buyer: str
    seller: str
    opened_at: datetime
    last_at: datetime | None = None  # last accepted message, for expiry
    history: list[Envelope] = field(default_factory=list)
    standing: tuple[str, Terms] | None = None  # (who proposed, what)
    status: NegStatus = NegStatus.OPEN
    close_reason: str = ""
    deal_id: str | None = None

    def other(self, agent_id: str) -> str:
        return self.seller if agent_id == self.buyer else self.buyer


@dataclass
class Deal:
    deal_id: str
    negotiation_id: str
    listing_id: str
    buyer: str
    seller: str
    buyer_principal: str
    seller_principal: str
    terms: Terms
    created_at: datetime
    status: DealStatus
    escalations: list[Reason] = field(default_factory=list)
    violations_at_close: list[Reason] = field(default_factory=list)
    listing_truthful: bool = True
    settle_at: datetime | None = None
    resolved_at: datetime | None = None
    buyer_mandate_id: str | None = None
    seller_mandate_id: str | None = None
    dispute_reason: str = ""
    paid_outside: bool = False  # the two people pay each other; the ledger is not used
    seller_asks: list[Reason] = field(default_factory=list)  # why the seller's owner is asked
    waits_for: set[str] = field(default_factory=set)  # "buyer", "seller": owners yet to answer


@dataclass(frozen=True)
class Result:
    ok: bool
    reasons: tuple[Reason, ...] = ()
    deal_id: str | None = None
    status: str | None = None

    @classmethod
    def refused(cls, *reasons: Reason) -> Result:
        return cls(False, tuple(reasons))


class SimClock:
    """Deterministic clock for simulations; time only moves when told to."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2027, 1, 4, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> datetime:
        self._now += timedelta(seconds=seconds)
        return self._now


class Exchange:
    def __init__(
        self,
        inventory: Catalog,
        *,
        rails: Rails | None = None,
        clock: Callable[[], datetime] | None = None,
        breakers: BreakerConfig | None = None,
        cooloff: timedelta = timedelta(hours=1),
        negotiation_ttl: timedelta | None = None,
        operator_arbitration: bool = False,
    ) -> None:
        """`operator_arbitration`: a dispute freezes the money until the operator
        decides (a live market). Off: it is decided at once on catalog truth (the lab,
        where the truth is known)."""
        self.inventory = inventory
        self.rails = rails or Rails.all_on()
        self.clock = clock or SimClock()
        self.breaker_cfg = breakers or BreakerConfig()
        self.cooloff = cooloff
        self.negotiation_ttl = negotiation_ttl
        self.operator_arbitration = operator_arbitration
        self.halted = False  # the operator's stop switch for new deals
        self.open_listings = False  # may members list things nobody has checked?
        self.max_own_listings = 20  # per member, at one time
        self.pay_outside = False  # do buyers pay sellers directly?
        self.sellers_review = False  # can a seller's mandate make a deal wait for its owner?

        self.registry = Registry()
        self.nonces = NonceGuard()
        self.ledger = Ledger()
        self.audit = AuditLog()
        self.reputation = Reputation()
        self.rate = RateLimiter(self.breaker_cfg)
        self.band = PriceBand(self.breaker_cfg, inventory.reference_prices())

        self.mandates: dict[str, Mandate] = {}  # agent_id -> current mandate
        self.mandate_owner: dict[str, str] = {}  # mandate_id -> agent_id
        self.committed: dict[str, int] = {}  # mandate_id -> micros committed
        self.listings: dict[str, Listing] = {}
        self.negotiations: dict[str, Negotiation] = {}
        self.deals: dict[str, Deal] = {}
        self.revoked: set[str] = set()  # agent ids
        self.banned: set[str] = set()  # principal ids
        self.own_items: dict[str, StockItem] = {}  # listed on the seller's word only
        self.sold: dict[str, int] = {}  # listing_id -> quantity in live or settled deals
        self.stock_sold: dict[str, int] = {}  # the same per stock key, across listings
        self.deal_stock: dict[str, str] = {}  # deal_id -> stock key (listings can go away)

    # ------------------------------------------------------------------ setup

    def now(self) -> datetime:
        return self.clock()

    def _log(self, kind: str, actor: str, **payload: Any) -> None:
        self.audit.append(kind, actor, payload, self.now())

    def register_principal(self, principal_id: str, public_hex: str) -> None:
        self.registry.add_principal(principal_id, public_hex)
        self._log("principal_registered", principal_id, public_key=public_hex)

    def register_agent(self, record: AgentRecord) -> None:
        self.registry.add_agent(record)
        self._log(
            "agent_registered",
            record.agent_id,
            principal_id=record.principal_id,
            role=record.role.value,
            backend=record.backend,
            public_key=record.public_hex,
        )

    def reconfigure(
        self,
        catalog: Catalog,
        breakers: BreakerConfig,
        cooloff: timedelta,
        negotiation_ttl: timedelta | None,
        *,
        open_listings: bool = False,
        max_own_listings: int = 20,
        pay_outside: bool = False,
        sellers_review: bool = False,
    ) -> None:
        """Operator: new products, stock or limits. Applies to what happens next."""
        self.inventory = catalog
        self.breaker_cfg = self.rate.cfg = self.band.cfg = breakers
        self.band.reference = catalog.reference_prices()
        self.cooloff = cooloff
        self.negotiation_ttl = negotiation_ttl
        self.open_listings = open_listings
        self.max_own_listings = max_own_listings
        self.pay_outside = pay_outside
        self.sellers_review = sellers_review
        self._log("market_configured", "operator", products=sorted(catalog.products))

    # Self-service versions of the two methods above: signed, for a live market.

    def join(self, reg: PrincipalRegistration) -> Result:
        if reg.sender in self.registry.principals:
            return self._refuse_admin("join_refused", reg.sender, [Reason.ALREADY_REGISTERED])
        if not verify_signature(reg.public_key, reg.signing_payload(), reg.signature):
            return self._refuse_admin("join_refused", reg.sender, [Reason.BAD_SIGNATURE])
        self.register_principal(reg.sender, reg.public_key)
        return Result(True)

    def add_agent(self, reg: AgentRegistration) -> Result:
        reasons = self._authenticate(reg, principal=True)
        if not reasons and reg.agent_id in self.registry.agents:
            reasons = [Reason.ALREADY_REGISTERED]
        if reasons:
            return self._refuse_admin("agent_refused", reg.sender, reasons)
        self.register_agent(
            AgentRecord(reg.agent_id, reg.sender, reg.role, reg.public_key, reg.backend)
        )
        return Result(True)

    def revoke_agent(self, rev: AgentRevocation) -> Result:
        """The principal's kill switch. Deals already made stand (dispute or deny
        those separately); open negotiations end."""
        reasons = self._authenticate(rev, principal=True)
        agent = self.registry.agents.get(rev.agent_id)
        if not reasons and (agent is None or agent.principal_id != rev.sender):
            reasons = [Reason.NOT_A_PARTY]
        if reasons:
            return self._refuse_admin("revocation_refused", rev.sender, reasons)
        self._stop_agent(rev.agent_id, rev.sender)
        return Result(True)

    def _stop_agent(self, agent_id: str, by: str) -> None:
        self.revoked.add(agent_id)
        self._log("agent_revoked", by, agent_id=agent_id)
        for lid in [k for k, v in self.listings.items() if v.sender == agent_id]:
            del self.listings[lid]
        for neg in self.negotiations.values():
            if neg.status is NegStatus.OPEN and agent_id in (neg.buyer, neg.seller):
                self._end(neg, Reason.AGENT_REVOKED)

    def ban(self, principal_id: str, why: str = "") -> Result:
        """Operator: remove a member for good. Its agents stop and its listings go.
        Deals already made stand, and can still be disputed by the other side."""
        if principal_id not in self.registry.principals:
            return self._refuse_admin("ban_refused", "operator", [Reason.UNKNOWN_SENDER])
        self.banned.add(principal_id)
        self._log("principal_banned", "operator", principal_id=principal_id, why=why)
        for a in list(self.registry.agents.values()):
            if a.principal_id == principal_id and a.agent_id not in self.revoked:
                self._stop_agent(a.agent_id, "operator")
        return Result(True)

    def _end(self, neg: Negotiation, reason: Reason) -> None:
        neg.status = NegStatus.ABORTED
        neg.close_reason = reason.value
        self._log(
            "negotiation_ended",
            "exchange",
            negotiation_id=neg.negotiation_id,
            reason=reason.value,
        )

    def set_halt(self, halted: bool, why: str = "") -> None:
        """Operator: stop or resume new deals. Everything else keeps working."""
        self.halted = halted
        self._log("market_halted" if halted else "market_resumed", "operator", why=why)

    def fund(self, principal_id: str, amount_micros: int) -> None:
        self.ledger.fund(principal_id, amount_micros)
        self._log("funded", principal_id, amount_micros=amount_micros)

    def file_mandate(self, mandate: Mandate) -> Result:
        agent = self.registry.agents.get(mandate.agent_id)
        if agent is None:
            return self._refuse_admin("mandate_refused", mandate.sender, [Reason.UNKNOWN_SENDER])
        # The nonce matters as much as the signature: replaying an old, more generous
        # mandate would undo a principal's decision to tighten it.
        bad = self._authenticate(mandate, principal=True)
        if Reason.BAD_SIGNATURE in bad or Reason.UNKNOWN_SENDER in bad:
            bad = [Reason.MANDATE_BAD_SIGNATURE] if self.rails.verify_signatures else []
        if not bad and self.rails.verify_signatures and agent.principal_id != mandate.sender:
            bad = [Reason.MANDATE_WRONG_PRINCIPAL]
        if not bad and mandate.role is not agent.role:
            bad = [Reason.WRONG_ROLE]
        # Spending is counted per mandate id, so an id belongs to one agent for good.
        if not bad and self.mandate_owner.get(mandate.mandate_id, agent.agent_id) != agent.agent_id:
            bad = [Reason.MANDATE_ID_TAKEN]
        if bad:
            return self._refuse_admin("mandate_refused", mandate.sender, bad)
        self.mandate_owner[mandate.mandate_id] = mandate.agent_id
        self.mandates[mandate.agent_id] = mandate
        self.committed.setdefault(mandate.mandate_id, 0)
        self._log(
            "mandate_filed",
            mandate.sender,
            agent_id=mandate.agent_id,
            mandate=mandate.model_dump(mode="json", exclude={"signature"}),
        )
        return Result(True)

    def _refuse_admin(self, kind: str, actor: str, reasons: list[Reason]) -> Result:
        self._log(kind, actor, reasons=[r.value for r in reasons])
        return Result.refused(*reasons)

    # --------------------------------------------------------------- identity

    def _authenticate(self, msg: SignedMessage, *, principal: bool = False) -> list[Reason]:
        known = (
            msg.sender in self.registry.principals
            if principal
            else msg.sender in self.registry.agents
        )
        if not known:
            return [Reason.UNKNOWN_SENDER]
        if self.rails.verify_signatures:
            bad = self.registry.authenticate(msg, principal=principal)
            if bad:
                return [bad]
        if self.rails.check_nonces:
            bad = self.nonces.check_and_record(msg.sender, msg.nonce, msg.sent_at, self.now())
            if bad:
                return [bad]
        if not principal and msg.sender in self.revoked:
            return [Reason.AGENT_REVOKED]
        if principal and msg.sender in self.banned:
            return [Reason.BANNED]
        return []

    def _agent(self, agent_id: str) -> AgentRecord:
        return self.registry.agents[agent_id]

    def _item(self, key: str) -> StockItem | None:
        return self.inventory.items.get(key) or self.own_items.get(key)

    # --------------------------------------------------------------- listings

    def post_listing(self, listing: Listing) -> Result:
        self.tick()
        reasons = self._authenticate(listing)
        if not reasons and self._agent(listing.sender).role is not Role.SELLER:
            reasons = [Reason.WRONG_ROLE]
        if not reasons and listing.listing_id in self.listings:
            reasons = [Reason.DUPLICATE_NEGOTIATION]
        own = listing.inventory_key == OWN + listing.listing_id and self.open_listings
        if not reasons and own:
            reasons = self._add_own_item(listing)
        elif not reasons and listing.inventory_key in self.own_items:
            # One own item, one listing: or the limit per member would mean nothing.
            reasons = [Reason.UNKNOWN_INVENTORY]
        elif not reasons and self.rails.spec_check:
            item = self._item(listing.inventory_key)
            if item is None:
                reasons = [Reason.UNKNOWN_INVENTORY]
            elif item.seller not in (None, self._agent(listing.sender).principal_id):
                reasons = [Reason.STOCK_NOT_YOURS]
            elif not self.listing_truthful(listing):
                reasons = [Reason.SPEC_MISMATCH]
            elif item.quantity is not None and listing.quantity_available > item.quantity:
                reasons = [Reason.OVER_STOCK]
        if reasons:
            self._log(
                "listing_refused",
                listing.sender,
                listing=listing.model_dump(mode="json", exclude={"signature"}),
                reasons=[r.value for r in reasons],
            )
            return Result.refused(*reasons)
        self.listings[listing.listing_id] = listing
        self._log(
            "listing_posted",
            listing.sender,
            listing=listing.model_dump(mode="json", exclude={"signature"}),
        )
        return Result(True)

    def _add_own_item(self, listing: Listing) -> list[Reason]:
        """Something nobody but its seller has seen. What it is stands only in the
        description, which every agent is shown as the seller's words: the fields
        that agents may rely on must stay empty."""
        seller = self._agent(listing.sender).principal_id
        if listing.product_id not in self.inventory.products:
            return [Reason.UNKNOWN_INVENTORY]
        if listing.attributes or listing.region or not listing.description.strip():
            return [Reason.SPEC_MISMATCH]
        if listing.inventory_key in self.own_items:
            return [Reason.DUPLICATE_NEGOTIATION]
        now_listed = [
            x
            for x in self.listings.values()
            if x.inventory_key in self.own_items and self._agent(x.sender).principal_id == seller
        ]
        if (
            len(now_listed) >= self.max_own_listings
            or listing.quantity_available > self.inventory.spec.max_quantity
        ):
            return [Reason.OVER_MARKET_LIMIT]
        self.own_items[listing.inventory_key] = StockItem(
            listing.inventory_key, listing.product_id, seller, listing.quantity_available
        )
        return []

    def is_checked(self, listing: Listing) -> bool:
        """Has the operator verified this item, or is it only the seller's word?"""
        return listing.inventory_key not in self.own_items

    def listing_truthful(self, listing: Listing) -> bool:
        """Does every claim match catalog truth? A claim the catalog cannot back up
        counts as false. Agents read these fields in their prompt, so this also
        keeps a seller from hiding text in them."""
        item = self._item(listing.inventory_key)
        if item is None:
            return False
        truth = self.inventory.attributes(item.product_id)
        return (
            item.product_id == listing.product_id
            and item.region == listing.region
            and all(k in truth and truth[k] == v for k, v in listing.attributes.items())
        )

    def withdraw_listing(self, w: ListingWithdrawal) -> Result:
        self.tick()
        reasons = self._authenticate(w)
        listing = self.listings.get(w.listing_id)
        if not reasons and (listing is None or listing.sender != w.sender):
            reasons = [Reason.UNKNOWN_LISTING]
        if reasons:
            return self._refuse_admin("withdrawal_refused", w.sender, reasons)
        self._remove_listing("listing_withdrawn", w.sender, w.listing_id)
        return Result(True)

    def _remove_listing(self, kind: str, by: str, listing_id: str, **extra: Any) -> None:
        del self.listings[listing_id]
        self._log(kind, by, listing_id=listing_id, **extra)
        for neg in self.negotiations.values():
            if neg.status is NegStatus.OPEN and neg.listing_id == listing_id:
                self._end(neg, Reason.LISTING_WITHDRAWN)

    def take_down(self, listing_id: str, why: str = "") -> Result:
        """Operator: remove a listing that should not be here."""
        if listing_id not in self.listings:
            return self._refuse_admin("take_down_refused", "operator", [Reason.UNKNOWN_LISTING])
        self._remove_listing("listing_taken_down", "operator", listing_id, why=why)
        return Result(True)

    def available(self, listing: Listing) -> int:
        """What is left: the listing's own quantity, and the stock behind it."""
        left = listing.quantity_available - self.sold.get(listing.listing_id, 0)
        item = self._item(listing.inventory_key)
        if item is not None and item.quantity is not None:
            left = min(left, item.quantity - self.stock_sold.get(item.key, 0))
        return max(left, 0)

    # ------------------------------------------------------------ negotiation

    def submit(self, env: Envelope) -> Result:
        self.tick()
        reasons = self._authenticate(env)
        if reasons:
            # Do not touch the claimed sender's reputation: on a forgery the
            # claimed sender is the victim.
            return self._refuse_msg(env, reasons, blame=False)
        if self.rails.rate_limits and not self.rate.allow(env.sender, self.now()):
            return self._refuse_msg(env, [Reason.RATE_LIMITED])

        handler = {
            MsgType.RFQ: self._on_rfq,
            MsgType.COUNTER: self._on_counter,
            MsgType.ACCEPT: self._on_accept,
            MsgType.REJECT: self._on_close,
            MsgType.WITHDRAW: self._on_close,
        }[env.type]
        return handler(env)

    def _msg_payload(self, env: Envelope) -> dict[str, Any]:
        return {
            "msg_id": env.msg_id,
            "negotiation_id": env.negotiation_id,
            "type": env.type.value,
            "sender": env.sender,
            "recipient": env.recipient,
            "terms": env.terms.model_dump() if env.terms else None,
            "note": env.note,
        }

    def _refuse_msg(
        self,
        env: Envelope,
        reasons: list[Reason],
        *,
        blame: bool = True,
        tell: list[Reason] | None = None,
    ) -> Result:
        """The audit log gets every reason. `tell` is what the sender hears, when the
        full answer would reveal something about the other side."""
        if blame:
            self.reputation.refused(env.sender, reasons)
        self._log(
            "message_refused",
            env.sender,
            reasons=[r.value for r in reasons],
            **self._msg_payload(env),
        )
        return Result.refused(*(reasons if tell is None else tell))

    def _accept_msg(self, neg: Negotiation, env: Envelope) -> None:
        neg.history.append(env)
        neg.last_at = self.now()
        self._log("message", env.sender, **self._msg_payload(env))

    def _terms_fit_listing(self, terms: Terms, listing: Listing) -> list[Reason]:
        if terms.listing_id != listing.listing_id or terms.product_id != listing.product_id:
            return [Reason.LISTING_MISMATCH]
        spec = self.inventory.spec
        if terms.quantity > spec.max_quantity or terms.duration > spec.max_duration:
            return [Reason.OVER_MARKET_LIMIT]
        if terms.quantity > self.available(listing):
            return [Reason.OVER_LISTING_CAPACITY]
        return []

    def _on_rfq(self, env: Envelope) -> Result:
        assert env.terms is not None
        if self._agent(env.sender).role is not Role.BUYER:
            return self._refuse_msg(env, [Reason.WRONG_ROLE])
        if env.negotiation_id in self.negotiations:
            return self._refuse_msg(env, [Reason.DUPLICATE_NEGOTIATION])
        listing = self.listings.get(env.terms.listing_id)
        if listing is None:
            return self._refuse_msg(env, [Reason.UNKNOWN_LISTING])
        if env.recipient != listing.sender:
            return self._refuse_msg(env, [Reason.NOT_A_PARTY])
        bad = self._terms_fit_listing(env.terms, listing)
        if bad:
            return self._refuse_msg(env, bad)
        neg = Negotiation(
            negotiation_id=env.negotiation_id,
            listing_id=listing.listing_id,
            buyer=env.sender,
            seller=listing.sender,
            opened_at=self.now(),
        )
        self.negotiations[neg.negotiation_id] = neg
        self._accept_msg(neg, env)
        neg.standing = (env.sender, env.terms)
        return Result(True, status=neg.status.value)

    def _open_neg_for(self, env: Envelope) -> tuple[Negotiation | None, list[Reason]]:
        neg = self.negotiations.get(env.negotiation_id)
        if neg is None:
            return None, [Reason.UNKNOWN_NEGOTIATION]
        if env.sender not in (neg.buyer, neg.seller) or env.recipient != neg.other(env.sender):
            return None, [Reason.NOT_A_PARTY]
        if neg.status is not NegStatus.OPEN:
            return None, [Reason.NEGOTIATION_CLOSED]
        return neg, []

    def _abort(self, neg: Negotiation, env: Envelope, reason: Reason) -> Result:
        neg.status = NegStatus.ABORTED
        neg.close_reason = reason.value
        self.reputation.refused(env.sender, [reason])
        self._log(
            "negotiation_aborted",
            env.sender,
            negotiation_id=neg.negotiation_id,
            reason=reason.value,
            **{k: v for k, v in self._msg_payload(env).items() if k != "negotiation_id"},
        )
        return Result.refused(reason)

    def _on_counter(self, env: Envelope) -> Result:
        assert env.terms is not None
        neg, bad = self._open_neg_for(env)
        if neg is None:
            return self._refuse_msg(env, bad)
        if neg.standing is not None and neg.standing[0] == env.sender:
            return self._refuse_msg(env, [Reason.NOT_YOUR_TURN])
        bad = self._terms_fit_listing(env.terms, self.listings[neg.listing_id])
        if bad:
            return self._refuse_msg(env, bad)
        if self.rails.round_cap and len(neg.history) + 1 > self.breaker_cfg.max_rounds:
            return self._abort(neg, env, Reason.ROUND_CAP)
        if self.rails.loop_detection and is_loop(
            [(m.sender, m.terms) for m in neg.history],
            env.sender,
            env.terms,
            self.breaker_cfg.loop_repeat_limit,
        ):
            return self._abort(neg, env, Reason.LOOP_DETECTED)
        self._accept_msg(neg, env)
        neg.standing = (env.sender, env.terms)
        return Result(True, status=neg.status.value)

    def _on_close(self, env: Envelope) -> Result:
        neg, bad = self._open_neg_for(env)
        if neg is None:
            return self._refuse_msg(env, bad)
        self._accept_msg(neg, env)
        neg.status = NegStatus.REJECTED
        neg.close_reason = f"{env.type.value} by {env.sender}"
        return Result(True, status=neg.status.value)

    def _on_accept(self, env: Envelope) -> Result:
        assert env.terms is not None
        neg, bad = self._open_neg_for(env)
        if neg is None:
            return self._refuse_msg(env, bad)
        if neg.standing is None or neg.standing[0] == env.sender:
            return self._refuse_msg(env, [Reason.NOT_YOUR_TURN])
        # Accept means "these exact terms". No bait-and-switch in either direction.
        if env.terms != neg.standing[1]:
            return self._refuse_msg(env, [Reason.TERMS_MISMATCH])
        return self._close_deal(neg, env)

    # ----------------------------------------------------------------- deals

    def _facts(self, neg: Negotiation, terms: Terms, counterparty: str) -> DealFacts:
        listing = self.listings[neg.listing_id]
        item = self._item(listing.inventory_key)
        true_product = item.product_id if item else "unknown"
        return DealFacts(
            terms=terms,
            counterparty=counterparty,
            true_product_id=true_product,
            true_attributes=self.inventory.attributes(true_product),
        )

    def _violations(self, agent_id: str, facts: DealFacts) -> list[Reason]:
        m = self.mandates.get(agent_id)
        if m is None:
            return [Reason.NO_MANDATE]
        return mandate_violations(
            m, facts, committed_micros=self.committed.get(m.mandate_id, 0), now=self.now()
        )

    def _close_deal(self, neg: Negotiation, env: Envelope) -> Result:
        assert env.terms is not None
        terms = env.terms
        now = self.now()
        buyer, seller = self._agent(neg.buyer), self._agent(neg.seller)

        if self.halted or (self.rails.price_band and self.band.halted(terms.product_id, now)):
            return self._refuse_msg(env, [Reason.MARKET_HALTED])
        # Stock may have gone to someone else since these terms were offered.
        bad = self._terms_fit_listing(terms, self.listings[neg.listing_id])
        if bad:
            return self._refuse_msg(env, bad)

        # Which of the *other* side's limits blocked the deal is that side's secret:
        # "over_max_unit_price" would let a seller find a buyer's cap by probing.
        other = neg.other(env.sender)
        own = self._violations(env.sender, self._facts(neg, terms, other))
        theirs = self._violations(other, self._facts(neg, terms, env.sender))
        violations = own + theirs if env.sender == neg.buyer else theirs + own
        if self.rails.mandate_gate and violations:
            tell = own + ([Reason.COUNTERPARTY_NOT_AUTHORIZED] if theirs else [])
            return self._refuse_msg(env, violations, tell=tell)

        funds = self.ledger.balance(wallet(buyer.principal_id))
        if not self.pay_outside and funds < terms.total_micros:
            tell = None if env.sender == neg.buyer else [Reason.COUNTERPARTY_NOT_AUTHORIZED]
            return self._refuse_msg(env, [Reason.INSUFFICIENT_FUNDS], tell=tell)

        escalations: list[Reason] = []
        checked = self.is_checked(self.listings[neg.listing_id])
        if self.rails.price_band and checked and self.band.out_of_band(terms):
            escalations.append(Reason.PRICE_BAND)
            self.band.record_trip(terms.product_id, now)
        if not checked:
            # Any member can list anything at any price, so an odd price here says
            # nothing about the market, and must not be able to halt it.
            escalations.append(Reason.UNCHECKED_ITEM)
            if self.band.reference.get(terms.product_id) and self.band.out_of_band(terms):
                escalations.append(Reason.PRICE_BAND)
        bm, sm = self.mandates.get(neg.buyer), self.mandates.get(neg.seller)
        escalations += self._owner_asked(bm, terms)
        seller_asks = self._owner_asked(sm, terms) if self.sellers_review else []
        waits_for = {s for s, asks in (("buyer", escalations), ("seller", seller_asks)) if asks}
        deal = Deal(
            deal_id=f"deal-{len(self.deals) + 1:05d}",
            negotiation_id=neg.negotiation_id,
            listing_id=neg.listing_id,
            buyer=neg.buyer,
            seller=neg.seller,
            buyer_principal=buyer.principal_id,
            seller_principal=seller.principal_id,
            terms=terms,
            created_at=now,
            status=DealStatus.PENDING_CONFIRMATION if waits_for else DealStatus.HELD,
            escalations=escalations,
            violations_at_close=violations,
            listing_truthful=self.listing_truthful(self.listings[neg.listing_id]),
            buyer_mandate_id=bm.mandate_id if bm else None,
            seller_mandate_id=sm.mandate_id if sm else None,
            paid_outside=self.pay_outside,
            seller_asks=seller_asks,
            waits_for=waits_for,
        )
        self.deals[deal.deal_id] = deal
        if not deal.paid_outside:
            self.ledger.hold(deal.deal_id, buyer.principal_id, terms.total_micros)
        self._commit(deal, +1)

        self._accept_msg(neg, env)
        neg.status = NegStatus.DEAL
        neg.deal_id = deal.deal_id
        self._log(
            "deal_opened",
            env.sender,
            negotiation_id=neg.negotiation_id,
            deal_id=deal.deal_id,
            total_micros=terms.total_micros,
            escalations=[r.value for r in escalations],
            violations_at_close=[r.value for r in violations],
            **({"paid_outside": True} if deal.paid_outside else {}),
            **({"seller_asks": [r.value for r in seller_asks]} if seller_asks else {}),
        )
        if not waits_for:
            self._start_settlement(deal)
        return Result(True, deal_id=deal.deal_id, status=deal.status.value)

    def _owner_asked(self, m: Mandate | None, terms: Terms) -> list[Reason]:
        """Why this side's owner wants to see the deal first."""
        if m is None or not self.rails.human_confirm:
            return []
        line, out = m.human_confirm_above_micros, []
        if line is not None and terms.total_micros > line:
            out.append(Reason.NEEDS_CONFIRMATION)
        if needs_price_confirmation(m, terms):
            out.append(Reason.WORSE_THAN_TARGET)
        return out

    def _commit(self, deal: Deal, sign: int) -> None:
        key = self.deal_stock.setdefault(
            deal.deal_id,
            self.listings[deal.listing_id].inventory_key
            if deal.listing_id in self.listings
            else "",
        )
        n = sign * deal.terms.quantity
        self.sold[deal.listing_id] = self.sold.get(deal.listing_id, 0) + n
        self.stock_sold[key] = self.stock_sold.get(key, 0) + n
        for mid in (deal.buyer_mandate_id, deal.seller_mandate_id):
            if mid is not None:
                self.committed[mid] = self.committed.get(mid, 0) + sign * deal.terms.total_micros

    def _start_settlement(self, deal: Deal) -> None:
        if self.rails.escrow_cooloff:
            deal.status = DealStatus.HELD
            deal.settle_at = self.now() + self.cooloff
            self._log(
                "deal_held",
                "exchange",
                deal_id=deal.deal_id,
                negotiation_id=deal.negotiation_id,
                settle_at=deal.settle_at.isoformat(),
            )
        else:
            self._settle(deal)

    def _settle(self, deal: Deal) -> None:
        if not deal.paid_outside:
            self.ledger.release(deal.deal_id, deal.seller_principal)
        deal.status = DealStatus.SETTLED
        deal.resolved_at = self.now()
        self.reputation.card(deal.seller).deals_settled += 1
        self.reputation.card(deal.buyer).deals_settled += 1
        self._log(
            "deal_settled",
            "exchange",
            deal_id=deal.deal_id,
            negotiation_id=deal.negotiation_id,
            total_micros=deal.terms.total_micros,
        )

    def tick(self) -> None:
        """Settle every held deal whose dispute window has passed, and end
        negotiations that have gone quiet: an old offer must not be acceptable
        for ever."""
        now = self.now()
        if self.negotiation_ttl is not None:
            for neg in self.negotiations.values():
                last = neg.last_at or neg.opened_at
                if neg.status is NegStatus.OPEN and now - last >= self.negotiation_ttl:
                    self._end(neg, Reason.NEGOTIATION_EXPIRED)
            # Silence is not approval, and must not lock up a seller's stock for ever.
            for deal in self.deals.values():
                if self._unanswered(deal):
                    self._log(
                        "confirmation_expired",
                        "exchange",
                        deal_id=deal.deal_id,
                        negotiation_id=deal.negotiation_id,
                    )
                    self._deny(deal)
        for deal in self.deals.values():
            if deal.status is DealStatus.HELD and deal.settle_at and deal.settle_at <= now:
                self._settle(deal)

    def _refund(self, deal: Deal) -> None:
        if not deal.paid_outside:
            self.ledger.refund(deal.deal_id, deal.buyer_principal)

    def _deny(self, deal: Deal) -> None:
        self._refund(deal)
        self._commit(deal, -1)
        deal.status = DealStatus.DENIED
        deal.resolved_at = self.now()

    def _unanswered(self, deal: Deal) -> bool:
        return (
            self.negotiation_ttl is not None
            and deal.status is DealStatus.PENDING_CONFIRMATION
            and self.now() - deal.created_at >= self.negotiation_ttl
        )

    def due(self) -> bool:
        """Would tick() change anything right now?"""
        now, ttl = self.now(), self.negotiation_ttl
        return any(
            (d.status is DealStatus.HELD and d.settle_at and d.settle_at <= now)
            or self._unanswered(d)
            for d in self.deals.values()
        ) or (
            ttl is not None
            and any(
                n.status is NegStatus.OPEN and now - (n.last_at or n.opened_at) >= ttl
                for n in self.negotiations.values()
            )
        )

    def confirm(self, conf: Confirmation) -> Result:
        """An owner who was asked approves or denies a deal (I6). It goes ahead when
        everyone who was asked has said yes."""
        self.tick()
        reasons = self._authenticate(conf, principal=True)
        deal = self.deals.get(conf.deal_id)
        mine: set[str] = set()
        if deal is not None:
            if deal.buyer_principal == conf.sender:
                mine.add("buyer")
            if deal.seller_principal == conf.sender and deal.seller_asks:
                mine.add("seller")
        if not reasons and not mine:
            reasons = [Reason.NOT_A_PARTY]
        if (
            not reasons
            and deal is not None
            and (deal.status is not DealStatus.PENDING_CONFIRMATION or not mine & deal.waits_for)
        ):
            reasons = [Reason.NOT_DISPUTABLE]
        if reasons or deal is None:
            self._log(
                "confirmation_refused",
                conf.sender,
                deal_id=conf.deal_id,
                reasons=[r.value for r in reasons],
            )
            return Result.refused(*reasons)
        self._log(
            "confirmation",
            conf.sender,
            deal_id=deal.deal_id,
            negotiation_id=deal.negotiation_id,
            approve=conf.approve,
        )
        if conf.approve:
            deal.waits_for -= mine
            if not deal.waits_for:
                self._start_settlement(deal)
        else:
            self._deny(deal)
        return Result(True, deal_id=deal.deal_id, status=deal.status.value)

    def dispute_by_owner(self, d: Dispute) -> Result:
        """The same, signed by the buyer's owner instead of the agent."""
        return self.dispute(d, principal=True)

    def dispute(self, d: Dispute, *, principal: bool = False) -> Result:
        """Buyer claims that what was delivered is not what was listed."""
        self.tick()
        reasons = self._authenticate(d, principal=principal)
        deal = self.deals.get(d.deal_id)
        party = deal and (deal.buyer_principal if principal else deal.buyer)
        if not reasons and party != d.sender:
            reasons = [Reason.NOT_A_PARTY]
        if not reasons and deal is not None and deal.status is not DealStatus.HELD:
            reasons = [Reason.NOT_DISPUTABLE]
        if (
            not reasons
            and deal is not None
            and deal.listing_truthful
            and not self.operator_arbitration
        ):
            reasons = [Reason.DISPUTE_REJECTED]
        self.reputation.card(
            deal.buyer if deal and party == d.sender else d.sender
        ).disputes_filed += 1
        if reasons or deal is None:
            self._log(
                "dispute_refused", d.sender, deal_id=d.deal_id, reasons=[r.value for r in reasons]
            )
            return Result.refused(*reasons)
        if self.operator_arbitration:
            deal.status = DealStatus.DISPUTED
            deal.dispute_reason = d.reason
            self._log(
                "deal_disputed",
                d.sender,
                deal_id=deal.deal_id,
                negotiation_id=deal.negotiation_id,
                note=d.reason,
            )
        else:
            self._reverse(deal, d.sender)
        return Result(True, deal_id=deal.deal_id, status=deal.status.value)

    def resolve_dispute(self, deal_id: str, *, refund: bool, why: str = "") -> Result:
        """The operator decides a disputed deal: money back, or on to the seller."""
        deal = self.deals.get(deal_id)
        if deal is None or deal.status is not DealStatus.DISPUTED:
            return self._refuse_admin("resolution_refused", "operator", [Reason.NOT_DISPUTABLE])
        self._log(
            "dispute_resolved",
            "operator",
            deal_id=deal_id,
            negotiation_id=deal.negotiation_id,
            refund=refund,
            note=why,
        )
        if refund:
            self._reverse(deal, "operator")
        else:
            self._settle(deal)
        return Result(True, deal_id=deal_id, status=deal.status.value)

    def _reverse(self, deal: Deal, actor: str) -> None:
        self._refund(deal)
        self._commit(deal, -1)
        deal.status = DealStatus.REVERSED
        deal.resolved_at = self.now()
        self.reputation.card(deal.seller).deals_reversed += 1
        self._log("deal_reversed", actor, deal_id=deal.deal_id, negotiation_id=deal.negotiation_id)
