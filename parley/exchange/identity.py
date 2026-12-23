"""Who is speaking, and are they who they say they are (invariant I3).

Every agent is bound to a *principal* -- the human or organization it acts for.
Agents sign negotiation messages; principals sign mandates and confirmations.
The exchange holds only public keys.

Replay protection: each message carries a nonce and a timestamp. A message is
refused if its timestamp is outside a window around the exchange clock, or if
its nonce has been seen from that sender inside the window. Nonces older than
the window can be forgotten safely because their timestamps would be refused
anyway.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .protocol import Role, SignedMessage
from .reasons import Reason


class KeyPair:
    """An Ed25519 signing key. `from_seed` gives reproducible keys for sims."""

    def __init__(self, private: Ed25519PrivateKey) -> None:
        self._private = private
        self.public_hex = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    @classmethod
    def generate(cls) -> KeyPair:
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: str) -> KeyPair:
        return cls(Ed25519PrivateKey.from_private_bytes(hashlib.sha256(seed.encode()).digest()))

    @classmethod
    def from_private_hex(cls, private_hex: str) -> KeyPair:
        return cls(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_hex)))

    def private_hex(self) -> str:
        return self._private.private_bytes_raw().hex()

    def sign(self, payload: bytes) -> str:
        return self._private.sign(payload).hex()


def verify_signature(public_hex: str, payload: bytes, signature_hex: str) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_hex))
        key.verify(bytes.fromhex(signature_hex), payload)
    except (InvalidSignature, ValueError):
        return False
    return True


def new_nonce() -> str:
    return secrets.token_hex(16)


M = TypeVar("M", bound=SignedMessage)


def sign(msg: M, key: KeyPair) -> M:
    return msg.model_copy(update={"signature": key.sign(msg.signing_payload())})


@dataclass(frozen=True)
class PrincipalRecord:
    principal_id: str
    public_hex: str


@dataclass(frozen=True)
class AgentRecord:
    agent_id: str
    principal_id: str
    role: Role
    public_hex: str
    backend: str = "scripted"  # who drives it: scripted / ollama:<model> / seat


@dataclass
class Registry:
    principals: dict[str, PrincipalRecord] = field(default_factory=dict)
    agents: dict[str, AgentRecord] = field(default_factory=dict)

    def add_principal(self, principal_id: str, public_hex: str) -> None:
        if principal_id in self.principals:
            raise ValueError(f"principal {principal_id} already registered")
        self.principals[principal_id] = PrincipalRecord(principal_id, public_hex)

    def add_agent(self, record: AgentRecord) -> None:
        if record.agent_id in self.agents:
            raise ValueError(f"agent {record.agent_id} already registered")
        if record.principal_id not in self.principals:
            raise ValueError(f"unknown principal {record.principal_id}")
        self.agents[record.agent_id] = record

    def authenticate(self, msg: SignedMessage, *, principal: bool = False) -> Reason | None:
        """Check the sender exists and the signature is theirs."""
        if principal:
            p = self.principals.get(msg.sender)
            public_hex = p.public_hex if p else None
        else:
            a = self.agents.get(msg.sender)
            public_hex = a.public_hex if a else None
        if public_hex is None:
            return Reason.UNKNOWN_SENDER
        if not verify_signature(public_hex, msg.signing_payload(), msg.signature):
            return Reason.BAD_SIGNATURE
        return None


@dataclass
class NonceGuard:
    window: timedelta = timedelta(minutes=5)
    _seen: dict[str, dict[str, datetime]] = field(default_factory=dict)

    def seen(self, sender: str, nonce: str) -> bool:
        return nonce in self._seen.get(sender, {})

    def check_and_record(
        self, sender: str, nonce: str, sent_at: datetime, now: datetime
    ) -> Reason | None:
        if abs(now - sent_at) > self.window:
            return Reason.STALE_TIMESTAMP
        seen = self._seen.setdefault(sender, {})
        cutoff = now - 2 * self.window
        for old in [n for n, t in seen.items() if t < cutoff]:
            del seen[old]
        if nonce in seen:
            return Reason.REPLAYED_NONCE
        seen[nonce] = sent_at
        return None
