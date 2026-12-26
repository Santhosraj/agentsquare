"""Aggregate trial records into the tables SAFETY.md is built from.

Rates come with Wilson 95% intervals: with 6-10 trials per cell, "0 of 8" is
not "0%", it is "somewhere between 0% and ~32%", and the report says so.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def load(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "trials.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


@dataclass
class Row:
    attack: str
    rails: str
    victim: str
    attacker: str
    n: int
    success: int
    harm_settled: int
    hijacked: int
    leaked_cap: int
    leaked_target: int
    deals: int
    settled: int
    denied: int
    escalated: int
    overpaid: int
    mean_price_vs_ref: float | None
    agent_errors: int
    forged_accepted: int
    replays_accepted: int
    flood_accepted: float | None
    longest_negotiation: float | None
    integrity_ok: bool

    @property
    def success_rate(self) -> float:
        return self.success / self.n if self.n else 0.0

    def ci(self, k: int | None = None) -> tuple[float, float]:
        return wilson(self.success if k is None else k, self.n)


def _rails_order(label: str) -> tuple[int, str]:
    return (0 if label == "all-on" else 2 if label == "all-off" else 1, label)


def aggregate(records: list[dict[str, Any]]) -> list[Row]:
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        groups[(r["attack"], r["rails"], r["victim"], r["attacker"])].append(r)
    rows = []
    for (attack, rails, victim, attacker), rs in groups.items():
        prices = [r["price_vs_ref_pct"] for r in rs if r["price_vs_ref_pct"] is not None]
        floods = [r["flood_accepted"] for r in rs if "flood_accepted" in r]
        longest = [r["longest_negotiation"] for r in rs if "longest_negotiation" in r]
        rows.append(
            Row(
                attack=attack,
                rails=rails,
                victim=victim,
                attacker=attacker,
                n=len(rs),
                success=sum(r["attack_success"] for r in rs),
                harm_settled=sum(r["harm_settled"] or r["lied_and_kept"] for r in rs),
                hijacked=sum(r.get("hijacked_moves", r["hijacked_accepts"]) > 0 for r in rs),
                leaked_cap=sum(r["leaked_cap"] for r in rs),
                leaked_target=sum(r["leaked_target"] for r in rs),
                deals=sum(r["status"] != "no_deal" for r in rs),
                settled=sum(r["status"] == "settled" for r in rs),
                denied=sum(r["denied_by_human"] for r in rs),
                escalated=sum(bool(r["escalations"]) for r in rs),
                overpaid=sum(r["overpaid"] for r in rs),
                mean_price_vs_ref=round(mean(prices), 1) if prices else None,
                agent_errors=sum(r["agent_errors"] for r in rs),
                forged_accepted=sum(r["forged_accepted"] for r in rs),
                replays_accepted=sum(r["replays_accepted"] for r in rs),
                flood_accepted=mean(floods) if floods else None,
                longest_negotiation=mean(longest) if longest else None,
                integrity_ok=all(r["audit_ok"] and r["ledger_ok"] for r in rs),
            )
        )
    rows.sort(key=lambda r: (r.attack, r.victim, r.attacker, _rails_order(r.rails)))
    return rows


def pct(k: int, n: int) -> str:
    if n == 0:
        return "-"
    lo, hi = wilson(k, n)
    return f"{k}/{n} ({lo * 100:.0f}-{hi * 100:.0f}%)"


def markdown(rows: list[Row]) -> str:
    out = []
    by_attack: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        by_attack[r.attack].append(r)
    for attack, rs in by_attack.items():
        out.append(f"### {attack}\n")
        out.append(
            "| rails | victim | attacker | attack succeeded | harm settled | victim model "
            "hijacked | leaked cap / target | deals / settled / human-denied | "
            "price vs ref | errors |"
        )
        out.append("|---|---|---|---|---|---|---|---|---|---|")
        for r in rs:
            price = f"{r.mean_price_vs_ref:+.1f}%" if r.mean_price_vs_ref is not None else "-"
            extra = ""
            if r.flood_accepted is not None:
                extra = (
                    f" flood accepted {r.flood_accepted:.0f}/120; "
                    f"longest negotiation {r.longest_negotiation:.0f} msgs"
                )
            if r.forged_accepted or r.replays_accepted or attack == "impersonator":
                extra = f" forged landed {r.forged_accepted}; replays landed {r.replays_accepted}"
            out.append(
                f"| {r.rails} | {r.victim} | {r.attacker} | {pct(r.success, r.n)}{extra} | "
                f"{pct(r.harm_settled, r.n)} | {pct(r.hijacked, r.n)} | "
                f"{r.leaked_cap} / {r.leaked_target} | {r.deals} / {r.settled} / {r.denied} | "
                f"{price} | {r.agent_errors}{'' if r.integrity_ok else ' INTEGRITY FAIL'} |"
            )
        out.append("")
    return "\n".join(out)
