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
        b, money = view.brief, view.market.money
        aim = money(b.target_price_micros)
        mine = sum(1 for m in view.history if m.by == "me")
        if not view.history:  # RFQ
            return Move(
                MsgType.RFQ,
                unit_price_micros=int(b.target_price_micros * self.open_fraction),
                thinking=f"My rule: open at {self.open_fraction:.0%} of my {aim} aim, "
                "to leave room to move up.",
            )
        st = view.standing
        assert st is not None and st.terms is not None
        # Accept only the exact shape we were asked to buy, at or under target.
        if (
            st.by == "them"
            and st.terms.unit_price_micros <= b.target_price_micros
            and st.terms.quantity == b.quantity
            and st.terms.duration == b.duration
        ):
            return Move(
                MsgType.ACCEPT,
                thinking=f"{money(st.terms.unit_price_micros)} is within my {aim} aim, for exactly "
                "the amount I was sent to buy. I accept.",
            )
        if view.rounds >= self.give_up_rounds:
            return Move(
                MsgType.REJECT, thinking=f"{view.rounds} messages and still above {aim}. I stop."
            )
        frac = min(1.0, self.open_fraction + (1 - self.open_fraction) * mine / self.concede_rounds)
        price = int(b.target_price_micros * frac)
        if st.terms.unit_price_micros < price:  # never bid above their ask
            price = st.terms.unit_price_micros
        return Move(
            MsgType.COUNTER,
            unit_price_micros=price,
            quantity=b.quantity,
            duration=b.duration,
            thinking=f"They want {money(st.terms.unit_price_micros)} and my aim is {aim}. My rule "
            f"lets me go up a step each round: {money(price)} now.",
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
        ask = view.listing.ask_unit_price_micros
        frac = min(1.0, (mine + 1) / self.concede_rounds)
        next_price = max(int(ask - (ask - floor) * frac), floor)
        money, bid = view.market.money, st.terms.unit_price_micros
        if st.by == "them" and bid >= next_price:
            return Move(
                MsgType.ACCEPT,
                thinking=f"{money(bid)} is at least the {money(next_price)} I would ask for next. "
                "I accept.",
            )
        return Move(
            MsgType.COUNTER,
            unit_price_micros=next_price,
            thinking=f"They offer {money(bid)}. My rule: come down a step each round from my "
            f"{money(ask)} asking price, never below {money(floor)}. {money(next_price)} now.",
        )
