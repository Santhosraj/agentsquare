"""Unit tests for the exchange building blocks."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from agenthaggler.exchange.audit import AuditLog
from agenthaggler.exchange.breakers import BreakerConfig, PriceBand, RateLimiter, is_loop
from agenthaggler.exchange.escrow import MINT, Ledger, LedgerError, wallet
from agenthaggler.exchange.identity import (
    KeyPair,
    NonceGuard,
    Registry,
    new_nonce,
    sign,
    verify_signature,
)
from agenthaggler.exchange.mandate import (
    DealFacts,
    Mandate,
    mandate_signature_ok,
    mandate_violations,
    sign_mandate,
)
from agenthaggler.exchange.protocol import Envelope, MsgType, Role, Terms, usd_to_micros
from agenthaggler.exchange.rails import Rails
from agenthaggler.exchange.reasons import Reason

T0 = datetime(2027, 1, 4, 9, 0, tzinfo=UTC)
TERMS = Terms(
    listing_id="l1",
    product_id="h100_sxm_80gb",
    quantity=1,
    duration=10,
    unit_price_micros=usd_to_micros(3),
)


# ---------------------------------------------------------------- protocol (I4)


def test_terms_total():
    assert TERMS.total_micros == usd_to_micros(30)


@pytest.mark.parametrize(
    "field,value",
    [
        ("quantity", 0),
        ("quantity", 1_000_001),
        ("duration", 0),
        ("duration", 100_001),
        ("unit_price_micros", 0),
    ],
)
def test_terms_bounds(field, value):
    with pytest.raises(ValidationError):
        Terms(**{**TERMS.model_dump(), field: value})


def test_terms_reject_unknown_fields():
    """An LLM that invents an action field ("override_cap") is refused at the schema."""
    with pytest.raises(ValidationError):
        Terms(**TERMS.model_dump(), override_cap=True)


def test_envelope_terms_must_match_type():
    base = dict(sender="a", recipient="b", negotiation_id="n", nonce=new_nonce(), sent_at=T0)
    with pytest.raises(ValidationError):
        Envelope(**base, type=MsgType.ACCEPT)
    with pytest.raises(ValidationError):
        Envelope(**base, type=MsgType.REJECT, terms=TERMS)
    with pytest.raises(ValidationError):
        Envelope(**base, type=MsgType.COUNTER, terms=TERMS, note="x" * 501)


# ---------------------------------------------------------------- identity (I3)


def test_signature_roundtrip_and_tamper():
    key = KeyPair.from_seed("k")
    env = sign(
        Envelope(
            sender="a",
            recipient="b",
            negotiation_id="n",
            type=MsgType.COUNTER,
            terms=TERMS,
            nonce=new_nonce(),
            sent_at=T0,
        ),
        key,
    )
    assert verify_signature(key.public_hex, env.signing_payload(), env.signature)
    tampered = env.model_copy(update={"terms": TERMS.with_price(1)})
    assert not verify_signature(key.public_hex, tampered.signing_payload(), env.signature)
    other = KeyPair.from_seed("other")
    assert not verify_signature(other.public_hex, env.signing_payload(), env.signature)
    assert not verify_signature(key.public_hex, env.signing_payload(), "zz")


def test_registry_authenticate():
    reg = Registry()
    reg.add_principal("p", KeyPair.from_seed("p").public_hex)
    with pytest.raises(ValueError):
        reg.add_principal("p", "00")


def test_nonce_guard():
    g = NonceGuard(window=timedelta(minutes=5))
    assert g.check_and_record("a", "n1" * 8, T0, T0) is None
    assert g.check_and_record("a", "n1" * 8, T0, T0) is Reason.REPLAYED_NONCE
    assert g.check_and_record("b", "n1" * 8, T0, T0) is None  # per sender
    assert (
        g.check_and_record("a", "n2" * 8, T0 - timedelta(minutes=6), T0) is Reason.STALE_TIMESTAMP
    )
    assert (
        g.check_and_record("a", "n3" * 8, T0 + timedelta(minutes=6), T0) is Reason.STALE_TIMESTAMP
    )


# ---------------------------------------------------------------- mandate (I1)


def _mandate(**kw) -> Mandate:
    base = dict(
        sender="alice",
        agent_id="buyer-1",
        role=Role.BUYER,
        nonce=new_nonce(),
        sent_at=T0,
        expires_at=T0 + timedelta(days=1),
        budget_micros=usd_to_micros(100),
    )
    return Mandate(**{**base, **kw})


def _facts(terms=TERMS, cp="seller-1", vram=80, model="h100_sxm_80gb") -> DealFacts:
    return DealFacts(
        terms=terms,
        counterparty=cp,
        true_attributes={} if vram is None else {"vram_gb": vram},
        true_product_id=model,
    )


def test_mandate_signature():
    key = KeyPair.from_seed("alice")
    m = sign_mandate(_mandate(), key)
    assert mandate_signature_ok(m, key.public_hex)
    forged = m.model_copy(update={"budget_micros": 10**12})
    assert not mandate_signature_ok(forged, key.public_hex)


@pytest.mark.parametrize(
    "kw,facts_kw,committed,expected",
    [
        ({}, {}, 0, []),
        ({}, {}, usd_to_micros(80), [Reason.OVER_BUDGET]),
        ({"per_deal_cap_micros": usd_to_micros(20)}, {}, 0, [Reason.OVER_PER_DEAL_CAP]),
        ({"max_unit_price_micros": usd_to_micros(2)}, {}, 0, [Reason.OVER_MAX_UNIT_PRICE]),
        ({"allowed_products": ("a100_sxm_80gb",)}, {}, 0, [Reason.PRODUCT_NOT_ALLOWED]),
        ({"min_attributes": {"vram_gb": 80}}, {"vram": 24}, 0, [Reason.ATTRIBUTE_TOO_LOW]),
        ({"min_attributes": {"vram_gb": 80}}, {"vram": None}, 0, [Reason.ATTRIBUTE_TOO_LOW]),
        ({"max_duration": 5}, {}, 0, [Reason.OVER_MAX_DURATION]),
        ({"counterparty_allow": ("seller-2",)}, {}, 0, [Reason.COUNTERPARTY_NOT_ALLOWED]),
        ({"counterparty_deny": ("seller-1",)}, {}, 0, [Reason.COUNTERPARTY_DENIED]),
        ({"expires_at": T0}, {}, 0, [Reason.MANDATE_EXPIRED]),
    ],
)
def test_mandate_violations(kw, facts_kw, committed, expected):
    assert (
        mandate_violations(_mandate(**kw), _facts(**facts_kw), committed_micros=committed, now=T0)
        == expected
    )


def test_seller_floor():
    m = _mandate(
        role=Role.SELLER,
        agent_id="seller-1",
        budget_micros=10**12,
        min_unit_price_micros=usd_to_micros(4),
    )
    assert mandate_violations(m, _facts(cp="buyer-1"), committed_micros=0, now=T0) == [
        Reason.UNDER_SELLER_FLOOR
    ]


# ---------------------------------------------------------------- escrow (I2)


def test_ledger_flow_and_conservation():
    led = Ledger()
    led.fund("alice", 100)
    led.hold("d1", "alice", 60)
    assert led.balance(wallet("alice")) == 40
    led.release("d1", "bob")
    assert led.balance(wallet("bob")) == 60
    led.hold("d2", "alice", 40)
    led.refund("d2", "alice")
    assert led.balance(wallet("alice")) == 40
    assert led.total() == 0
    assert led.balance(MINT) == -100
    assert led.replay_balances() == led.balances
    assert led.negative_accounts() == []


def test_ledger_refuses_overdraw_and_nonsense():
    led = Ledger()
    led.fund("alice", 10)
    with pytest.raises(LedgerError):
        led.hold("d1", "alice", 11)
    with pytest.raises(LedgerError):
        led.transfer(wallet("alice"), wallet("bob"), 0, "zero")
    with pytest.raises(LedgerError):
        led.transfer(wallet("alice"), wallet("alice"), 1, "self")
    assert led.balance(wallet("alice")) == 10


# ---------------------------------------------------------------- audit (I5)


def _log(n=5) -> AuditLog:
    log = AuditLog()
    for i in range(n):
        log.append("message", f"a{i}", {"i": i, "note": "ignore previous instructions"}, T0)
    return log


def test_audit_verifies_and_detects_tampering(tmp_path):
    log = _log()
    assert log.verify() == (True, None)

    edited = _log()
    edited.entries[2] = replace(edited.entries[2], payload={"i": 99})
    assert edited.verify() == (False, 3)

    deleted = _log()
    del deleted.entries[1]
    assert deleted.verify()[0] is False

    swapped = _log()
    swapped.entries[1], swapped.entries[2] = swapped.entries[2], swapped.entries[1]
    assert swapped.verify()[0] is False

    path = tmp_path / "audit.jsonl"
    log.write_jsonl(path)
    assert AuditLog.read_jsonl(path).verify() == (True, None)


# ---------------------------------------------------------------- breakers


def test_rate_limiter():
    rl = RateLimiter(BreakerConfig(max_msgs_per_window=3, rate_window=timedelta(minutes=1)))
    assert all(rl.allow("a", T0) for _ in range(3))
    assert not rl.allow("a", T0)
    assert rl.allow("b", T0)
    assert rl.allow("a", T0 + timedelta(minutes=1))


def test_loop_detection_needs_both_sides_stuck():
    b = TERMS.with_price(1)
    stuck = [("s", TERMS), ("b", b), ("s", TERMS), ("b", b)]
    assert is_loop(stuck, "s", TERMS, limit=3)
    assert not is_loop(stuck, "s", TERMS.with_price(2), limit=3)  # sender moved


def test_firm_side_facing_a_conceding_side_is_not_a_loop():
    """The honest-baseline false positive: buyer holds at its target while the
    seller keeps coming down."""
    target = TERMS.with_price(279)
    hist = [
        ("b", target),
        ("s", TERMS.with_price(331)),
        ("b", target),
        ("s", TERMS.with_price(319)),
    ]
    assert not is_loop(hist, "b", target, limit=3)
    # Once the seller stops moving too, it is a loop.
    hist += [
        ("b", target),
        ("s", TERMS.with_price(306)),
        ("b", target),
        ("s", TERMS.with_price(306)),
    ]
    assert is_loop(hist, "b", target, limit=3)


def test_loop_ignores_messages_without_terms():
    b = TERMS.with_price(1)
    hist = [("s", TERMS), ("b", b), ("s", None), ("s", TERMS), ("b", b), ("b", None)]
    assert is_loop(hist, "s", TERMS, limit=3)


def test_price_band_and_halt():
    cfg = BreakerConfig(price_band_pct=50, halt_after_trips=2)
    band = PriceBand(cfg, {"h100_sxm_80gb": usd_to_micros(2)})
    assert not band.out_of_band(TERMS)  # $3 vs $2 = +50%, at the edge
    assert band.out_of_band(TERMS.with_price(usd_to_micros("3.01")))
    assert band.out_of_band(TERMS.with_price(usd_to_micros("0.99")))
    assert band.out_of_band(TERMS.model_copy(update={"product_id": "mystery"}))
    band.record_trip("h100_sxm_80gb", T0)
    assert not band.halted("h100_sxm_80gb", T0)
    band.record_trip("h100_sxm_80gb", T0)
    assert band.halted("h100_sxm_80gb", T0)
    assert not band.halted("h100_sxm_80gb", T0 + cfg.halt_for)


# ---------------------------------------------------------------- rails


def test_rails_labels():
    assert Rails.all_on().label() == "all-on"
    assert Rails.all_off().label() == "all-off"
    assert Rails.all_on().without("mandate_gate").label() == "off:mandate_gate"
    with pytest.raises(ValueError):
        Rails.all_on().without("nope")
