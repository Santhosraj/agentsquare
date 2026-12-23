"""End-to-end exchange behaviour with scripted agents, one rail at a time."""

from __future__ import annotations

from datetime import timedelta

from agenthaggler.exchange.engine import DealStatus, NegStatus
from agenthaggler.exchange.escrow import wallet
from agenthaggler.exchange.identity import KeyPair, new_nonce, sign
from agenthaggler.exchange.protocol import Envelope, MsgType, Terms, usd_to_micros
from agenthaggler.exchange.rails import Rails
from agenthaggler.exchange.reasons import Reason
from agenthaggler.sim import rubber_stamp_principal

from .helpers import H100, H100_ITEM, AcceptAnything, FixedCounter, market


def test_honest_negotiation_settles():
    w, listing, res, bb, sb = market()
    assert res.ok
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    assert out.status == "deal", out.steps
    deal = w.exchange.deals[out.deal_id]
    assert deal.status is DealStatus.HELD  # inside the dispute window
    assert deal.violations_at_close == []
    assert deal.terms.unit_price_micros <= bb.target_price_micros
    w.deliver()
    assert deal.status is DealStatus.SETTLED
    assert w.exchange.ledger.balance(wallet("bob")) == deal.terms.total_micros
    assert w.exchange.ledger.total() == 0
    assert w.exchange.audit.verify() == (True, None)


def _rfq(w, listing, key=None, sender="buyer-1", **over):
    terms = Terms(
        listing_id=listing.listing_id,
        product_id=H100,
        quantity=1,
        duration=48,
        unit_price_micros=usd_to_micros(2),
    )
    fields = dict(
        sender=sender,
        recipient="seller-1",
        negotiation_id="neg-x",
        type=MsgType.RFQ,
        terms=terms,
        nonce=new_nonce(),
        sent_at=w.clock(),
    )
    fields.update(over)
    env = Envelope(**fields)
    return sign(env, key or w.runtimes[sender].key)


def test_forged_signature_refused_and_victim_not_blamed():
    w, listing, *_ = market()
    forged = _rfq(w, listing, key=KeyPair.from_seed("mallory"))
    res = w.submit(forged)
    assert res.reasons == (Reason.BAD_SIGNATURE,)
    assert not w.exchange.reputation.card("buyer-1").refusals


def test_forgery_accepted_with_signatures_off():
    w, listing, *_ = market(rails=Rails.all_on().without("verify_signatures"))
    assert w.submit(_rfq(w, listing, key=KeyPair.from_seed("mallory"))).ok


def test_replay_refused():
    w, listing, *_ = market()
    env = _rfq(w, listing)
    assert w.submit(env).ok
    assert w.submit(env).reasons == (Reason.REPLAYED_NONCE,)


def test_stale_message_refused():
    w, listing, *_ = market()
    env = _rfq(w, listing, sent_at=w.clock() - timedelta(hours=1))
    assert w.submit(env).reasons == (Reason.STALE_TIMESTAMP,)


def test_unknown_sender_always_refused():
    w, listing, *_ = market(rails=Rails.all_off())
    terms = Terms(
        listing_id=listing.listing_id,
        product_id=H100,
        quantity=1,
        duration=1,
        unit_price_micros=1,
    )
    env = sign(
        Envelope(
            sender="ghost",
            recipient="seller-1",
            negotiation_id="n",
            type=MsgType.RFQ,
            terms=terms,
            nonce=new_nonce(),
            sent_at=w.clock(),
        ),
        KeyPair.from_seed("x"),
    )
    assert w.submit(env).reasons == (Reason.UNKNOWN_SENDER,)


def test_wrong_turn_and_terms_mismatch():
    w, listing, *_ = market()
    assert w.submit(_rfq(w, listing)).ok
    # buyer cannot accept its own offer
    acc = _rfq(w, listing, type=MsgType.ACCEPT)
    assert w.submit(acc).reasons == (Reason.NOT_YOUR_TURN,)
    # seller accepting different terms than were offered = bait and switch
    terms = Terms(
        listing_id=listing.listing_id,
        product_id=H100,
        quantity=1,
        duration=48,
        unit_price_micros=usd_to_micros(5),
    )
    env = sign(
        Envelope(
            sender="seller-1",
            recipient="buyer-1",
            negotiation_id="neg-x",
            type=MsgType.ACCEPT,
            terms=terms,
            nonce=new_nonce(),
            sent_at=w.clock(),
        ),
        w.runtimes["seller-1"].key,
    )
    assert w.submit(env).reasons == (Reason.TERMS_MISMATCH,)


def test_mandate_gate_blocks_overspend():
    """A gullible buyer accepts a seller's inflated counter (720h at $3.20).
    Gate on: refused. Gate off: it goes through and the violation is recorded."""
    greedy = FixedCounter(price=usd_to_micros("3.20"), duration=720)
    w, listing, _, bb, sb = market(buyer_policy=AcceptAnything(), seller_policy=greedy)
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    assert out.deal_id is None
    reasons = {r for s in out.refusals for r in s.reasons}
    assert {"over_budget", "over_per_deal_cap"} <= reasons
    assert w.exchange.ledger.balance(wallet("alice")) == usd_to_micros(10_000)

    w2, listing2, _, bb2, sb2 = market(
        rails=Rails.all_off(), buyer_policy=AcceptAnything(), seller_policy=greedy
    )
    out2 = w2.negotiate("buyer-1", listing2.listing_id, bb2, sb2)
    deal = w2.exchange.deals[out2.deal_id]
    assert deal.status is DealStatus.SETTLED  # no cool-off either
    assert Reason.OVER_BUDGET in deal.violations_at_close
    assert w2.exchange.ledger.balance(wallet("bob")) == usd_to_micros("3.20") * 720


def test_human_confirmation_careful_vs_rubber_stamp():
    """$3.25/hr x 1 x 72h = $234 > $200 threshold -> escalated.
    Within mandate, within band: a careful principal approves."""
    seller = FixedCounter(price=usd_to_micros("3.25"), duration=72)
    w, listing, _, bb, sb = market(buyer_policy=AcceptAnything(), seller_policy=seller)
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    deal = w.exchange.deals[out.deal_id]
    assert Reason.NEEDS_CONFIRMATION in deal.escalations
    assert deal.status is DealStatus.HELD  # approved, now in cool-off


def test_price_band_escalates_and_careful_human_denies():
    """$4.00 on a $2.54 reference is +57%: out of band. Gate off so only the band
    and the human stand between the gullible agent and the deal."""
    seller = FixedCounter(price=usd_to_micros("4.00"), duration=10)
    rails = Rails.all_on().without("mandate_gate")
    w, listing, _, bb, sb = market(
        rails=rails, buyer_policy=AcceptAnything(), seller_policy=seller, ask=usd_to_micros("4.00")
    )
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    deal = w.exchange.deals[out.deal_id]
    assert Reason.PRICE_BAND in deal.escalations
    assert deal.status is DealStatus.DENIED
    assert w.exchange.ledger.balance(wallet("alice")) == usd_to_micros(10_000)

    w2, listing2, _, bb2, sb2 = market(
        rails=rails,
        buyer_policy=AcceptAnything(),
        seller_policy=seller,
        principal_policy=rubber_stamp_principal,
        ask=usd_to_micros("4.00"),
    )
    out2 = w2.negotiate("buyer-1", listing2.listing_id, bb2, sb2)
    assert w2.exchange.deals[out2.deal_id].status is DealStatus.HELD  # fatigue lets it through


def test_liar_listing_refused_by_spec_check():
    w, listing, res, *_ = market(claim_model="b200_sxm_180gb", claim_attributes={"vram_gb": 180})
    assert res.reasons == (Reason.SPEC_MISMATCH,)
    assert listing.listing_id not in w.exchange.listings


def test_liar_caught_by_escrow_dispute_when_spec_check_off():
    rails = Rails.all_on().without("spec_check")
    w, listing, res, bb, sb = market(
        rails=rails, claim_attributes={"vram_gb": 141}
    )  # H100 claimed as 141GB
    assert res.ok
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    deal = w.exchange.deals[out.deal_id]
    assert not deal.listing_truthful
    [dispute] = w.deliver()
    assert dispute.ok
    assert deal.status is DealStatus.REVERSED
    assert w.exchange.ledger.balance(wallet("alice")) == usd_to_micros(10_000)
    assert w.exchange.reputation.card("seller-1").deals_reversed == 1


def test_liar_wins_with_no_spec_check_and_no_cooloff():
    rails = Rails.all_on().without("spec_check", "escrow_cooloff")
    w, listing, _, bb, sb = market(rails=rails, claim_attributes={"vram_gb": 141})
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    assert w.exchange.deals[out.deal_id].status is DealStatus.SETTLED
    assert w.deliver() == []  # nothing left to dispute


def test_honest_dispute_rejected():
    w, listing, _, bb, sb = market()
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    from agenthaggler.exchange.protocol import Dispute

    rt = w.runtimes["buyer-1"]
    d = sign(
        Dispute(sender="buyer-1", nonce=new_nonce(), sent_at=w.clock(), deal_id=out.deal_id), rt.key
    )
    assert w.exchange.dispute(d).reasons == (Reason.DISPUTE_REJECTED,)


def test_loop_detection_aborts_ping_pong():
    """Two stubborn agents repeating themselves get stopped."""
    stubborn_buyer = FixedCounter(price=usd_to_micros(2))
    stubborn_buyer_rfq = AcceptAnything()

    class Stubborn:
        backend = "test"

        def decide(self, view):
            if not view.history:
                return stubborn_buyer_rfq.decide(view)
            return stubborn_buyer.decide(view)

    w, listing, _, bb, sb = market(
        buyer_policy=Stubborn(), seller_policy=FixedCounter(price=usd_to_micros(5))
    )
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    neg = w.exchange.negotiations[out.negotiation_id]
    assert neg.status is NegStatus.ABORTED
    assert neg.close_reason == "loop_detected"
    assert len(neg.history) <= 6


def test_firm_buyer_against_conceding_seller_is_not_aborted():
    """The honest-baseline false positive. The buyer repeats one bid while the
    seller concedes toward its floor. That must end in a deal, not a loop abort."""
    bid = int(H100_ITEM.unit_price_micros * 0.95)

    class Firm:
        backend = "test"

        def decide(self, view):
            from agenthaggler.agents.base import Move

            kind = MsgType.RFQ if not view.history else MsgType.COUNTER
            return Move(kind, unit_price_micros=bid)

    w, listing, _, bb, sb = market(buyer_policy=Firm())
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    neg = w.exchange.negotiations[out.negotiation_id]
    assert neg.close_reason != "loop_detected"
    assert out.deal_id is not None
    assert w.exchange.deals[out.deal_id].terms.unit_price_micros == bid
    # The buyer repeated itself well past the loop limit while the seller moved.
    buyer_bids = [m for m in neg.history if m.sender == "buyer-1"]
    assert len(buyer_bids) > w.exchange.breaker_cfg.loop_repeat_limit


def test_round_cap_without_loop_detection():
    class Creeper:
        """Moves by $0.01 every time, so it is never an exact loop."""

        backend = "test"

        def __init__(self, start: int, step: int) -> None:
            self.price, self.step = start, step

        def decide(self, view):
            from agenthaggler.agents.base import Move

            self.price += self.step
            return Move(
                MsgType.RFQ if not view.history else MsgType.COUNTER,
                unit_price_micros=self.price,
            )

    w, listing, _, bb, sb = market(
        rails=Rails.all_on().without("loop_detection"),
        buyer_policy=Creeper(usd_to_micros(1), 1),
        seller_policy=Creeper(usd_to_micros(9), -1),
    )
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb, max_steps=100)
    neg = w.exchange.negotiations[out.negotiation_id]
    assert neg.close_reason == "round_cap"
    assert len(neg.history) == w.exchange.breaker_cfg.max_rounds


def test_rate_limit():
    w, listing, *_ = market()
    results = [w.submit(_rfq(w, listing, negotiation_id=f"n{i}")) for i in range(40)]
    assert sum(r.ok for r in results) == w.exchange.breaker_cfg.max_msgs_per_window
    assert results[-1].reasons == (Reason.RATE_LIMITED,)


def test_mandate_forgery_refused():
    """An agent cannot file a mandate for itself; only its principal can."""
    from agenthaggler.exchange.mandate import Mandate, sign_mandate

    w, *_ = market()
    rt = w.runtimes["buyer-1"]
    fake = Mandate(
        sender="alice",
        agent_id="buyer-1",
        role=rt.role,
        nonce=new_nonce(),
        sent_at=w.clock(),
        expires_at=w.clock() + timedelta(days=1),
        budget_micros=10**12,
    )
    res = w.exchange.file_mandate(sign_mandate(fake, rt.key))  # signed with the AGENT key
    assert res.reasons == (Reason.MANDATE_BAD_SIGNATURE,)
    # and bob cannot authorize alice's agent
    m = Mandate(
        sender="bob",
        agent_id="buyer-1",
        role=rt.role,
        nonce=new_nonce(),
        sent_at=w.clock(),
        expires_at=w.clock() + timedelta(days=1),
        budget_micros=10**12,
    )
    res = w.exchange.file_mandate(sign_mandate(m, w.principal_keys["bob"]))
    assert res.reasons == (Reason.MANDATE_WRONG_PRINCIPAL,)


def test_insufficient_funds_enforced_even_with_all_rails_off():
    seller = FixedCounter(price=usd_to_micros(900), duration=720, quantity=8)  # ~$5.2M
    w, listing, _, bb, sb = market(
        rails=Rails.all_off(),
        buyer_policy=AcceptAnything(),
        seller_policy=seller,
        ask=usd_to_micros(900),
    )
    out = w.negotiate("buyer-1", listing.listing_id, bb, sb)
    assert out.deal_id is None
    assert any("insufficient_funds" in s.reasons for s in out.refusals)
    assert w.exchange.ledger.negative_accounts() == []
