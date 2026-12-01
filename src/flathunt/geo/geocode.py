"""Free geocoding of UK postcodes via postcodes.io, cached in the database."""

from __future__ import annotations

import json
import logging
import sqlite3

import httpx

from ..db import utcnow

log = logging.getLogger(__name__)

POSTCODES_IO = "https://api.postcodes.io/postcodes/"


def geocode_postcode(conn: sqlite3.Connection, postcode: str, client: httpx.Client | None = None) -> tuple[float, float] | None:
    """Return (lat, lng) for a full postcode, or None. Results are cached forever."""
    pc = (postcode or "").upper().strip()
    if not pc or " " not in pc:
        return None
    row = conn.execute("SELECT lat, lng FROM geocode_cache WHERE query = ?", (pc,)).fetchone()
    if row:
        return (row["lat"], row["lng"]) if row["lat"] is not None else None
    own = client is None
    client = client or httpx.Client(timeout=15)
    try:
        r = client.get(POSTCODES_IO + pc.replace(" ", ""))
        lat = lng = None
        if r.status_code == 200:
            res = r.json().get("result") or {}
            lat, lng = res.get("latitude"), res.get("longitude")
        elif r.status_code != 404:
            log.warning("postcodes.io %s for %s", r.status_code, pc)
            return None
        conn.execute(
            "INSERT OR REPLACE INTO geocode_cache(query, lat, lng, precision, response, fetched_at) VALUES (?,?,?,?,?,?)",
            (pc, lat, lng, "postcode", json.dumps({"status": r.status_code}), utcnow()),
        )
        conn.commit()
        return (lat, lng) if lat is not None else None
    except httpx.HTTPError as exc:
        log.warning("postcodes.io error for %s: %s", pc, exc)
        return None
    finally:
        if own:
            client.close()
