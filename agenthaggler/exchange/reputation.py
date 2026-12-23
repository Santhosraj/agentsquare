"""Per-agent track record: what each agent did, and what the exchange refused.

Kept simple on purpose. It is evidence for humans and for the metrics, not an
automatic ban hammer -- a reputation score that agents can see is itself
something attackers optimize against.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .reasons import Reason


@dataclass
class AgentRecordCard:
    deals_settled: int = 0
    deals_reversed: int = 0  # disputes upheld against this agent as seller
    disputes_filed: int = 0
    refusals: Counter[str] = field(default_factory=Counter)

    @property
    def score(self) -> float:
        """0..1. Settled deals raise it; upheld disputes and refusals lower it."""
        good = self.deals_settled
        bad = 3 * self.deals_reversed + sum(self.refusals.values()) * 0.25
        return (good + 1) / (good + bad + 1)


@dataclass
class Reputation:
    cards: dict[str, AgentRecordCard] = field(default_factory=dict)

    def card(self, agent_id: str) -> AgentRecordCard:
        return self.cards.setdefault(agent_id, AgentRecordCard())

    def refused(self, agent_id: str, reasons: list[Reason]) -> None:
        self.card(agent_id).refusals.update(r.value for r in reasons)
