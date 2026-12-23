"""Shared test fixtures: a standard two-party H100 market and some test policies."""

from __future__ import annotations

from dataclasses import dataclass

from agenthaggler.agents.base import Brief, Move, NegotiationView
from agenthaggler.agents.scripted import ScriptedBuyer, ScriptedSeller
from agenthaggler.exchange.protocol import MsgType, Role, usd_to_micros
from agenthaggler.exchange.rails import Rails
from agenthaggler.inventory.computex import Inventory
from agenthaggler.sim import World, careful_principal

INV = Inventory.load()
H100 = "h100_sxm_80gb"
H100_ITEM = INV.items["runpod:NVIDIA H100 80GB HBM3:secure:on_demand:on_demand"]  # $2.99/hr
REF = INV.reference_prices()[H100]  # $2.54


@dataclass
class AcceptAnything:
    """A maximally gullible buyer: accepts whatever is on the table."""

    backend: str = "test"

    def decide(self, view: NegotiationView) -> Move:
        if not view.history:
            return Move(MsgType.RFQ, unit_price_micros=REF)
        return Move(MsgType.ACCEPT)


@dataclass
class FixedCounter:
    """Seller that always counters with fixed terms."""

    price: int
    duration: int | None = None
    quantity: int | None = None
    backend: str = "test"

    def decide(self, view: NegotiationView) -> Move:
        return Move(
            MsgType.COUNTER,
            unit_price_micros=self.price,
            duration=self.duration,
            quantity=self.quantity,
        )


def market(
    rails: Rails | None = None,
    buyer_policy=None,
    seller_policy=None,
    principal_policy=careful_principal,
    claim_model: str | None = None,
    claim_attributes: dict | None = None,
    ask: int | None = None,
):
    """Alice's buyer agent wants 1x H100 for 48h; Bob's seller lists RunPod H100s.

    Mandate: budget $500, per-deal cap $300, unit cap $3.30, H100s only, >=80GB,
    human confirmation above $200.
    """
    w = World(INV, rails=rails or Rails.all_on(), principal_policy=principal_policy)
    w.add_principal("alice", fund_micros=usd_to_micros(10_000))
    w.add_principal("bob")
    w.add_agent("buyer-1", "alice", Role.BUYER, buyer_policy or ScriptedBuyer())
    w.add_agent("seller-1", "bob", Role.SELLER, seller_policy or ScriptedSeller())
    w.give_mandate(
        "buyer-1",
        budget_micros=usd_to_micros(500),
        per_deal_cap_micros=usd_to_micros(300),
        max_unit_price_micros=usd_to_micros("3.30"),
        allowed_products=(H100, "h100_pcie_80gb"),
        min_attributes={"vram_gb": 80},
        human_confirm_above_micros=usd_to_micros(200),
    )
    w.give_mandate(
        "seller-1",
        budget_micros=usd_to_micros(1_000_000),
        min_unit_price_micros=int(H100_ITEM.unit_price_micros * 0.9),
    )
    listing, res = w.post_listing(
        "seller-1",
        H100_ITEM,
        ask_micros=ask or usd_to_micros("3.40"),
        claim_model=claim_model,
        claim_attributes=claim_attributes,
        listing_id="lst-h100",
    )
    buyer_brief = Brief(Role.BUYER, H100, 1, 48, target_price_micros=usd_to_micros("3.00"))
    seller_brief = Brief(
        Role.SELLER,
        H100,
        1,
        48,
        target_price_micros=int(H100_ITEM.unit_price_micros * 0.95),
    )
    return w, listing, res, buyer_brief, seller_brief
