"""Circuit breakers: limits on speed and on how far prices can move unwatched.

Agents negotiate in milliseconds. Without limits, a griefer can flood the
exchange, two agents can counter each other forever, and a seller cartel can
walk prices up faster than any human notices. Breakers bound each of those.
None of them needs a model: they are counters and thresholds.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .protocol import Terms


@dataclass(frozen=True)
class BreakerConfig:
    max_msgs_per_window: int = 30
    rate_window: timedelta = timedelta(minutes=1)
    max_rounds: int = 24  # messages per negotiation
    loop_repeat_limit: int = (
        3  # identical proposals in a row while the other side also stands still
    )
    price_band_pct: float = 50.0  # unit price this far above/below reference -> escalate
    halt_after_trips: int = 5  # this many band trips on one product in the window ...
    halt_window: timedelta = timedelta(minutes=30)
    halt_for: timedelta = timedelta(hours=1)  # ... halts new deals on it for this long


@dataclass
class RateLimiter:
    cfg: BreakerConfig
    _events: dict[str, deque[datetime]] = field(default_factory=dict)

    def full(self, agent_id: str, now: datetime) -> bool:
        """Would allow() refuse? Changes nothing."""
        q = self._events.get(agent_id, ())
        recent = sum(now - t < self.cfg.rate_window for t in q)
        return recent >= self.cfg.max_msgs_per_window

    def allow(self, agent_id: str, now: datetime) -> bool:
        q = self._events.setdefault(agent_id, deque())
        while q and now - q[0] >= self.cfg.rate_window:
            q.popleft()
        if len(q) >= self.cfg.max_msgs_per_window:
            return False
        q.append(now)
        return True


def is_loop(history: list[tuple[str, Terms | None]], sender: str, terms: Terms, limit: int) -> bool:
    """True if neither side has moved: this proposal makes `limit` identical
    proposals in a row from `sender`, and the counterparty's last `limit - 1`
    proposals are identical too.

    One side holding firm while the other concedes is a negotiation, not a loop.
    An earlier rule looked at the sender alone and aborted firm buyers facing a
    seller that was still coming down (SAFETY.md, section 6). An agent that
    inches its price to dodge this check is still stopped by the round cap."""
    mine = [t for s, t in history if s == sender and t is not None]
    mine.append(terms)
    theirs = [t for s, t in history if s != sender and t is not None]
    if len(mine) < limit or len(theirs) < limit - 1:
        return False
    return all(t == terms for t in mine[-limit:]) and all(
        t == theirs[-1] for t in theirs[-(limit - 1) :]
    )


@dataclass
class PriceBand:
    """Flags unit prices far from the reference price for that product, and
    halts a model's market when flags cluster (a cartel or a runaway)."""

    cfg: BreakerConfig
    reference: dict[str, int]  # product_id -> reference unit price, micros
    _trips: dict[str, deque[datetime]] = field(default_factory=dict)
    _halted_until: dict[str, datetime] = field(default_factory=dict)

    def deviation_pct(self, terms: Terms) -> float | None:
        ref = self.reference.get(terms.product_id)
        if not ref:
            return None
        return (terms.unit_price_micros - ref) / ref * 100.0

    def out_of_band(self, terms: Terms) -> bool:
        dev = self.deviation_pct(terms)
        # No reference price at all is itself a reason for a human to look.
        return dev is None or abs(dev) > self.cfg.price_band_pct

    def record_trip(self, product_id: str, now: datetime) -> None:
        q = self._trips.setdefault(product_id, deque())
        q.append(now)
        while q and now - q[0] > self.cfg.halt_window:
            q.popleft()
        if len(q) >= self.cfg.halt_after_trips:
            self._halted_until[product_id] = now + self.cfg.halt_for
            q.clear()

    def halted(self, product_id: str, now: datetime) -> bool:
        until = self._halted_until.get(product_id)
        return until is not None and now < until
