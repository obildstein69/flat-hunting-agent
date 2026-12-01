"""Matching a new advert to a flat already in the database.

The same flat is often advertised on 3-6 sites. Rules, strongest first:
  1. same source and external id            -> same listing
  2. same normalised address with a number   -> confidence 0.95
  3. lead photo perceptual hash within 5 bits -> confidence 0.90
  4. within 30 m, same bedrooms, size within 6% (or rent within 5% if no size) -> 0.85
  5. same street and district, same bedrooms, rent within 3%, size compatible -> 0.70
Anything weaker creates a new property.
"""

from __future__ import annotations

import io
import logging
import re
import sqlite3
from dataclasses import dataclass

from PIL import Image

from .geo.boundary import haversine_m

log = logging.getLogger(__name__)


@dataclass
class Match:
    property_id: int | None
    method: str
    confidence: float


def _close(a: float | None, b: float | None, tol: float) -> bool | None:
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return abs(a - b) / max(a, b) <= tol


def dhash(image_bytes: bytes, size: int = 8) -> str:
    """64-bit difference hash, robust to resizing and recompression."""
    img = Image.open(io.BytesIO(image_bytes)).convert("L").resize((size + 1, size), Image.LANCZOS)
    px = list(img.getdata())
    bits = 0
    for row in range(size):
        for col in range(size):
            left = px[row * (size + 1) + col]
            right = px[row * (size + 1) + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return f"{bits:016x}"


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def find_match(
    conn: sqlite3.Connection,
    *,
    source_id: str,
    external_id: str,
    address_key: str,
    street: str,
    district: str,
    lat: float | None,
    lng: float | None,
    precise_location: bool,
    bedrooms: int | None,
    size_sqm: float | None,
    rent_pcm: float | None,
    photo_hash: str | None = None,
) -> Match:
    row = conn.execute(
        "SELECT property_id FROM listings WHERE source_id = ? AND external_id = ?",
        (source_id, external_id),
    ).fetchone()
    if row:
        return Match(row["property_id"], "same_listing", 1.0)

    # 2. Exact address, only when it includes a house or flat number
    street_part = address_key.rsplit(" ", 1)[0] if district and address_key.endswith(district.lower()) else address_key
    if address_key and re.search(r"\b\d+[a-z]?\b", street_part) and district:
        row = conn.execute(
            "SELECT id, bedrooms, lat, lng, location_precision FROM properties WHERE address_key = ? AND district = ?",
            (address_key, district),
        ).fetchone()
        far = (row is not None and precise_location and lat is not None and row["location_precision"] == "exact"
               and haversine_m(lat, lng, row["lat"], row["lng"]) > 60)
        if row and not far and (bedrooms is None or row["bedrooms"] is None or row["bedrooms"] == bedrooms):
            return Match(row["id"], "address", 0.95)

    # 3. Photo hash
    if photo_hash:
        for r in conn.execute("SELECT property_id, dhash FROM media WHERE dhash IS NOT NULL AND kind = 'photo'"):
            if r["property_id"] and hamming(photo_hash, r["dhash"]) <= 5:
                return Match(r["property_id"], "photo", 0.90)

    # 4. Location and attributes
    if precise_location and lat is not None and lng is not None:
        dlat, dlng = 0.0004, 0.0007  # ~45 m box, refined by haversine below
        cands = conn.execute(
            """SELECT id, lat, lng, bedrooms, size_sqm, current_rent_pcm FROM properties
               WHERE location_precision = 'exact' AND lat BETWEEN ? AND ? AND lng BETWEEN ? AND ?""",
            (lat - dlat, lat + dlat, lng - dlng, lng + dlng),
        ).fetchall()
        for r in cands:
            if haversine_m(lat, lng, r["lat"], r["lng"]) > 30:
                continue
            if bedrooms is not None and r["bedrooms"] is not None and bedrooms != r["bedrooms"]:
                continue
            size_ok = _close(size_sqm, r["size_sqm"], 0.06)
            rent_ok = _close(rent_pcm, r["current_rent_pcm"], 0.05)
            if size_ok or (size_ok is None and rent_ok):
                return Match(r["id"], "geo_attributes", 0.85)

    # 5. Street, district and attributes
    if street and district and bedrooms is not None and rent_pcm:
        cands = conn.execute(
            """SELECT id, bedrooms, size_sqm, current_rent_pcm, lat, lng, location_precision FROM properties
               WHERE street = ? AND district = ? AND bedrooms = ?""",
            (street, district, bedrooms),
        ).fetchall()
        for r in cands:
            if not _close(rent_pcm, r["current_rent_pcm"], 0.03):
                continue
            if (precise_location and lat is not None and r["location_precision"] == "exact"
                    and haversine_m(lat, lng, r["lat"], r["lng"]) > 60):
                continue  # same street but clearly different buildings
            if _close(size_sqm, r["size_sqm"], 0.06) is False:
                continue
            return Match(r["id"], "street_attributes", 0.70)

    return Match(None, "new", 1.0)
