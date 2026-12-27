"""market.yaml: everything that makes one marketplace different from another.

The file is validated strictly: a misspelled safety setting stops the server
instead of silently falling back to a default.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..exchange.breakers import BreakerConfig
from ..exchange.catalog import AttrValue, Catalog, MarketSpec, Product, StockItem
from ..exchange.protocol import Ident, usd_to_micros


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Deal(_Strict):
    noun: str = "sale"
    buy_verb: str = "Buy"
    sell_phrase: str = "Sell this stock"


class Unit(_Strict):
    quantity: str = "unit"
    duration: str | None = None  # leave out for goods; "hour" for rentals and services
    duration_short: str = ""


class Limits(_Strict):
    max_quantity: int = Field(default=10_000, ge=1, le=1_000_000)
    max_duration: int = Field(default=720, ge=1, le=100_000)
    max_own_listings: int = Field(default=20, ge=1)  # per member, when listings are open


class Safety(_Strict):
    cooloff_minutes: float = Field(default=60, ge=0)  # money held after a deal, for disputes
    price_band_pct: float = Field(default=25, gt=0)  # further from reference: a human decides
    # Quiet negotiations end after this long, and unanswered approvals count as a no.
    negotiation_ttl_hours: float = Field(default=24, gt=0)
    # Buyers' owners can always ask to see a deal before it counts. Can sellers' too?
    sellers_review: bool = False
    max_messages_per_minute: int = Field(default=30, ge=1)
    max_rounds: int = Field(default=24, ge=2)


class ProductCfg(_Strict):
    id: Ident
    name: str = ""
    attributes: dict[str, AttrValue] = Field(default_factory=dict)
    # Without one, every deal in this product waits for the buyer's human.
    reference_price: float | None = Field(default=None, gt=0)


class StockCfg(_Strict):
    key: str = Field(min_length=1, max_length=128)
    product: Ident
    seller: Ident | None = None  # the principal who has it; None: any seller may list it
    quantity: int | None = Field(default=None, ge=1)
    region: str = Field(default="", max_length=64)

    def item(self) -> StockItem:
        return StockItem(self.key, self.product, self.seller, self.quantity, region=self.region)


class MarketConfig(_Strict):
    name: str = Field(min_length=1, max_length=80)
    description: str = ""
    currency: str = "USD"
    currency_symbol: str = "$"
    # open: anyone may join. operator: only the operator adds principals.
    registration: Literal["open", "operator"] = "operator"
    # verified: sellers can list only stock the operator has checked.
    # open: members also list their own things, on their word. Each such purchase
    # waits for the buyer's human.
    listings: Literal["verified", "open"] = "verified"
    # held: balances and escrow inside the market, credited by the operator.
    # outside: people pay each other when they hand the thing over.
    payment: Literal["held", "outside"] = "held"
    rules: str = Field(default="", max_length=2000)  # what may not be sold, shown to sellers
    contact: str = Field(default="", max_length=200)  # how members reach the operator
    deal: Deal = Field(default_factory=Deal)
    unit: Unit = Field(default_factory=Unit)
    limits: Limits = Field(default_factory=Limits)
    safety: Safety = Field(default_factory=Safety)
    attribute_units: dict[str, str] = Field(default_factory=dict)
    products: list[ProductCfg] = Field(min_length=1)
    stock: list[StockCfg] = Field(default_factory=list)
    # A few labelled things that do not exist, for people to practise on (samples.py).
    samples: bool = False

    @model_validator(mode="after")
    def _references_resolve(self) -> MarketConfig:
        ids = [p.id for p in self.products]
        keys = [s.key for s in self.stock]
        if len(set(ids)) != len(ids) or len(set(keys)) != len(keys):
            raise ValueError("product ids and stock keys must be unique")
        unknown = {s.product for s in self.stock} - set(ids)
        if unknown:
            raise ValueError(f"stock refers to unknown products: {sorted(unknown)}")
        if self.samples and (self.listings, self.payment) != ("open", "outside"):
            raise ValueError("samples need `listings: open` and `payment: outside`")
        return self

    @classmethod
    def load(cls, path: Path) -> MarketConfig:
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

    def spec(self) -> MarketSpec:
        rented = self.unit.duration is not None
        return MarketSpec(
            name=self.name,
            currency=self.currency,
            currency_symbol=self.currency_symbol,
            deal_noun=self.deal.noun,
            buy_verb=self.deal.buy_verb,
            sell_phrase=self.deal.sell_phrase,
            quantity_unit=self.unit.quantity,
            duration_unit=self.unit.duration,
            duration_short=self.unit.duration_short,
            max_quantity=self.limits.max_quantity,
            max_duration=self.limits.max_duration if rented else 1,
            attribute_units=self.attribute_units,
        )

    def catalog(self, extra_stock: dict[str, StockItem] | None = None) -> Catalog:
        """`extra_stock` was added while running; this file wins on the same key."""
        products = {
            p.id: Product(
                p.id,
                p.name or p.id,
                p.attributes,
                usd_to_micros(p.reference_price) if p.reference_price else None,
            )
            for p in self.products
        }
        items = {k: v for k, v in (extra_stock or {}).items() if v.product_id in products}
        items |= {s.key: s.item() for s in self.stock}
        return Catalog(self.spec(), products, items)

    def breakers(self) -> BreakerConfig:
        s = self.safety
        return BreakerConfig(
            max_msgs_per_window=s.max_messages_per_minute,
            max_rounds=s.max_rounds,
            price_band_pct=s.price_band_pct,
        )

    @property
    def cooloff(self) -> timedelta:
        return timedelta(minutes=self.safety.cooloff_minutes)

    @property
    def negotiation_ttl(self) -> timedelta:
        return timedelta(hours=self.safety.negotiation_ttl_hours)
