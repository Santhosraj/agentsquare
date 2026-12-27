"""Photos of what is on sale.

A phone writes into a photo where and when it was taken. So a photo is always drawn
again from its pixels, first on the seller's computer and once more here, and only
that copy is kept. It also means that a file which only pretends to be a photo never
gets served. Photos are not part of the exchange's record and can be deleted.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
from datetime import timedelta
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps
from pydantic import Field

from ..exchange.protocol import Ident, SignedMessage
from ..exchange.reasons import Reason
from .service import MarketService

SIDE = 1280  # pixels, the longer side
PER_LISTING, PER_OWNER, IN_ALL = 6, 150, 10_000  # in all: about 2 GB
MAX_BYTES = 2_000_000  # what a client may send, after drawing it again
MAX_PIXELS = 50_000_000  # what a camera makes; unpacked on the seller's computer
SENT_PIXELS = 6_000_000  # what the market unpacks
KEEP = timedelta(days=60)  # after a listing is gone, for people reviewing the deal
FORMATS = ("JPEG", "PNG", "WEBP")


class Photo(SignedMessage):
    """Signed by the seller's agent. `data` is a JPEG, PNG or WebP in base64."""

    listing_id: Ident
    data: str = Field(min_length=16, max_length=MAX_BYTES * 4 // 3 + 4)


def redraw(data: bytes, most: int = MAX_PIXELS) -> bytes:
    """A plain JPEG of the same picture, with nothing else in it."""
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as im:
            if im.width * im.height > most:
                raise ValueError("the photo is too large")
            im.draft("RGB", (SIDE, SIDE))  # a big JPEG need not be unpacked in full
            im = ImageOps.exif_transpose(im)
            im.thumbnail((SIDE, SIDE))
            flat = Image.new("RGB", im.size, "white")
            im = im.convert("RGBA")
            flat.paste(im, mask=im.getchannel("A"))
    except ValueError:
        raise
    except Exception as exc:  # Pillow has many ways to say that this is not a photo
        raise ValueError("not a JPEG, PNG or WebP photo") from exc
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=82, optimize=True)
    return out.getvalue()


def from_file(path: str | Path) -> bytes:
    p = Path(path).expanduser()
    if not p.is_file():
        raise ValueError(f"there is no photo at {p}")
    if p.stat().st_size > 40_000_000:
        raise ValueError("the photo is too large")
    return redraw(p.read_bytes())


class Album:
    def __init__(self, service: MarketService) -> None:
        self.service, self.db = service, service.db
        with service.lock:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS photos (id TEXT, listing_id TEXT, owner TEXT, "
                "data BLOB, at TEXT, PRIMARY KEY (listing_id, id))"
            )
            for column in ("id", "owner"):
                self.db.execute(f"CREATE INDEX IF NOT EXISTS photo_{column} ON photos ({column})")

    def add(self, p: Photo) -> dict[str, Any]:
        """The caller has already been authenticated."""
        try:
            data = redraw(base64.b64decode(p.data, validate=True), SENT_PIXELS)
        except (ValueError, binascii.Error):
            return _no(Reason.SPEC_MISMATCH)
        pid = hashlib.sha256(data).hexdigest()[:32]
        with self.service.lock:
            ex = self.service.exchange
            lst = ex.listings.get(p.listing_id)
            if lst is None or lst.sender != p.sender:
                return _no(Reason.UNKNOWN_LISTING)
            owner = ex.registry.agents[p.sender].principal_id
            here, theirs, in_all = self.db.execute(
                "SELECT (SELECT count(*) FROM photos WHERE listing_id=?), "
                "(SELECT count(*) FROM photos WHERE owner=?), (SELECT count(*) FROM photos)",
                (p.listing_id, owner),
            ).fetchone()
            if here >= PER_LISTING or theirs >= PER_OWNER or in_all >= IN_ALL:
                return _no(Reason.OVER_MARKET_LIMIT)
            self._keep(pid, p.listing_id, owner, data)
            return {"ok": True, "reasons": [], "photo": url(pid)}

    def put(self, listing_id: str, owner: str, data: bytes) -> None:
        """The market's own photo of a sample."""
        self._keep(hashlib.sha256(data).hexdigest()[:32], listing_id, owner, data)

    def _keep(self, pid: str, listing_id: str, owner: str, data: bytes) -> None:
        with self.service.lock:
            self.db.execute(
                "INSERT OR IGNORE INTO photos (id, listing_id, owner, data, at) VALUES (?,?,?,?,?)",
                (pid, listing_id, owner, data, self.service.wall().isoformat()),
            )

    def of(self, listing_id: str) -> list[str]:
        with self.service.lock:
            rows = self.db.execute(
                "SELECT id FROM photos WHERE listing_id=? ORDER BY rowid", (listing_id,)
            ).fetchall()
        return [url(i) for (i,) in rows]

    def read(self, photo_id: str) -> bytes | None:
        with self.service.lock:
            row = self.db.execute("SELECT data FROM photos WHERE id=?", (photo_id,)).fetchone()
        return row[0] if row else None

    def remove(self, *, listing_id: str = "", owner: str = "") -> None:
        with self.service.lock:
            self.db.execute("DELETE FROM photos WHERE listing_id=? OR owner=?", (listing_id, owner))

    def forget(self) -> None:
        with self.service.lock:
            old = (self.service.wall() - KEEP).isoformat()
            ids = self.db.execute("SELECT DISTINCT listing_id FROM photos WHERE at < ?", (old,))
            for (lid,) in ids.fetchall():
                if lid not in self.service.exchange.listings:
                    self.db.execute("DELETE FROM photos WHERE listing_id=?", (lid,))


def url(photo_id: str) -> str:
    return f"/photos/{photo_id}.jpg"


def _no(*reasons: Reason) -> dict[str, Any]:
    return {"ok": False, "reasons": [r.value for r in reasons]}
