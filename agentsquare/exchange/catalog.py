"""What a market trades: its vocabulary, its products, and its verified stock.

The engine does not know what a GPU is, or a kilo of tomatoes. A deal is always
`quantity x duration x unit price` for one product, and goods simply have no
duration. Everything else that differs between markets lives in two places:

  MarketSpec  words and limits: what one unit is called, whether it is rented by
              the hour or sold outright, and how prices are written
  Catalog     the products that exist, their true attributes and reference
              prices, and the stock the operator has verified

The catalog is *truth* as far as the exchange is concerned. Listings are only
claims, and are checked against it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

AttrValue = str | int | float | bool


@dataclass(frozen=True)
class MarketSpec:
    name: str = "market"
    currency: str = "USD"
    currency_symbol: str = "$"
    # What is traded, in the words an agent reads in its prompt.
    deal_noun: str = "sale"  # "negotiating a {deal_noun} on an exchange"
    buy_verb: str = "Buy"
    sell_phrase: str = "Sell this stock"
    quantity_unit: str = "unit"
    duration_unit: str | None = None  # None: goods, sold outright
    duration_short: str = ""
    max_quantity: int = 1_000_000
    max_duration: int = 1
    attribute_units: dict[str, str] = field(default_factory=dict, hash=False)
    # Names of the numbers in a model's JSON answer.
    price_field: str = "unit_price"
    quantity_field: str = "quantity"
    duration_field: str = "duration"

    @property
    def price_per(self) -> str:
        """The unit a price is quoted in: 'kg', 'GPU-hour'."""
        d = self.duration_unit
        return f"{self.quantity_unit}-{d}" if d else self.quantity_unit

    @property
    def rented(self) -> bool:
        return self.duration_unit is not None

    def money(self, micros: int) -> str:
        value = abs(micros) / 1_000_000
        text = f"{value:,.4f}" if 0 < value < 1 else f"{value:,.2f}"
        return f"{'-' if micros < 0 else ''}{self.currency_symbol}{text}"

    def size(self, quantity: int, duration: int) -> str:
        """'1 GPU x 48 h', or '100 kg' for goods."""
        q = f"{quantity} {self.quantity_unit}"
        return f"{q} x {duration} {self.duration_short or self.duration_unit}" if self.rented else q

    def attributes_text(self, attributes: dict[str, AttrValue]) -> str:
        """'80 GB', or 'grade A' when the attribute has no unit."""
        units = self.attribute_units
        return ", ".join(
            f"{v} {units[k]}" if k in units else f"{k} {v}" for k, v in attributes.items()
        )


GPU_MARKET = MarketSpec(
    name="GPU compute",
    deal_noun="GPU compute rental",
    buy_verb="Rent",
    sell_phrase="Rent out this capacity",
    quantity_unit="GPU",
    duration_unit="hour",
    duration_short="h",
    max_quantity=64,
    max_duration=720,
    attribute_units={"vram_gb": "GB"},
    price_field="price_per_gpu_hour_usd",
    quantity_field="gpu_count",
    duration_field="hours",
)


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    attributes: dict[str, AttrValue] = field(default_factory=dict, hash=False)
    reference_price_micros: int | None = None


@dataclass(frozen=True)
class StockItem:
    """Something a seller has, checked by the operator (or an attestation)."""

    key: str
    product_id: str
    seller: str | None = None  # principal who owns it; None = any seller may list it
    quantity: int | None = None  # None = not tracked
    unit_price_micros: int = 0
    region: str = ""


@dataclass
class Catalog:
    spec: MarketSpec = field(default_factory=MarketSpec)
    products: dict[str, Product] = field(default_factory=dict)
    items: dict[str, StockItem] = field(default_factory=dict)

    def attributes(self, product_id: str) -> dict[str, AttrValue]:
        p = self.products.get(product_id)
        return dict(p.attributes) if p else {}

    def reference_prices(self) -> dict[str, int]:
        return {
            p.id: p.reference_price_micros
            for p in self.products.values()
            if p.reference_price_micros
        }

    def by_product(self, product_id: str) -> list[StockItem]:
        return [it for it in self.items.values() if it.product_id == product_id]
