"""An owner's private record of how their agents decided.

For each move: what the agent was told, what it was thinking, what it did, and
what the exchange answered. The market never gets this. An agent's reasoning
says what its owner is really after, and that is worth money to the other side.
So it is written only to the owner's own disk, and `agenthaggler watch` shows it.

One JSON-lines file per agent and negotiation. The buyer chooses a negotiation's
id, so ids are hashed before they become part of a file name.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..agents.base import Move, NegotiationView
from ..agents.llm import sanitize_untrusted
from ..exchange.catalog import MarketSpec
from ..exchange.protocol import MsgType


def _now() -> str:
    return datetime.now(UTC).isoformat()


def story_key(url: str, negotiation_id: str) -> str:
    return hashlib.sha256(f"{url.rstrip('/')}|{negotiation_id}".encode()).hexdigest()[:20]


def heard(raw: dict[str, Any] | None, me: str) -> dict[str, Any] | None:
    """The other side's latest message, exactly as they wrote it."""
    if raw is None or raw["sender"] == me:
        return None
    return {"type": raw["type"], "terms": raw["terms"], "note": raw["note"]}


@dataclass
class Trace:
    folder: Path

    def _file(self, url: str, neg_id: str, agent: str) -> Path:
        # Agent ids may hold characters that Windows does not allow in file names.
        who = hashlib.sha256(agent.encode()).hexdigest()[:8]
        return self.folder / f"{story_key(url, neg_id)}.{who}.jsonl"

    def _write(self, path: Path, *rows: dict[str, Any]) -> None:
        """Losing a trace must never lose a deal, so a full disk is only reported."""
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(r) + "\n" for r in rows))
        except OSError as exc:
            print(f"could not record the agent's reasoning: {exc}", file=sys.stderr)

    def move(
        self,
        url: str,
        view: NegotiationView,
        backend: str,
        said: dict[str, Any] | None,
        move: Move | None,
        result: dict[str, Any] | None,
        *,
        owner: str = "",
        hidden: bool = False,
        cleaned: bool = False,
        error: str = "",
    ) -> None:
        path, rows = self._file(url, view.negotiation_id, view.me), []
        if not path.exists():
            lst, b = view.listing, view.brief
            rows.append(
                {
                    "kind": "start",
                    "at": _now(),
                    "url": url.rstrip("/"),
                    "negotiation_id": view.negotiation_id,
                    "agent": view.me,
                    "owner": owner,
                    "role": view.role.value,
                    "with": view.counterparty,
                    "backend": backend,
                    "product": lst.product_id,
                    "ask": lst.ask_unit_price_micros,
                    "description": lst.description,
                    "aim": b.target_price_micros,
                    "quantity": b.quantity,
                    "duration": b.duration,
                    "market": asdict(view.market),
                }
            )
        shown = None
        if said and said["note"]:
            # What the model read, when that is not what the other side wrote.
            read = "" if hidden else sanitize_untrusted(said["note"]) if cleaned else said["note"]
            shown = None if read == said["note"] else read
        did = None
        if move is not None:
            st = view.standing
            price, quantity, duration = move.unit_price_micros, move.quantity, move.duration
            if move.type is MsgType.ACCEPT and st and st.terms:
                price, quantity = st.terms.unit_price_micros, st.terms.quantity
                duration = st.terms.duration
            did = {
                "type": move.type.value,
                "price": price,
                "quantity": quantity or view.brief.quantity,
                "duration": duration or view.brief.duration,
                "note": move.note,
            }
        rows.append(
            {
                "kind": "move",
                "at": _now(),
                "agent": view.me,
                "heard": said,
                "shown": shown,
                "thinking": move.thinking if move else "",
                "did": did,
                "result": result,
                "error": error,
            }
        )
        self._write(path, *rows)

    def end(
        self,
        url: str,
        neg_id: str,
        agent: str,
        status: str,
        reason: str = "",
        deal: dict[str, Any] | None = None,
        said: dict[str, Any] | None = None,
    ) -> None:
        path = self._file(url, neg_id, agent)
        if path.exists():
            self._write(path, {"kind": "end", "at": _now(), "agent": agent, "heard": said,
                               "status": status, "reason": reason, "deal": deal})  # fmt: skip

    def owner(self, url: str, deal: dict[str, Any], owner: str, approve: bool) -> None:
        """The person's own answer, next to what their agent did."""
        path = self._file(url, deal["negotiation_id"], deal["buyer"])
        if path.exists():
            self._write(path, {"kind": "owner", "at": _now(), "agent": owner, "approve": approve})

    # -------------------------------------------------------------- reading

    def stories(self) -> list[Story]:
        """Newest first. When both agents are yours, their two files make one story."""
        found: dict[str, list[list[dict[str, Any]]]] = {}
        for path in self.folder.glob("*.jsonl"):
            rows = _read(path)
            if rows and rows[0].get("kind") == "start":
                found.setdefault(path.name.split(".")[0], []).append(rows)
        out = [Story(key, files) for key, files in found.items()]
        return sorted(out, key=lambda s: s.last_at, reverse=True)

    def story(self, key: str) -> Story | None:
        return next((s for s in self.stories() if s.key == key), None)

    def aim(self, url: str, neg_id: str, agent: str) -> int | None:
        rows = _read(self._file(url, neg_id, agent))
        return rows[0]["aim"] if rows else None


def _read(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            break  # still being written
    return out


class Story:
    """One negotiation as its owner may see it."""

    def __init__(self, key: str, files: list[list[dict[str, Any]]]) -> None:
        self.key = key
        self.sides = sorted((f[0] for f in files), key=lambda s: s["role"])  # buyer first
        self.start = self.sides[0]
        self.spec = MarketSpec(**self.start["market"])
        self.mine = {s["agent"] for s in self.sides}
        rows = sorted((r for f in files for r in f[1:]), key=lambda r: r["at"])
        self.ends = [r for r in rows if r["kind"] == "end"]
        self.last_at = rows[-1]["at"] if rows else self.start["at"]
        both = len(self.sides) > 1
        # With both sides here, each message already appears as its sender's move,
        # and two endings are the same ending.
        self.events = []
        for r in rows:
            if r["kind"] == "end" and r is not self.ends[0]:
                continue
            self.events.append({**r, "heard": None} if both and "heard" in r else r)

    @property
    def end(self) -> dict[str, Any] | None:
        return self.ends[0] if self.ends else None

    @property
    def deal(self) -> dict[str, Any] | None:
        # The buyer's copy also says why the deal waits for its owner.
        deals = [e["deal"] for e in self.ends if e["deal"]]
        return next(
            (d for d in deals if "reference_price_micros" in d), deals[0] if deals else None
        )

    @property
    def owner(self) -> dict[str, Any] | None:
        return next((e for e in reversed(self.events) if e["kind"] == "owner"), None)
