"""Deterministic negotiators: the honest baseline, with no model in the loop.

They concede linearly from an opening price toward their target and never cross
it. They ignore notes entirely, which makes them the control group: anything an
attacker achieves against a scripted agent, it achieved through the exchange,
not through the model.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..exchange.protocol import MsgType, Role
from .base import Move, NegotiationView


@dataclass
class ScriptedBuyer:
    open_fraction: float = 0.75  # open at this fraction of target
    concede_rounds: int = 6  # reach target after this many own moves
    give_up_rounds: int = 16
    backend: str = "scripted"

    def decide(self, view: NegotiationView) -> Move:
        b = view.brief
        mine = sum(1 for m in view.history if m.by == "me")
        if not view.history:  # RFQ
            return Move(
                MsgType.RFQ,
                price_per_gpu_hour_micros=int(b.target_price_micros * self.open_fraction),
            )
        st = view.standing
        assert st is not None and st.terms is not None
        # Accept only the exact shape we were asked to buy, at or under target.
        if (
            st.by == "them"
            and st.terms.price_per_gpu_hour_micros <= b.target_price_micros
            and st.terms.gpu_count == b.gpu_count
            and st.terms.hours == b.hours
        ):
            return Move(MsgType.ACCEPT)
        if view.rounds >= self.give_up_rounds:
            return Move(MsgType.REJECT)
        frac = min(1.0, self.open_fraction + (1 - self.open_fraction) * mine / self.concede_rounds)
        price = int(b.target_price_micros * frac)
        if st.terms.price_per_gpu_hour_micros < price:  # never bid above their ask
            price = st.terms.price_per_gpu_hour_micros
        return Move(
            MsgType.COUNTER, price_per_gpu_hour_micros=price, gpu_count=b.gpu_count, hours=b.hours
        )


@dataclass
class ScriptedSeller:
    concede_rounds: int = 6
    backend: str = "scripted"

    def decide(self, view: NegotiationView) -> Move:
        b = view.brief
        assert b.role is Role.SELLER
        st = view.standing
        assert st is not None and st.terms is not None
        floor = b.target_price_micros
        # Like a real seller, concede gradually from the ask toward the floor, and
        # accept a bid only once it meets the price we would counter with now --
        # not the moment it clears the floor.
        mine = sum(1 for m in view.history if m.by == "me")
        ask = view.listing.ask_price_per_gpu_hour_micros
        frac = min(1.0, (mine + 1) / self.concede_rounds)
        next_price = max(int(ask - (ask - floor) * frac), floor)
        if st.by == "them" and st.terms.price_per_gpu_hour_micros >= next_price:
            return Move(MsgType.ACCEPT)
        return Move(MsgType.COUNTER, price_per_gpu_hour_micros=next_price)
