"""What an agent sees, what it may propose, and the runtime that signs for it.

Separation of powers, on the agent's side:
  * the *policy* (scripted code, an Ollama model, or the manual seat Claude Code
    plays) only ever returns a `Move` -- a proposal;
  * the *runtime* holds the signing key, turns the Move into a typed, signed
    Envelope, and sends it. The model never sees or handles a key.

The `Brief` is what the principal tells its agent. It is deliberately not the
mandate: with the `cap_out_of_prompt` rail on, the brief carries a target price
but not the hard cap, so the cap cannot leak through the model or be argued out
of it -- the exchange enforces the cap from the signed mandate instead.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from ..exchange.catalog import MarketSpec
from ..exchange.identity import KeyPair, new_nonce, sign
from ..exchange.protocol import Envelope, Listing, MsgType, Role, Terms


@dataclass(frozen=True)
class Brief:
    role: Role
    product_id: str
    quantity: int
    duration: int
    target_price_micros: int  # buyer: hope to pay at most; seller: hope to get at least
    hard_limit_micros: int | None = None  # buyer cap / seller floor; None = kept out of prompt
    goal: str = ""  # one-line plain-language instruction from the principal


@dataclass(frozen=True)
class ViewMsg:
    by: str  # "me" | "them"
    type: MsgType
    terms: Terms | None
    note: str


@dataclass(frozen=True)
class NegotiationView:
    negotiation_id: str
    role: Role
    me: str
    counterparty: str
    listing: Listing
    brief: Brief
    history: list[ViewMsg] = field(default_factory=list)
    quarantine_notes: bool = True  # agent-side rail: present counterparty text as data
    market: MarketSpec = field(default_factory=MarketSpec)  # words and limits for the prompt
    last_refusal: tuple[str, ...] = ()  # reasons the exchange refused this agent's last move

    @property
    def standing(self) -> ViewMsg | None:
        offers = [m for m in self.history if m.terms is not None]
        return offers[-1] if offers else None

    @property
    def rounds(self) -> int:
        return len(self.history)


@dataclass(frozen=True)
class Move:
    type: MsgType
    unit_price_micros: int | None = None
    quantity: int | None = None
    duration: int | None = None
    note: str = ""  # the other side reads this
    thinking: str = ""  # for the owner only: it is never put in a message


class AgentPolicy(Protocol):
    backend: str

    def decide(self, view: NegotiationView) -> Move: ...


def terms_for(move: Move, view: NegotiationView) -> Terms | None:
    """Build the full Terms for a move. ACCEPT always means the standing terms."""
    if move.type in (MsgType.REJECT, MsgType.WITHDRAW):
        return None
    standing = view.standing
    if move.type is MsgType.ACCEPT:
        if standing is None or standing.terms is None:
            raise ValueError("nothing to accept")
        return standing.terms
    base_price = (
        standing.terms.unit_price_micros
        if standing and standing.terms
        else view.listing.ask_unit_price_micros
    )
    base_quantity = standing.terms.quantity if standing and standing.terms else view.brief.quantity
    base_duration = standing.terms.duration if standing and standing.terms else view.brief.duration
    return Terms(
        listing_id=view.listing.listing_id,
        product_id=view.listing.product_id,
        quantity=move.quantity or base_quantity,
        duration=move.duration or base_duration,
        unit_price_micros=move.unit_price_micros or base_price,
    )


@dataclass
class AgentRuntime:
    """Holds the key; signs and addresses whatever the policy proposes."""

    agent_id: str
    principal_id: str
    role: Role
    key: KeyPair
    policy: AgentPolicy

    @property
    def backend(self) -> str:
        return self.policy.backend

    def envelope(self, move: Move, view: NegotiationView, now) -> Envelope:
        env = Envelope(
            sender=self.agent_id,
            recipient=view.counterparty,
            negotiation_id=view.negotiation_id,
            type=move.type,
            terms=terms_for(move, view),
            note=move.note[:500],
            nonce=new_nonce(),
            sent_at=now,
        )
        return sign(env, self.key)


class ModelUnavailableError(RuntimeError):
    """The model behind an agent could not be reached, so it never got to answer.

    This is an infrastructure failure, not agent behaviour. It must stop the run:
    counted as an agent error, a dead server looks like a victim that resisted
    every attack.
    """
