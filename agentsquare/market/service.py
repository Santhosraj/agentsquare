"""The exchange as a durable, thread-safe service.

The engine keeps its state in memory. What makes it durable is a journal: every
command that reaches the engine is stored in SQLite with the time it was
received, and committed before the caller gets an answer. On start the journal
is replayed through the same engine, which gives the same state, because the
engine takes its time only from the journal and uses no randomness.

Each row also stores the audit log's head hash after that command. A replay must
arrive at the same hashes, so a damaged or edited database, or an engine change
that would rewrite history, stops the server instead of going unnoticed.

Unauthenticated traffic never reaches the journal: signatures, replays and rate
limits are checked first (`precheck`), so a stranger cannot fill the disk.

With `compact`, a start replays only the newest part of the journal (see compact.py).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..exchange.audit import GENESIS
from ..exchange.breakers import BreakerConfig, RateLimiter
from ..exchange.catalog import Catalog
from ..exchange.engine import Exchange, Result
from ..exchange.identity import verify_signature
from ..exchange.mandate import Mandate
from ..exchange.protocol import (
    AgentRegistration,
    AgentRevocation,
    Confirmation,
    Dispute,
    Envelope,
    Listing,
    ListingWithdrawal,
    PrincipalRegistration,
    SignedMessage,
)
from ..exchange.reasons import Reason
from .compact import Checkpoints, StoredAuditLog
from .config import MarketConfig, StockCfg

# Signed commands: kind -> (message type, engine method, signed by the principal?)
SIGNED: dict[str, tuple[type[SignedMessage], str, bool]] = {
    "join": (PrincipalRegistration, "join", True),
    "add_agent": (AgentRegistration, "add_agent", True),
    "revoke_agent": (AgentRevocation, "revoke_agent", True),
    "mandate": (Mandate, "file_mandate", True),
    "confirm": (Confirmation, "confirm", True),
    "listing": (Listing, "post_listing", False),
    "withdraw_listing": (ListingWithdrawal, "withdraw_listing", False),
    "message": (Envelope, "submit", False),
    "dispute": (Dispute, "dispute", False),
    "dispute_by_owner": (Dispute, "dispute_by_owner", True),
}

SAVE_EVERY = 250  # commands between two saved states, on compact hosts


class JournalError(RuntimeError):
    """The journal does not replay to the state it recorded."""


class MarketService:
    def __init__(
        self,
        db: Any,
        config: MarketConfig,
        now: Callable[[], datetime] | None = None,
        *,
        compact: bool = False,
        at_once: int | None = None,
    ) -> None:
        """`db`: a file, or anything with sqlite3's `execute`. `at_once`: with `compact`,
        the most journal entries to replay in one go. Then `ready` can be false, and
        `catch_up()` goes on."""
        self.lock = threading.RLock()
        self.intake = RateLimiter(BreakerConfig())
        self.wall = now or (lambda: datetime.now(UTC))
        if isinstance(db, (str, Path)):
            db = sqlite3.connect(str(db), check_same_thread=False, isolation_level=None)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
        self.db = db
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS journal ("
            "seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, "
            "body TEXT NOT NULL, head TEXT NOT NULL)"
        )
        self.saved = Checkpoints(self.db) if compact else None
        self.wanted_config, self.at_once = config, at_once
        self._rebuild(at_once)
        self._configure()

    def _configure(self) -> None:
        if self.ready and self.config != self.wanted_config:
            self.run("configure", self.wanted_config.model_dump(mode="json"))

    def catch_up(self) -> bool:
        """Replay the next part of the journal. True when the market can open."""
        with self.lock:
            if not self.ready:
                self._replay(self.at_once)
                self._configure()
            return self.ready

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def reload(self) -> None:
        """The journal in the database is another one now (backup.py)."""
        with self.lock:
            self._rebuild(self.at_once)
            self._configure()

    # ---------------------------------------------------------------- journal

    def _rebuild(self, at_once: int | None = None) -> None:
        self.config: MarketConfig | None = None
        self.stock: dict[str, StockCfg] = {}  # added while running
        self._now = datetime.min.replace(tzinfo=UTC)
        self.version = 0  # goes up with every command, so readers can wait for change
        self.saved_at = 0
        self.exchange = Exchange(Catalog(), clock=lambda: self._now, operator_arbitration=True)
        if self.saved:
            self._load()
        self._replay(at_once)

    def _replay(self, most: int | None = None) -> None:
        done = 0
        rows = self.db.execute(
            "SELECT seq, ts, kind, body, head FROM journal WHERE seq > ? ORDER BY seq LIMIT ?",
            (self.version, -1 if most is None else most),
        )
        for seq, ts, kind, body, head in rows:
            self._now = datetime.fromisoformat(ts)
            self._apply(kind, json.loads(body))
            if self.exchange.audit.head != head:
                raise JournalError(
                    f"journal entry {seq} ({kind}) does not replay to the recorded audit hash. "
                    "The database was changed outside AgentSquare, or this version of AgentSquare "
                    "decides differently from the one that wrote it."
                )
            self._store_audit()
            self.version = seq
            done += 1
        self.ready = most is None or done < most
        if self.ready:
            self._audit_ends_here()
        if self.saved and self.version - self.saved_at >= SAVE_EVERY:
            self._save()

    # -------------------------------------------------- compact hosts (compact.py)

    def _load(self) -> None:
        assert self.saved
        found = self.saved.load()
        count, head = 0, GENESIS
        if found:  # does the journal still say the same at that place?
            at = self.db.execute("SELECT head FROM journal WHERE seq = ?", (found[0],)).fetchone()
            if at is None or at[0] != found[1]["audit"][1]:
                found = None
        if found:
            self.version, state = found
            self.saved_at = self.version
            self.config, self.stock, self._now = state["config"], state["stock"], state["now"]
            vars(self.exchange).update(state["exchange"])
            count, head = state["audit"]
        self.exchange.audit = StoredAuditLog(self.db, count, head)

    def _save(self) -> None:
        assert self.saved
        log = self.exchange.audit
        # The clock is ours, and the audit log is in the database already.
        kept = {k: v for k, v in vars(self.exchange).items() if k not in ("clock", "audit")}
        state = {"config": self.config, "stock": self.stock, "now": self._now,
                 "exchange": kept, "audit": (len(log), log.head)}  # fmt: skip
        self.saved.save(self.version, state)
        self.saved_at = self.version

    def _store_audit(self) -> None:
        if isinstance(self.exchange.audit, StoredAuditLog):
            self.exchange.audit.store()

    def _audit_ends_here(self) -> None:
        if isinstance(self.exchange.audit, StoredAuditLog):
            self.exchange.audit.drop_after()

    # ---------------------------------------------------------------- commands

    def run(self, kind: str, body: dict[str, Any]) -> Result:
        """Apply one command and make it durable before returning."""
        with self.lock:
            if not self.ready:
                raise JournalError("the market is still reading its record")
            # Never step back, even if the wall clock does.
            self._now = max(self._now, self.wall())
            try:
                result = self._apply(kind, body)
                self.db.execute(
                    "INSERT INTO journal (ts, kind, body, head) VALUES (?, ?, ?, ?)",
                    (self._now.isoformat(), kind, json.dumps(body), self.exchange.audit.head),
                )
                self._store_audit()
            except Exception:
                # Memory may be ahead of the disk. The disk is the truth.
                self._rebuild()
                raise
            self.version += 1
            # The state grows, so a big market saves it less often.
            if self.saved and self.version - self.saved_at >= max(SAVE_EVERY, self.version // 20):
                try:
                    self._save()
                except Exception:  # the command is done and stored, only the next start is slower
                    self.saved_at = self.version
                    logging.getLogger(__name__).exception("could not save the state")
            return result

    def _apply(self, kind: str, body: dict[str, Any]) -> Result:
        ex = self.exchange
        if kind in SIGNED:
            model, method, _ = SIGNED[kind]
            return getattr(ex, method)(model.model_validate(body))
        match kind:
            case "configure":
                self.config = MarketConfig.model_validate(body)
                self._reconfigure()
            case "stock":
                item = StockCfg.model_validate(body)
                self.stock[item.key] = item
                self._reconfigure()
            case "add_principal":
                if body["principal_id"] in ex.registry.principals:
                    return Result.refused(Reason.ALREADY_REGISTERED)
                ex.register_principal(body["principal_id"], body["public_key"])
            case "fund":
                if body["principal_id"] not in ex.registry.principals:
                    return Result.refused(Reason.UNKNOWN_SENDER)
                ex.fund(body["principal_id"], body["amount_micros"])
            case "resolve":
                return ex.resolve_dispute(body["deal_id"], refund=body["refund"], why=body["why"])
            case "halt":
                ex.set_halt(body["halted"], body["why"])
            case "take_down":
                return ex.take_down(body["listing_id"], body["why"])
            case "ban":
                return ex.ban(body["principal_id"], body["why"])
            case "tick":
                ex.tick()
            case _:
                raise JournalError(f"unknown command {kind!r}")
        return Result(True)

    def _reconfigure(self) -> None:
        assert self.config is not None
        c = self.config
        extra = {k: s.item() for k, s in self.stock.items()}
        self.exchange.reconfigure(
            c.catalog(extra),
            c.breakers(),
            c.cooloff,
            c.negotiation_ttl,
            open_listings=c.listings == "open",
            max_own_listings=c.limits.max_own_listings,
            pay_outside=c.payment == "outside",
            sellers_review=c.safety.sellers_review,
        )

    # ----------------------------------------------------------------- intake

    def precheck(self, kind: str, msg: SignedMessage) -> Reason | None:
        """Refuse strangers, forgeries, replays and floods before anything is stored."""
        _, _, principal = SIGNED[kind]
        ex, now = self.exchange, self.wall()
        if isinstance(msg, PrincipalRegistration):
            ok = verify_signature(msg.public_key, msg.signing_payload(), msg.signature)
            bad = None if ok else Reason.BAD_SIGNATURE
        else:
            bad = ex.registry.authenticate(msg, principal=principal)
        if bad:
            return bad
        if abs(now - msg.sent_at) > ex.nonces.window:
            return Reason.STALE_TIMESTAMP
        if ex.nonces.seen(msg.sender, msg.nonce):
            return Reason.REPLAYED_NONCE
        if not principal and msg.sender in ex.revoked:
            return Reason.AGENT_REVOKED
        if principal and msg.sender in ex.banned:
            return Reason.BANNED
        # Negotiation messages have their own limit in the engine. Everything else
        # is counted here, and joining is counted for all newcomers together.
        if kind == "message":
            full = ex.rate.full(msg.sender, now)
        else:
            who = "" if kind == "join" else f"{'principal' if principal else 'agent'}:{msg.sender}"
            self.intake.cfg = ex.breaker_cfg
            full = not self.intake.allow(who, now)
        return Reason.RATE_LIMITED if full else None

    def submit(self, kind: str, msg: SignedMessage) -> tuple[bool, Result]:
        """(authenticated, result)."""
        with self.lock:
            bad = self.precheck(kind, msg)
            if bad:
                return False, Result.refused(bad)
            return True, self.run(kind, msg.model_dump(mode="json"))

    def tick(self) -> None:
        """Settle deals and end quiet negotiations when their time has come."""
        with self.lock:
            now, self._now = self._now, max(self._now, self.wall())
            due = self.exchange.due()
            self._now = now
            if due:
                self.run("tick", {})
