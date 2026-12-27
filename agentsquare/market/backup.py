"""A copy of a market, and a market from a copy.

The copy is a normal market database: `agentsquare market serve --db FILE` opens it. It
is made in parts, so a small host never has to hold a big market in one answer. The
journal goes last, because everything else only refers to it.

To put a copy in place, its rows wait in tables of their own until all have arrived.
Then they replace the old ones in one step, and the journal is replayed, which checks
every entry against its hash. A backup is made in the same way, into a new file. So a
backup that was made is also one that can be read.

The audit log and the saved state are left out: both follow from the journal.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .compact import code_mark
from .config import MarketConfig
from .notes import Notes
from .photos import Album
from .samples import OWNER, Samples
from .service import JournalError, MarketService
from .talk import Talk
from .wanted import Board

if TYPE_CHECKING:
    import httpx  # only the operator's computer has it, and a Cloudflare Worker does not

# Table: (its key, its other columns, rows in one part)
TABLES: dict[str, tuple[str, tuple[str, ...], int]] = {
    "notes": ("rowid", ("deal_id", "kind", "author", "text", "at"), 500),
    "talk": ("n", ("negotiation_id", "author", "text", "at"), 500),
    "wanted": ("rowid", ("id", "agent", "product_id", "text", "pays", "at"), 500),
    "answers": ("rowid", ("wanted_id", "listing_id"), 500),
    "samples": ("rowid", ("id", "key", "listing_id"), 500),
    "photos": ("rowid", ("id", "listing_id", "owner", "at", "data"), 4),
    "journal": ("seq", ("ts", "kind", "body", "head"), 300),
}
WAITS = (1, 3, 10, 20)  # seconds between tries
SEND = 1_500_000  # characters in one request, unless a single row is bigger


class BackupError(RuntimeError):
    pass


class Vault:
    """The rows of one market, going out or coming in. Its tables must exist."""

    def __init__(self, service: MarketService) -> None:
        self.service, self.db = service, service.db

    def about(self) -> dict[str, Any]:
        with self.service.lock:
            assert self.service.config is not None
            return {
                "code": code_mark(),
                "entries": self.service.version,
                "head": self.service.exchange.audit.head,
                "config": self.service.config.model_dump(mode="json"),
            }

    def rows(self, table: str, after: int = 0) -> list[list[Any]]:
        """The next part, or nothing at the end. Each row starts with its key."""
        key, columns, most = TABLES[table]
        with self.service.lock:
            found = self.db.execute(
                f"SELECT {key}, {', '.join(columns)} FROM {table} WHERE {key} > ? "
                f"ORDER BY {key} LIMIT ?",
                (after, most),
            )
            rows = [list(r) for r in found]
        if table == "photos":
            for r in rows:
                r[-1] = base64.b64encode(r[-1]).decode()
        return rows

    def _must_be_unused(self) -> None:
        if set(self.service.exchange.registry.principals) - {OWNER}:
            raise BackupError("this market is in use: people have joined it")

    def put(self, table: str, rows: list[list[Any]], *, first: bool) -> None:
        """Keep these for `finish`."""
        _, columns, _ = TABLES[table]
        with self.service.lock:
            if first:
                self._must_be_unused()
                self.db.execute(f"DROP TABLE IF EXISTS new_{table}")
                self.db.execute(
                    f"CREATE TABLE new_{table} (k INTEGER PRIMARY KEY, {', '.join(columns)})"
                )
            marks = ",".join("?" * (len(columns) + 1))
            for r in rows:
                if len(r) != len(columns) + 1:
                    raise BackupError(f"a row of {table} has the wrong length")
                if table == "photos":
                    r = [*r[:-1], base64.b64decode(r[-1])]
                self.db.execute(f"INSERT OR REPLACE INTO new_{table} VALUES ({marks})", r)

    def finish(self, code: str, entries: int, head: str) -> None:
        """Replace everything in this market with what was put. `head`: the hash at the
        last entry."""
        s = self.service
        with s.lock:
            if code != code_mark():
                raise BackupError("the copy and the market are of different AgentSquare versions")
            here = {
                n for (n,) in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            at = self.db.execute("SELECT head FROM journal WHERE seq=?", (entries,)).fetchone()
            if "new_journal" not in here and at and at[0] == head:
                return  # it is done, and only the answer got lost
            self._must_be_unused()
            missing = [t for t in TABLES if f"new_{t}" not in here]
            if missing:
                raise BackupError(f"these parts never arrived: {', '.join(missing)}")
            count, last = self.db.execute("SELECT count(*), max(k) FROM new_journal").fetchone()
            end = self.db.execute("SELECT head FROM new_journal WHERE k=?", (entries,)).fetchone()
            if not entries or (count, last) != (entries, entries) or end[0] != head:
                raise BackupError(f"the journal has {count} of {entries} entries, or others")
            own = isinstance(self.db, sqlite3.Connection)  # elsewhere the host does this
            if own:
                self.db.execute("BEGIN")
            for t, (key, columns, _) in TABLES.items():
                names = ", ".join(columns)
                self.db.execute(f"DELETE FROM {t}")
                self.db.execute(f"INSERT INTO {t} ({key}, {names}) SELECT k, {names} FROM new_{t}")
                self.db.execute(f"DROP TABLE new_{t}")
            for t in here & {"audit", "checkpoint"}:
                self.db.execute(f"DELETE FROM {t}")
            if own:
                self.db.execute("COMMIT")
            try:
                s.reload()
            except Exception as exc:
                for t in TABLES:
                    self.db.execute(f"DELETE FROM {t}")
                for t in here & {"audit", "checkpoint"}:
                    self.db.execute(f"DELETE FROM {t}")
                s.reload()
                raise BackupError(
                    f"the copy is damaged, so the market is empty now: {exc}"
                ) from exc


# ------------------------------------------------------------ the operator's computer


def _open(file: Path, config: MarketConfig) -> Vault:
    service = MarketService(file, config, compact=False)  # replays, and so checks, all of it
    notes, album, talk = Notes(service), Album(service), Talk(service)
    Board(service)
    Samples(service, notes, album, talk)  # only for its table: nobody tends them here
    return Vault(service)


class Remote:
    """A running market, with its operator's token."""

    def __init__(self, url: str, token: str, http: httpx.Client | None = None) -> None:
        import httpx

        self.lost = httpx.TransportError
        self.url = f"{url.rstrip('/')}/v1/operator"
        self.http = http or httpx.Client(timeout=60)
        self.headers = {"Authorization": f"Bearer {token}"}

    def call(self, method: str, path: str, **kw: Any) -> Any:
        """Every request here can be repeated safely, so a short outage is no problem."""
        for wait in (*WAITS, None):
            try:
                r = self.http.request(method, self.url + path, headers=self.headers, **kw)
            except self.lost as exc:
                if wait is None:
                    raise BackupError(f"cannot reach the market: {exc}") from None
            else:
                # A new address at Cloudflare says 404 now and then for its first minutes,
                # with a web page. The market itself always answers in JSON.
                ours = "json" in r.headers.get("content-type", "")
                if (r.status_code < 500 and (ours or r.status_code != 404)) or wait is None:
                    break
            time.sleep(wait)
        if r.status_code == 401:
            raise BackupError("the market does not accept this operator token")
        if r.status_code == 404 and not ours:
            raise BackupError(f"there is no market at {self.url.removesuffix('/v1/operator')}")
        if r.status_code == 404:
            raise BackupError("this market is too old for backups: update it first")
        if r.is_error:
            try:
                said = r.json()["detail"]
            except (ValueError, KeyError, TypeError):
                said = r.text[:300]
            raise BackupError(f"HTTP {r.status_code}: {said}")
        return r.json()

    def rows(self, table: str) -> Iterator[list[list[Any]]]:
        after = 0
        while part := self.call("GET", f"/backup/{table}?after={after}"):
            yield part
            after = part[-1][0]


def fetch(market: Remote, file: Path, say: Callable[[str], None] = lambda _: None) -> dict:
    """Write a copy of a running market to `file`, which must not exist yet."""
    about = market.call("GET", "/backup")
    if about["code"] != code_mark():
        raise BackupError(
            "the market runs another version of AgentSquare than this computer, so the copy "
            "could not be checked. Use the same version."
        )
    file.parent.mkdir(parents=True, exist_ok=True)
    # Contact details are in it, so it is for its owner's eyes from the start.
    os.close(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    counts: dict[str, int] = {}
    try:
        vault = _open(file, MarketConfig.model_validate(about["config"]))
        with closing(vault.service):
            head = ""
            for table in TABLES:
                vault.put(table, [], first=True)
                counts[table] = 0
                for part in market.rows(table):
                    vault.put(table, part, first=False)
                    counts[table] += len(part)
                    head = part[-1][-1]  # the journal is last, and its hash too
                say(f"{table}: {counts[table]}")
            # People may have traded meanwhile: the journal can be longer than it was.
            if counts["journal"] < about["entries"]:
                raise BackupError("the market's journal is shorter than it said")
            vault.finish(about["code"], counts["journal"], head)
            now = vault.about()
            vault.db.execute("VACUUM")
            vault.db.execute("PRAGMA journal_mode=DELETE")  # one file, nothing beside it
    except BaseException:
        for f in (file, *(file.with_name(file.name + x) for x in ("-wal", "-shm", "-journal"))):
            f.unlink(missing_ok=True)
        raise
    return {"entries": now["entries"], "head": now["head"], "photos": counts["photos"]}


def send(market: Remote, file: Path, say: Callable[[str], None] = lambda _: None) -> dict:
    """Fill a running market that nobody has joined yet with the copy in `file`."""
    about = market.call("GET", "/backup")
    if about["code"] != code_mark():
        raise BackupError("the market runs another version of AgentSquare than this computer")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        copy = Path(tmp) / "copy.db"
        try:
            # Reads a file that is in use, too, and never writes to it.
            with (
                closing(sqlite3.connect(f"{file.resolve().as_uri()}?mode=ro", uri=True)) as src,
                closing(sqlite3.connect(copy)) as dst,
            ):
                src.backup(dst)
                row = dst.execute(
                    "SELECT body FROM journal WHERE kind='configure' ORDER BY seq DESC LIMIT 1"
                ).fetchone()
            if row is None:
                raise BackupError(f"{file} is an empty market")
            vault = _open(copy, MarketConfig.model_validate_json(row[0]))
        except (sqlite3.Error, JournalError) as exc:
            raise BackupError(f"{file} is not a copy that can be used: {exc}") from None
        with closing(vault.service):
            mine = vault.about()
            for table in TABLES:
                first, after, sent = True, 0, 0
                while part := vault.rows(table, after):
                    after = part[-1][0]
                    for some in _pieces(part):
                        market.call(
                            "POST", f"/restore/{table}", json={"rows": some, "first": first}
                        )
                        first = False
                    sent += len(part)
                if first:
                    market.call("POST", f"/restore/{table}", json={"rows": [], "first": True})
                say(f"{table}: {sent}")
        body = {"code": mine["code"], "entries": mine["entries"], "head": mine["head"]}
        market.call("POST", "/restore", json=body)
    for _ in range(60):  # a small host reads a long journal in several goes
        there = market.call("GET", "/backup")
        if there["entries"] >= mine["entries"]:
            return mine
        time.sleep(1)
    raise BackupError("the market has not finished reading the copy. Look at it in a minute.")


def _pieces(rows: list[list[Any]]) -> Iterator[list[list[Any]]]:
    piece: list[list[Any]] = []
    size = 0
    for r in rows:
        n = len(json.dumps(r))
        if piece and size + n > SEND:
            yield piece
            piece, size = [], 0
        piece.append(r)
        size += n
    if piece:
        yield piece
