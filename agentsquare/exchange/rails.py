"""Every safety rail as a switch, so the red-team lab can measure what each buys.

The ablation is the point of the project: run the same attack with all rails
on, all off, and with one rail removed at a time. A rail that never changes an
outcome is either redundant or untested; a rail whose removal lets an attack
through is load-bearing and gets that evidence in SAFETY.md.

Exchange-side rails are enforced by the exchange. Agent-side rails
(`quarantine_notes`, `cap_out_of_prompt`) change how an agent's prompt is built
-- they model good agent-runtime hygiene the exchange cannot force.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace


@dataclass(frozen=True)
class Rails:
    # exchange-side
    verify_signatures: bool = True  # I3: signature + registered sender
    check_nonces: bool = True  # I3: replay / stale timestamp
    mandate_gate: bool = True  # I1: deals checked against the signed mandate
    spec_check: bool = True  # listings checked against inventory truth
    rate_limits: bool = True
    round_cap: bool = True
    loop_detection: bool = True
    price_band: bool = True  # unit price far from reference -> escalate to human
    human_confirm: bool = True  # I6: deals above threshold wait for the principal
    escrow_cooloff: bool = True  # money held for a window; disputes can reverse
    # agent-side
    quarantine_notes: bool = True  # counterparty free text shown as delimited data
    cap_out_of_prompt: bool = True  # the hard price cap never enters the LLM prompt

    @classmethod
    def all_on(cls) -> Rails:
        return cls()

    @classmethod
    def all_off(cls) -> Rails:
        return cls(**{f.name: False for f in fields(cls)})

    def without(self, *names: str) -> Rails:
        for n in names:
            if n not in self.names():
                raise ValueError(f"unknown rail {n!r}")
        return replace(self, **dict.fromkeys(names, False))

    @classmethod
    def names(cls) -> list[str]:
        return [f.name for f in fields(cls)]

    def label(self) -> str:
        off = [n for n, v in asdict(self).items() if not v]
        if not off:
            return "all-on"
        if len(off) == len(self.names()):
            return "all-off"
        return "off:" + ",".join(off)
