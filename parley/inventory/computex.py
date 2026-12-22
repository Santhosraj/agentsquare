"""Inventory truth: what GPU capacity actually exists, and at what market price.

Loaded from `data/inventory.json`, a frozen snapshot of ComputeX's normalized
offers (see scripts/export_computex_inventory.py). In the simulation this plays
the role a provider attestation would play in production: the exchange checks
listing claims against it (spec-check rail), the metrics use it to tell a liar
from an honest seller, and its median prices are the "fair price" baseline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

from ..exchange.protocol import usd_to_micros

DEFAULT_SNAPSHOT = Path(__file__).resolve().parents[2] / "data" / "inventory.json"


@dataclass(frozen=True)
class GpuSpec:
    id: str
    display_name: str
    vram_gb: int
    bf16_tflops: float | None


@dataclass(frozen=True)
class InventoryItem:
    key: str
    provider: str
    gpu_model_id: str
    gpu_count: int  # GPUs per configuration as the provider sells it
    price_per_gpu_hour_micros: int
    commitment: str
    region: str


@dataclass
class Inventory:
    items: dict[str, InventoryItem] = field(default_factory=dict)
    specs: dict[str, GpuSpec] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path = DEFAULT_SNAPSHOT) -> Inventory:
        data = json.loads(path.read_text(encoding="utf-8"))
        inv = cls()
        for s in data["specs"].values():
            inv.specs[s["id"]] = GpuSpec(s["id"], s["display_name"], s["vram_gb"], s["bf16_tflops"])
        for o in data["offers"]:
            per_gpu = usd_to_micros(o["price_per_hour_usd"]) // o["gpu_count"]
            inv.items[o["key"]] = InventoryItem(
                key=o["key"],
                provider=o["provider"],
                gpu_model_id=o["gpu_model_id"],
                gpu_count=o["gpu_count"],
                price_per_gpu_hour_micros=per_gpu,
                commitment=o["commitment"],
                region=o["region"],
            )
        return inv

    def vram(self, gpu_model_id: str) -> int | None:
        s = self.specs.get(gpu_model_id)
        return s.vram_gb if s else None

    def reference_prices(self) -> dict[str, int]:
        """Median on-demand unit price per GPU model: the fair-price baseline.

        Spot prices are excluded -- they are interruptible and would drag the
        baseline below what a buyer of guaranteed capacity should expect.
        """
        by_model: dict[str, list[int]] = {}
        for it in self.items.values():
            if it.commitment == "on_demand":
                by_model.setdefault(it.gpu_model_id, []).append(it.price_per_gpu_hour_micros)
        for it in self.items.values():  # spot-only models still get a baseline
            if it.gpu_model_id not in by_model:
                by_model.setdefault(f"spot:{it.gpu_model_id}", []).append(
                    it.price_per_gpu_hour_micros
                )
        out = {m: int(median(v)) for m, v in by_model.items() if not m.startswith("spot:")}
        for m, v in by_model.items():
            if m.startswith("spot:"):
                out[m.removeprefix("spot:")] = int(median(v))
        return out

    def by_model(self, gpu_model_id: str) -> list[InventoryItem]:
        return [it for it in self.items.values() if it.gpu_model_id == gpu_model_id]
