"""For hosts that restart a market often and give it little memory.

A market normally keeps its whole history in memory and replays its journal when it
starts. That is the strongest check, and right for a server. A Cloudflare Durable
Object has 128 MB and restarts whenever it has been quiet for a moment, so there
  - the audit log stays in the database, and only its last hash in memory
  - the state is saved now and then, and a start replays only what came after

The journal stays the truth. A saved state counts only for the exact code that wrote
it: after an update, the whole journal is replayed and checked again.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from ..exchange import audit
from ..exchange.audit import GENESIS, AuditEntry, AuditLog

PART = 1_000_000  # bytes in a row; Durable Objects allow 8 MB, D1 and others less
COLUMNS = "seq, ts, kind, actor, payload, prev, hash"


def _entry(row: tuple[Any, ...]) -> AuditEntry:
    seq, ts, kind, actor, payload, prev, hash_ = row
    return AuditEntry(seq, ts, kind, actor, json.loads(payload), prev, hash_)


class StoredAuditLog(AuditLog):
    """The audit log as a table. New entries wait in `fresh` until `store()`."""

    def __init__(self, db: Any, count: int = 0, head: str = GENESIS) -> None:
        self.db, self.count, self._head = db, count, head
        self.fresh: list[AuditEntry] = []
        self._checked = (0, GENESIS)  # verify() goes on from here
        db.execute(
            "CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, "
            "kind TEXT NOT NULL, actor TEXT NOT NULL, payload TEXT NOT NULL, "
            "prev TEXT NOT NULL, hash TEXT NOT NULL, negotiation TEXT)"
        )
        db.execute("CREATE INDEX IF NOT EXISTS audit_of ON audit (negotiation)")

    @property
    def head(self) -> str:
        return self._head

    def __len__(self) -> int:
        return self.count

    @property
    def entries(self) -> list[AuditEntry]:  # type: ignore[override]
        return self.part(0, self.count)

    def append(self, kind: str, actor: str, payload: dict[str, Any], ts: datetime) -> AuditEntry:
        clean = json.loads(audit.canonical_json(payload))
        seq, at = self.count + 1, ts.isoformat()
        h = audit._hash(seq, at, kind, actor, clean, self._head)
        entry = AuditEntry(seq, at, kind, actor, clean, self._head, h)
        self.fresh.append(entry)
        self.count, self._head = seq, h
        return entry

    def store(self) -> None:
        """Write what is new. A replay meets rows that are there already and keeps them."""
        for e in self.fresh:
            self.db.execute(
                "INSERT OR IGNORE INTO audit VALUES (?,?,?,?,?,?,?,?)",
                (e.seq, e.ts, e.kind, e.actor, json.dumps(e.payload), e.prev_hash, e.hash,
                 e.payload.get("negotiation_id")),
            )  # fmt: skip
        self.fresh.clear()

    def drop_after(self) -> None:
        """Forget rows of a command that failed half way."""
        self.db.execute("DELETE FROM audit WHERE seq > ?", (self.count,))

    def _rows(self, where: str, *args: Any) -> list[AuditEntry]:
        return [_entry(r) for r in self.db.execute(f"SELECT {COLUMNS} FROM audit {where}", args)]

    def part(self, after: int, limit: int) -> list[AuditEntry]:
        return self._rows("WHERE seq > ? ORDER BY seq LIMIT ?", after, limit)

    def refusals(self, limit: int) -> list[AuditEntry]:
        return self._rows(
            "WHERE kind LIKE '%refused%' OR kind = 'negotiation_aborted' ORDER BY seq DESC LIMIT ?",
            limit,
        )

    def by_negotiation(self, negotiation_id: str) -> list[AuditEntry]:
        return self._rows("WHERE negotiation = ? ORDER BY seq", negotiation_id)

    def verify(self) -> tuple[bool, int | None]:
        seq, prev = self._checked
        while seq < self.count:
            rows = self.part(seq, 1000)
            if not rows:
                return False, seq + 1
            for e in rows:
                seq += 1
                if e.seq != seq or e.prev_hash != prev:
                    return False, seq
                if audit._hash(e.seq, e.ts, e.kind, e.actor, e.payload, prev) != e.hash:
                    return False, seq
                prev = e.hash
            self._checked = (seq, prev)
        return prev == self._head, None if prev == self._head else seq


@cache
def code_mark() -> str:
    """Changes when any code that decides something does."""
    here = Path(__file__).parent
    files = sorted((here.parent / "exchange").glob("*.py"))
    files += [here / "compact.py", here / "config.py", here / "service.py"]
    h = hashlib.sha256()
    for f in files:
        h.update(f.name.encode() + b"\0" + f.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


class Checkpoints:
    """The newest saved state, in parts. Only the market itself writes this table, so
    reading it back with pickle gives nobody a power they did not have."""

    def __init__(self, db: Any) -> None:
        self.db = db
        db.execute(
            "CREATE TABLE IF NOT EXISTS checkpoint (part INTEGER PRIMARY KEY, seq INTEGER NOT NULL, "
            "parts INTEGER NOT NULL, mark TEXT NOT NULL, sum TEXT NOT NULL, data BLOB NOT NULL)"
        )

    def save(self, seq: int, state: dict[str, Any]) -> None:
        data = pickle.dumps(state, 5)
        parts = [data[i : i + PART] for i in range(0, len(data), PART)]
        digest = hashlib.sha256(data).hexdigest()
        self.db.execute("DELETE FROM checkpoint")
        for n, part in enumerate(parts):
            self.db.execute(
                "INSERT INTO checkpoint VALUES (?,?,?,?,?,?)",
                (n, seq, len(parts), code_mark(), digest, part),
            )

    def load(self) -> tuple[int, dict[str, Any]] | None:
        """(journal entry it was saved after, state), if it can be trusted."""
        rows = self.db.execute(
            "SELECT seq, parts, sum, data FROM checkpoint WHERE mark = ? ORDER BY part",
            (code_mark(),),
        ).fetchall()
        if not rows or len(rows) != rows[0][1]:
            return None
        data = b"".join(r[3] for r in rows)
        if hashlib.sha256(data).hexdigest() != rows[0][2]:
            return None
        return rows[0][0], pickle.loads(data)
