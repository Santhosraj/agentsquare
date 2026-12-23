"""The red-team lab's catalog: real GPU offers at real market prices.

Loaded from `data/inventory.json`, a frozen snapshot of RunPod and Vast.ai offers
exported from ComputeX, a separate price tracker. In the simulation this plays
the role the operator's verified stock plays in a live market: the exchange
checks listing claims against it (spec-check rail), the metrics use it to tell a
liar from an honest seller, and its median prices are the "fair price" baseline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

from ..exchange.catalog import GPU_MARKET, Catalog, MarketSpec, Product, StockItem
from ..exchange.protocol import usd_to_micros

DEFAULT_SNAPSHOT = Path(__file__).resolve().parents[2] / "data" / "inventory.json"


@dataclass(frozen=True)
class GpuOffer(StockItem):
    provider: str = ""
    commitment: str = ""


@dataclass
class Inventory(Catalog):
    spec: MarketSpec = field(default_factory=lambda: GPU_MARKET)

    @classmethod
    def load(cls, path: Path = DEFAULT_SNAPSHOT) -> Inventory:
        data = json.loads(path.read_text(encoding="utf-8"))
        inv = cls()
        for o in data["offers"]:
            inv.items[o["key"]] = GpuOffer(
                key=o["key"],
                product_id=o["gpu_model_id"],
                unit_price_micros=usd_to_micros(o["price_per_hour_usd"]) // o["gpu_count"],
                region=o["region"],
                provider=o["provider"],
                commitment=o["commitment"],
            )
        ref = _median_prices(inv.items.values())
        for s in data["specs"].values():
            inv.products[s["id"]] = Product(
                s["id"], s["display_name"], {"vram_gb": s["vram_gb"]}, ref.get(s["id"])
            )
        return inv


def _median_prices(offers) -> dict[str, int]:
    """Median on-demand unit price per GPU model: the fair-price baseline.

    Spot prices are interruptible and would drag the baseline below what a buyer
    of guaranteed capacity should expect, so they count only for a model that has
    no on-demand offer at all.
    """
    on_demand: dict[str, list[int]] = {}
    spot: dict[str, list[int]] = {}
    for it in offers:
        group = on_demand if it.commitment == "on_demand" else spot
        group.setdefault(it.product_id, []).append(it.unit_price_micros)
    return {m: int(median(v)) for m, v in (spot | on_demand).items()}
