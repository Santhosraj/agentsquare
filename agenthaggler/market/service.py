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
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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


class JournalError(RuntimeError):
    """The journal does not replay to the state it recorded."""


class MarketService:
    def __init__(
        self, db: Path | str, config: MarketConfig, now: Callable[[], datetime] | None = None
    ) -> None:
        self.lock = threading.RLock()
        self.intake = RateLimiter(BreakerConfig())
        self.wall = now or (lambda: datetime.now(UTC))
        self.db = sqlite3.connect(str(db), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS journal ("
            "seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, "
            "body TEXT NOT NULL, head TEXT NOT NULL)"
        )
        self._rebuild()
        if self.config != config:
            self.run("configure", config.model_dump(mode="json"))

    def close(self) -> None:
        with self.lock:
            self.db.close()

    # ---------------------------------------------------------------- journal

    def _rebuild(self) -> None:
        self.config: MarketConfig | None = None
        self.stock: dict[str, StockCfg] = {}  # added while running
        self._now = datetime.min.replace(tzinfo=UTC)
        self.version = 0  # goes up with every command, so readers can wait for change
        self.exchange = Exchange(Catalog(), clock=lambda: self._now, operator_arbitration=True)
        rows = self.db.execute("SELECT seq, ts, kind, body, head FROM journal ORDER BY seq")
        for seq, ts, kind, body, head in rows:
            self._now = datetime.fromisoformat(ts)
            self._apply(kind, json.loads(body))
            if self.exchange.audit.head != head:
                raise JournalError(
                    f"journal entry {seq} ({kind}) does not replay to the recorded audit hash. "
                    "The database was changed outside AgentHaggler, or this version of AgentHaggler "
                    "decides differently from the one that wrote it."
                )
            self.version = seq

    def run(self, kind: str, body: dict[str, Any]) -> Result:
        """Apply one command and make it durable before returning."""
        with self.lock:
            # Never step back, even if the wall clock does.
            self._now = max(self._now, self.wall())
            try:
                result = self._apply(kind, body)
                self.db.execute(
                    "INSERT INTO journal (ts, kind, body, head) VALUES (?, ?, ?, ?)",
                    (self._now.isoformat(), kind, json.dumps(body), self.exchange.audit.head),
                )
            except Exception:
                # Memory may be ahead of the disk. The disk is the truth.
                self._rebuild()
                raise
            self.version += 1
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
