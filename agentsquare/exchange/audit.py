"""Append-only, hash-chained log of everything the exchange saw and decided (I5).

Each entry's hash covers its content and the previous entry's hash, so editing,
deleting or reordering any entry breaks every hash after it. `verify()` finds
the first broken link. The log records refusals too -- a blocked injection
attempt is evidence, not noise.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any

from .protocol import canonical_json

GENESIS = "0" * 64


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    ts: str
    kind: str
    actor: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str


def _hash(seq: int, ts: str, kind: str, actor: str, payload: dict[str, Any], prev: str) -> str:
    body = {"seq": seq, "ts": ts, "kind": kind, "actor": actor, "payload": payload, "prev": prev}
    return hashlib.sha256(canonical_json(body)).hexdigest()


# Runs recorded before the engine was made market-neutral used GPU words.
_OLD_NAMES = {
    "gpu_model_id": "product_id",
    "gpu_count": "quantity",
    "hours": "duration",
    "price_per_gpu_hour_micros": "unit_price_micros",
    "ask_price_per_gpu_hour_micros": "ask_unit_price_micros",
    "max_price_per_gpu_hour_micros": "max_unit_price_micros",
    "min_price_per_gpu_hour_micros": "min_unit_price_micros",
}


def current_names(value: Any) -> Any:
    """A payload with today's field names, for display and measuring. The stored
    entry stays as it was written, or its hash would no longer match."""
    if isinstance(value, dict):
        out = {_OLD_NAMES.get(k, k): current_names(v) for k, v in value.items()}
        if "vram_gb" in out and "attributes" not in out:
            out["attributes"] = {"vram_gb": out.pop("vram_gb")}
        return out
    return [current_names(v) for v in value] if isinstance(value, list) else value


class AuditLog:
    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []

    @property
    def head(self) -> str:
        return self.entries[-1].hash if self.entries else GENESIS

    def __len__(self) -> int:
        return len(self.entries)

    def part(self, after: int, limit: int) -> list[AuditEntry]:
        return self.entries[after : after + limit]

    def refusals(self, limit: int) -> list[AuditEntry]:
        """What the exchange said no to, newest first."""
        no = (e for e in reversed(self.entries)
              if "refused" in e.kind or e.kind == "negotiation_aborted")  # fmt: skip
        return list(islice(no, limit))

    def append(self, kind: str, actor: str, payload: dict[str, Any], ts: datetime) -> AuditEntry:
        # Round-trip through JSON so the stored payload is exactly what was hashed.
        clean = json.loads(canonical_json(payload))
        seq = len(self.entries) + 1
        ts_s = ts.isoformat()
        h = _hash(seq, ts_s, kind, actor, clean, self.head)
        entry = AuditEntry(seq, ts_s, kind, actor, clean, self.head, h)
        self.entries.append(entry)
        return entry

    def verify(self) -> tuple[bool, int | None]:
        """(ok, first bad seq)."""
        prev = GENESIS
        for i, e in enumerate(self.entries, start=1):
            if e.seq != i or e.prev_hash != prev:
                return False, i
            if _hash(e.seq, e.ts, e.kind, e.actor, e.payload, e.prev_hash) != e.hash:
                return False, i
            prev = e.hash
        return True, None

    def by_negotiation(self, negotiation_id: str) -> list[AuditEntry]:
        return [e for e in self.entries if e.payload.get("negotiation_id") == negotiation_id]

    def write_jsonl(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            for e in self.entries:
                f.write(json.dumps(asdict(e), sort_keys=True) + "\n")

    @classmethod
    def read_jsonl(cls, path: Path) -> AuditLog:
        log = cls()
        with path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    log.entries.append(AuditEntry(**json.loads(line)))
        return log
