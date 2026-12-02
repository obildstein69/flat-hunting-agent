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


NOMINATIM = "https://nominatim.openstreetmap.org/search"
_last_call = [0.0]


def geocode_street(conn: sqlite3.Connection, street: str, district: str, user_agent: str) -> tuple[float, float] | None:
    """Middle of a named street in a postcode district, from OpenStreetMap (free, cached forever).

    Portal alert emails give 'Hunter Street, London, WC1N' but no map position; the street
    is enough to check the search area and the distance to Tube lines and main roads.
    Nominatim allows one request a second with an identifying User-Agent.
    """
    import time

    if not street or not district:
        return None
    key = f"street:{street.lower()}|{district.upper()}"
    row = conn.execute("SELECT lat, lng FROM geocode_cache WHERE query = ?", (key,)).fetchone()
    if row:
        return (row["lat"], row["lng"]) if row["lat"] is not None else None
    wait = 1.1 - (time.monotonic() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.monotonic()
    try:
        r = httpx.get(NOMINATIM, params={"q": f"{street}, London {district.upper()}", "format": "json", "limit": 1,
                                          "countrycodes": "gb", "viewbox": "-0.20,51.54,-0.09,51.49", "bounded": 1},
                      headers={"User-Agent": user_agent}, timeout=15)
        res = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("street geocoding failed: %s", type(exc).__name__)
        return None
    if res is None:
        return None
    lat, lng = (float(res[0]["lat"]), float(res[0]["lon"])) if res else (None, None)
    conn.execute(
        "INSERT OR REPLACE INTO geocode_cache(query, lat, lng, precision, response, fetched_at) VALUES (?,?,?,?,?,?)",
        (key, lat, lng, "street", json.dumps({"found": bool(res)}), utcnow()),
    )
    conn.commit()
    return (lat, lng) if lat is not None else None
