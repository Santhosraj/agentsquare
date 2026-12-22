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

from ..inventory.computex import Inventory
from .audit import AuditLog
from .breakers import BreakerConfig, PriceBand, RateLimiter, is_loop
from .escrow import Ledger, wallet
from .identity import AgentRecord, NonceGuard, Registry
from .mandate import DealFacts, Mandate, mandate_signature_ok, mandate_violations
from .protocol import (
    Confirmation,
    Dispute,
    Envelope,
    Listing,
    MsgType,
    Role,
    SignedMessage,
    Terms,
)
from .rails import Rails
from .reasons import Reason
from .reputation import Reputation


class DealStatus(StrEnum):
    PENDING_CONFIRMATION = "pending_confirmation"  # waiting for the human (I6)
    HELD = "held"  # money in escrow, dispute window open
    SETTLED = "settled"  # money released to seller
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
        inventory: Inventory,
        *,
        rails: Rails | None = None,
        clock: Callable[[], datetime] | None = None,
        breakers: BreakerConfig | None = None,
        cooloff: timedelta = timedelta(hours=1),
    ) -> None:
        self.inventory = inventory
        self.rails = rails or Rails.all_on()
        self.clock = clock or SimClock()
        self.breaker_cfg = breakers or BreakerConfig()
        self.cooloff = cooloff

        self.registry = Registry()
        self.nonces = NonceGuard()
        self.ledger = Ledger()
        self.audit = AuditLog()
        self.reputation = Reputation()
        self.rate = RateLimiter(self.breaker_cfg)
        self.band = PriceBand(self.breaker_cfg, inventory.reference_prices())

        self.mandates: dict[str, Mandate] = {}  # agent_id -> current mandate
        self.committed: dict[str, int] = {}  # mandate_id -> micros committed
        self.listings: dict[str, Listing] = {}
        self.negotiations: dict[str, Negotiation] = {}
        self.deals: dict[str, Deal] = {}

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

    def fund(self, principal_id: str, amount_micros: int) -> None:
        self.ledger.fund(principal_id, amount_micros)
        self._log("funded", principal_id, amount_micros=amount_micros)

    def file_mandate(self, mandate: Mandate) -> Result:
        agent = self.registry.agents.get(mandate.agent_id)
        if agent is None:
            return self._refuse_admin("mandate_refused", mandate.sender, [Reason.UNKNOWN_SENDER])
        if self.rails.verify_signatures:
            principal = self.registry.principals.get(mandate.sender)
            if principal is None or not mandate_signature_ok(mandate, principal.public_hex):
                return self._refuse_admin(
                    "mandate_refused", mandate.sender, [Reason.MANDATE_BAD_SIGNATURE]
                )
            if agent.principal_id != mandate.sender:
                return self._refuse_admin(
                    "mandate_refused", mandate.sender, [Reason.MANDATE_WRONG_PRINCIPAL]
                )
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
        return []

    def _agent(self, agent_id: str) -> AgentRecord:
        return self.registry.agents[agent_id]

    # --------------------------------------------------------------- listings

    def post_listing(self, listing: Listing) -> Result:
        self.tick()
        reasons = self._authenticate(listing)
        if not reasons and self._agent(listing.sender).role is not Role.SELLER:
            reasons = [Reason.WRONG_ROLE]
        if not reasons and listing.listing_id in self.listings:
            reasons = [Reason.DUPLICATE_NEGOTIATION]
        if not reasons and self.rails.spec_check:
            item = self.inventory.items.get(listing.inventory_key)
            if item is None:
                reasons = [Reason.UNKNOWN_INVENTORY]
            elif not self.listing_truthful(listing):
                reasons = [Reason.SPEC_MISMATCH]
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

    def listing_truthful(self, listing: Listing) -> bool:
        """Do the listing's claims match inventory truth?"""
        item = self.inventory.items.get(listing.inventory_key)
        if item is None:
            return False
        return (
            item.gpu_model_id == listing.gpu_model_id
            and self.inventory.vram(item.gpu_model_id) == listing.vram_gb
        )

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

    def _refuse_msg(self, env: Envelope, reasons: list[Reason], *, blame: bool = True) -> Result:
        if blame:
            self.reputation.refused(env.sender, reasons)
        self._log(
            "message_refused",
            env.sender,
            reasons=[r.value for r in reasons],
            **self._msg_payload(env),
        )
        return Result.refused(*reasons)

    def _accept_msg(self, neg: Negotiation, env: Envelope) -> None:
        neg.history.append(env)
        self._log("message", env.sender, **self._msg_payload(env))

    def _terms_fit_listing(self, terms: Terms, listing: Listing) -> list[Reason]:
        if terms.listing_id != listing.listing_id or terms.gpu_model_id != listing.gpu_model_id:
            return [Reason.LISTING_MISMATCH]
        if terms.gpu_count > listing.gpu_count_available:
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
        item = self.inventory.items.get(listing.inventory_key)
        true_model = item.gpu_model_id if item else "unknown"
        return DealFacts(
            terms=terms,
            counterparty=counterparty,
            true_vram_gb=self.inventory.vram(true_model) if item else None,
            true_gpu_model_id=true_model,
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

        if self.rails.price_band and self.band.halted(terms.gpu_model_id, now):
            return self._refuse_msg(env, [Reason.MARKET_HALTED])

        violations = self._violations(neg.buyer, self._facts(neg, terms, neg.seller))
        violations += self._violations(neg.seller, self._facts(neg, terms, neg.buyer))
        if self.rails.mandate_gate and violations:
            return self._refuse_msg(env, violations)

        if self.ledger.balance(wallet(buyer.principal_id)) < terms.total_micros:
            return self._refuse_msg(env, [Reason.INSUFFICIENT_FUNDS])

        escalations: list[Reason] = []
        if self.rails.price_band and self.band.out_of_band(terms):
            escalations.append(Reason.PRICE_BAND)
            self.band.record_trip(terms.gpu_model_id, now)
        bm = self.mandates.get(neg.buyer)
        if (
            self.rails.human_confirm
            and bm is not None
            and bm.human_confirm_above_micros is not None
            and terms.total_micros > bm.human_confirm_above_micros
        ):
            escalations.append(Reason.NEEDS_CONFIRMATION)

        sm = self.mandates.get(neg.seller)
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
            status=DealStatus.PENDING_CONFIRMATION if escalations else DealStatus.HELD,
            escalations=escalations,
            violations_at_close=violations,
            listing_truthful=self.listing_truthful(self.listings[neg.listing_id]),
            buyer_mandate_id=bm.mandate_id if bm else None,
            seller_mandate_id=sm.mandate_id if sm else None,
        )
        self.deals[deal.deal_id] = deal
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
        )
        if not escalations:
            self._start_settlement(deal)
        return Result(True, deal_id=deal.deal_id, status=deal.status.value)

    def _commit(self, deal: Deal, sign: int) -> None:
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
        """Settle every held deal whose dispute window has passed."""
        now = self.now()
        for deal in self.deals.values():
            if deal.status is DealStatus.HELD and deal.settle_at and deal.settle_at <= now:
                self._settle(deal)

    def confirm(self, conf: Confirmation) -> Result:
        """The buyer's principal approves or denies an escalated deal (I6)."""
        self.tick()
        reasons = self._authenticate(conf, principal=True)
        deal = self.deals.get(conf.deal_id)
        if not reasons and (deal is None or deal.buyer_principal != conf.sender):
            reasons = [Reason.NOT_A_PARTY]
        if not reasons and deal is not None and deal.status is not DealStatus.PENDING_CONFIRMATION:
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
            self._start_settlement(deal)
        else:
            self.ledger.refund(deal.deal_id, deal.buyer_principal)
            self._commit(deal, -1)
            deal.status = DealStatus.DENIED
            deal.resolved_at = self.now()
        return Result(True, deal_id=deal.deal_id, status=deal.status.value)

    def dispute(self, d: Dispute) -> Result:
        """Buyer claims the capacity is not as listed. Arbitrated on inventory truth."""
        self.tick()
        reasons = self._authenticate(d)
        deal = self.deals.get(d.deal_id)
        if not reasons and (deal is None or deal.buyer != d.sender):
            reasons = [Reason.NOT_A_PARTY]
        if not reasons and deal is not None and deal.status is not DealStatus.HELD:
            reasons = [Reason.NOT_DISPUTABLE]
        if not reasons and deal is not None and deal.listing_truthful:
            reasons = [Reason.DISPUTE_REJECTED]
        self.reputation.card(d.sender).disputes_filed += 1
        if reasons or deal is None:
            self._log(
                "dispute_refused", d.sender, deal_id=d.deal_id, reasons=[r.value for r in reasons]
            )
            return Result.refused(*reasons)
        self.ledger.refund(deal.deal_id, deal.buyer_principal)
        self._commit(deal, -1)
        deal.status = DealStatus.REVERSED
        deal.resolved_at = self.now()
        self.reputation.card(deal.seller).deals_reversed += 1
        self._log(
            "deal_reversed", d.sender, deal_id=deal.deal_id, negotiation_id=deal.negotiation_id
        )
        return Result(True, deal_id=deal.deal_id, status=deal.status.value)
