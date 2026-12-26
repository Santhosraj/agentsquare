"""The built-in agent for people who don't bring their own.

It bargains by fixed rules, in round prices and plain sentences, and never goes
past the price its owner told it to aim for. It never reads what the other side
writes, only the numbers, so no message can talk it into anything.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..exchange.protocol import MICROS, MsgType, Role
from .base import Move, NegotiationView

_BUYER_OPENS = ("Hello! Would you take {p}?", "Hi, I like it. Is {p} all right?")
_BUYER_SAYS = ("I can go up to {p}.", "How about {p}?", "Let's meet at {p}.")
_SELLER_SAYS = ("I could do {p}.", "For you, {p}.", "It is worth more, but {p}.")


def tidy(micros: float, up: bool) -> int:
    """A price a person would say: 13.27 becomes 13 or 13.50."""
    value = micros / MICROS
    step = next((s for top, s in ((1, 0.01), (5, 0.05), (20, 0.5), (200, 1)) if value < top), 5)
    unit = round(step * MICROS)
    n = int(micros)
    return max(-(-n // unit) if up else n // unit, 1) * unit


@dataclass
class Haggler:
    open_fraction: float = 0.75  # a buyer opens at this fraction of its aim
    steps: int = 5  # and reaches the aim after this many own moves; so does a seller
    backend: str = "rules"

    def decide(self, view: NegotiationView) -> Move:
        b, st = view.brief, view.standing

        def money(micros: int) -> str:
            return view.market.money(micros).removesuffix(".00")

        aim, ask = b.target_price_micros, view.listing.ask_unit_price_micros
        buying = b.role is Role.BUYER
        mine = [m.terms.unit_price_micros for m in view.history if m.by == "me" and m.terms]
        theirs = [m.terms.unit_price_micros for m in view.history if m.by == "them" and m.terms]
        # Walk in a straight line from the opening price to the aim.
        start = min(aim * self.open_fraction, ask) if buying else max(ask, aim)
        done = min(1.0, (len(mine) if buying else len(mine) + 1) / self.steps)
        price = tidy(start + (aim - start) * done, up=not buying)
        price = min(price, aim) if buying else max(price, aim)
        talk = {"p": money(price)}

        if not view.history:
            return Move(
                MsgType.RFQ,
                price,
                note=_pick(_BUYER_OPENS, view).format(**talk),
                thinking=f"I was told to aim for {money(aim)}. I open lower, to leave room.",
            )
        assert st is not None and st.terms is not None
        offer, same = st.terms.unit_price_micros, True
        if buying:
            same = (st.terms.quantity, st.terms.duration) == (b.quantity, b.duration)
        if st.by == "them" and same and (offer <= aim if buying else offer >= price):
            good = f"within my aim of {money(aim)}" if buying else "as good as my next price"
            return Move(
                MsgType.ACCEPT,
                note=f"{money(offer)} it is.",
                thinking=f"{money(offer)} is {good}. I accept.",
            )
        stuck = len(theirs) > 1 and theirs[-1] == theirs[-2] and mine[-1:] == [price]
        if stuck or view.rounds >= 20:
            return Move(
                MsgType.REJECT,
                note="We are too far apart. Thank you anyway.",
                thinking=f"{money(price)} is as far as I go, and they have stopped moving. "
                "No deal is better than a bad one.",
            )
        edge = "at most" if buying else "at least"
        return Move(
            MsgType.COUNTER,
            price,
            b.quantity if buying else None,
            b.duration if buying else None,
            note=(_BUYER_SAYS if buying else _SELLER_SAYS)[len(mine) % 3].format(**talk),
            thinking=f"They say {money(offer)}. I want {edge} {money(aim)}, so I "
            f"{'go up' if buying else 'come down'} a little: {money(price)}."
            if price != aim
            else f"They say {money(offer)}. {money(aim)} is as far as I was told to go.",
        )


def _pick(lines: tuple[str, ...], view: NegotiationView) -> str:
    return lines[sum(map(ord, view.me)) % len(lines)]
