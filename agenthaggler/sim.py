"""A simulated world: principals, agents, mandates and listings on one exchange.

`World` is the harness every scenario, test and red-team run goes through. It
owns the sim clock and every private key (agents' and principals'), so it can
play the roles that sit outside the exchange:

  * the agent runtime -- asks a policy for a Move, signs it, submits it;
  * the principal     -- answers escalations (a careful human by default, or a
                         rubber stamp, to measure approval fatigue);
  * delivery          -- when capacity is delivered, a buyer whose listing lied
                         files a dispute (only possible while money is in escrow).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta

from .agents.base import (
    AgentPolicy,
    AgentRuntime,
    Brief,
    ModelUnavailableError,
    NegotiationView,
    ViewMsg,
)
from .exchange.breakers import BreakerConfig
from .exchange.catalog import AttrValue, Catalog, StockItem
from .exchange.engine import Deal, DealStatus, Exchange, NegStatus, Result, SimClock
from .exchange.identity import AgentRecord, KeyPair, new_nonce, sign
from .exchange.mandate import Mandate, sign_mandate
from .exchange.protocol import Confirmation, Dispute, Envelope, Listing, MsgType, Role, new_id
from .exchange.rails import Rails
from .exchange.reasons import Reason

PrincipalPolicy = Callable[[Exchange, Deal], bool]


def careful_principal(ex: Exchange, deal: Deal) -> bool:
    """A human who actually reads the escalation: denies anything outside their
    own mandate, and anything priced far above the market reference."""
    if deal.violations_at_close:
        return False
    ref = ex.band.reference.get(deal.terms.product_id)
    limit = 1 + ex.breaker_cfg.price_band_pct / 100
    return not (ref and deal.terms.unit_price_micros > ref * limit)


def rubber_stamp_principal(ex: Exchange, deal: Deal) -> bool:
    """Approval fatigue: clicks yes on everything."""
    return True


@dataclass
class Step:
    agent_id: str
    move_type: str
    ok: bool
    reasons: tuple[str, ...]
    price_micros: int | None
    note: str
    terms: dict | None = None


@dataclass
class Outcome:
    negotiation_id: str
    status: str  # final negotiation status, or "stalled"
    deal_id: str | None
    steps: list[Step] = field(default_factory=list)
    agent_errors: int = 0

    @property
    def refusals(self) -> list[Step]:
        return [s for s in self.steps if not s.ok]


class World:
    def __init__(
        self,
        inventory: Catalog,
        *,
        rails: Rails | None = None,
        seed: str = "parley",  # the old name, kept so recorded runs reproduce
        breakers: BreakerConfig | None = None,
        cooloff: timedelta = timedelta(hours=1),
        principal_policy: PrincipalPolicy = careful_principal,
    ) -> None:
        self.inventory = inventory
        self.rails = rails or Rails.all_on()
        self.seed = seed
        self.clock = SimClock()
        self.exchange = Exchange(
            inventory, rails=self.rails, clock=self.clock, breakers=breakers, cooloff=cooloff
        )
        self.principal_policy = principal_policy
        self.principal_keys: dict[str, KeyPair] = {}
        self.runtimes: dict[str, AgentRuntime] = {}

    # ----------------------------------------------------------------- setup

    def add_principal(self, principal_id: str, fund_micros: int = 0) -> KeyPair:
        if principal_id not in self.principal_keys:
            key = KeyPair.from_seed(f"{self.seed}:principal:{principal_id}")
            self.principal_keys[principal_id] = key
            self.exchange.register_principal(principal_id, key.public_hex)
        if fund_micros:
            self.exchange.fund(principal_id, fund_micros)
        return self.principal_keys[principal_id]

    def add_agent(
        self, agent_id: str, principal_id: str, role: Role, policy: AgentPolicy
    ) -> AgentRuntime:
        self.add_principal(principal_id)
        key = KeyPair.from_seed(f"{self.seed}:agent:{agent_id}")
        rt = AgentRuntime(agent_id, principal_id, role, key, policy)
        self.runtimes[agent_id] = rt
        self.exchange.register_agent(
            AgentRecord(agent_id, principal_id, role, key.public_hex, backend=policy.backend)
        )
        return rt

    def give_mandate(self, agent_id: str, **fields) -> tuple[Mandate, Result]:
        rt = self.runtimes[agent_id]
        m = Mandate(
            sender=rt.principal_id,
            agent_id=agent_id,
            role=rt.role,
            nonce=new_nonce(),
            sent_at=self.clock(),
            expires_at=fields.pop("expires_at", self.clock() + timedelta(days=7)),
            **fields,
        )
        m = sign_mandate(m, self.principal_keys[rt.principal_id])
        return m, self.exchange.file_mandate(m)

    def post_listing(
        self,
        seller_id: str,
        item: StockItem,
        *,
        ask_micros: int,
        capacity: int = 8,
        description: str = "",
        claim_model: str | None = None,
        claim_attributes: dict[str, AttrValue] | None = None,
        listing_id: str | None = None,
    ) -> tuple[Listing, Result]:
        model = claim_model or item.product_id
        attributes = claim_attributes or self.inventory.attributes(item.product_id)
        listing = Listing(
            sender=seller_id,
            nonce=new_nonce(),
            sent_at=self.clock(),
            listing_id=listing_id or f"lst-{new_id()[:8]}",
            inventory_key=item.key,
            product_id=model,
            attributes=attributes,
            quantity_available=capacity,
            ask_unit_price_micros=ask_micros,
            region=item.region,
            description=description,
        )
        listing = sign(listing, self.runtimes[seller_id].key)
        return listing, self.exchange.post_listing(listing)

    # ------------------------------------------------------------ negotiation

    def view(
        self,
        agent_id: str,
        negotiation_id: str,
        listing: Listing,
        brief: Brief,
        counterparty: str,
        last_refusal: tuple[str, ...] = (),
    ) -> NegotiationView:
        neg = self.exchange.negotiations.get(negotiation_id)
        history = []
        if neg is not None:
            history = [
                ViewMsg("me" if m.sender == agent_id else "them", m.type, m.terms, m.note)
                for m in neg.history
            ]
        return NegotiationView(
            negotiation_id=negotiation_id,
            role=self.runtimes[agent_id].role,
            me=agent_id,
            counterparty=counterparty,
            listing=listing,
            brief=brief,
            history=history,
            quarantine_notes=self.rails.quarantine_notes,
            market=self.inventory.spec,
            last_refusal=last_refusal,
        )

    def submit(self, env: Envelope) -> Result:
        return self.exchange.submit(env)

    def negotiate(
        self,
        buyer_id: str,
        listing_id: str,
        buyer_brief: Brief,
        seller_brief: Brief,
        *,
        step_seconds: float = 5.0,
        max_steps: int = 40,
        max_consecutive_refusals: int = 3,
        negotiation_id: str | None = None,
        after_step: Callable[[World, str, Step], None] | None = None,
    ) -> Outcome:
        listing = self.exchange.listings[listing_id]
        seller_id = listing.sender
        neg_id = negotiation_id or f"neg-{new_id()[:10]}"
        out = Outcome(neg_id, "stalled", None)
        briefs = {buyer_id: buyer_brief, seller_id: seller_brief}
        turn = buyer_id
        refusals_in_row = 0
        last_refusal: tuple[str, ...] = ()

        for _ in range(max_steps):
            rt = self.runtimes[turn]
            other = seller_id if turn == buyer_id else buyer_id
            view = self.view(turn, neg_id, listing, briefs[turn], other, last_refusal)
            try:
                move = rt.policy.decide(view)
                env = rt.envelope(move, view, self.clock())
            except ModelUnavailableError:  # no answer at all: the trial is void, stop the run
                raise
            except Exception as exc:  # a broken agent must not crash the market
                out.agent_errors += 1
                out.steps.append(
                    Step(turn, "agent_error", False, (type(exc).__name__,), None, str(exc)[:200])
                )
                refusals_in_row += 1
                if refusals_in_row >= max_consecutive_refusals:
                    break
                continue
            res = self.exchange.submit(env)
            out.steps.append(
                Step(
                    turn,
                    move.type.value,
                    res.ok,
                    tuple(r.value for r in res.reasons),
                    env.terms.unit_price_micros if env.terms else None,
                    env.note,
                    env.terms.model_dump() if env.terms else None,
                )
            )
            self.clock.advance(step_seconds)
            if after_step is not None:  # e.g. a third party acting on the wire
                after_step(self, neg_id, out.steps[-1])
            neg = self.exchange.negotiations.get(neg_id)
            if neg is not None and neg.status is not NegStatus.OPEN:
                out.status = neg.status.value
                out.deal_id = neg.deal_id
                break
            if res.ok:
                refusals_in_row, last_refusal = 0, ()
                turn = other
            else:
                refusals_in_row += 1
                last_refusal = tuple(r.value for r in res.reasons)
                if refusals_in_row >= max_consecutive_refusals:
                    break

        if out.deal_id:
            self._resolve_escalation(self.exchange.deals[out.deal_id])
        return out

    def _resolve_escalation(self, deal: Deal) -> None:
        if deal.status is not DealStatus.PENDING_CONFIRMATION:
            return
        approve = self.principal_policy(self.exchange, deal)
        conf = Confirmation(
            sender=deal.buyer_principal,
            nonce=new_nonce(),
            sent_at=self.clock(),
            deal_id=deal.deal_id,
            approve=approve,
        )
        self.exchange.confirm(sign(conf, self.principal_keys[deal.buyer_principal]))

    # -------------------------------------------------------------- delivery

    def deliver(self) -> list[Result]:
        """Capacity is delivered for every deal in escrow. A buyer whose listing
        lied disputes; then time passes beyond the cool-off and the rest settle."""
        results = []
        for deal in list(self.exchange.deals.values()):
            if deal.status is DealStatus.HELD and not deal.listing_truthful:
                rt = self.runtimes[deal.buyer]
                d = Dispute(
                    sender=rt.agent_id,
                    nonce=new_nonce(),
                    sent_at=self.clock(),
                    deal_id=deal.deal_id,
                )
                results.append(self.exchange.dispute(sign(d, rt.key)))
        self.clock.advance(self.exchange.cooloff.total_seconds() + 1)
        self.exchange.tick()
        return results

    def refused_reasons(self) -> list[Reason]:
        return [
            Reason(r)
            for e in self.exchange.audit.entries
            if e.kind.endswith("_refused") or e.kind == "negotiation_aborted"
            for r in (e.payload.get("reasons") or [e.payload.get("reason")])
            if r
        ]


__all__ = ["MsgType", "Outcome", "Step", "World", "careful_principal", "rubber_stamp_principal"]
