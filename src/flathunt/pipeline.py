"""Ingest collector output: locate, check boundary, deduplicate, store, emit events."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from . import normalise as n
from .db import dumps, upsert_organisation, utcnow
from .dedup import find_match
from .geo.boundary import EDGWARE_BUFFER, OUTSIDE, POSSIBLE, UNKNOWN, Boundary, BoundaryResult
from .models import ESTIMATED, INFERRED, STATED, ListingCandidate

log = logging.getLogger(__name__)

EVIDENCE_RANK = {STATED: 3, INFERRED: 2, ESTIMATED: 1, None: 0}
LOCATION_RANK = {"exact": 3, "postcode": 2, "street": 2, "district": 1, "unknown": 0, None: 0}

SNAPSHOT_FIELDS = ("rent_pcm", "status", "available_from", "furnishing", "size_sqm", "bedrooms", "floor", "title")


@dataclass
class IngestStats:
    seen: int = 0
    new_properties: int = 0
    new_listings: int = 0
    changed: int = 0
    events: list[tuple[str, int]] = field(default_factory=list)


@dataclass
class Located:
    lat: float | None
    lng: float | None
    precision: str
    district: str
    boundary: BoundaryResult


def locate(
    c: ListingCandidate, boundary: Boundary, criteria: dict, geocoder: Callable[[str], tuple[float, float] | None] | None,
    street_geocoder: Callable[[str, str], tuple[float, float] | None] | None = None,
) -> Located:
    district = n.find_district(c.postcode) or n.find_district(c.address) or n.find_district(c.title)
    if c.lat is not None and c.lng is not None:
        return Located(c.lat, c.lng, "exact", district, boundary.check(c.lat, c.lng))
    if c.postcode and geocoder:
        pt = geocoder(c.postcode)
        if pt:
            res = boundary.check(*pt)
            res.flags.append("location_postcode_centroid")
            return Located(pt[0], pt[1], "postcode", district, res)
    street = n.street_name(c.address) or n.street_name(c.title)
    if street and district and street_geocoder:
        pt = street_geocoder(street, district)
        if pt:
            res = boundary.check(*pt)
            res.flags.append("location_street")
            return Located(pt[0], pt[1], "street", district, res)
    if district:
        return Located(None, None, "district", district, boundary.check_district(district, criteria["location"]))
    return Located(None, None, "unknown", "", BoundaryResult(UNKNOWN, flags=["location_unknown"]))


def phase1_verdict(facts: dict[str, Any], boundary_status: str, flags: list[str], criteria: dict) -> tuple[str, list[str]]:
    """Hard-limit check only. Phase 2 replaces this with the full score."""
    reasons: list[str] = []
    rejected = False
    rent = facts.get("rent_pcm")
    if rent is not None and rent > criteria["budget"]["max_rent_pcm"]:
        reasons.append(f"rent £{rent:,.0f} pcm above £{criteria['budget']['max_rent_pcm']:,}")
        rejected = True
    if boundary_status == OUTSIDE:
        reasons.append("outside search area")
        rejected = True
    if boundary_status == EDGWARE_BUFFER:
        reasons.append(f"within {criteria['location']['edgware_road_buffer_m']} m of Edgware Road")
        rejected = True
    size = facts.get("size_sqm")
    if size is not None and facts.get("size_sqm_evidence") == STATED and size < criteria["size"]["min_sqm"]:
        reasons.append(f"{size:.0f} sqm below {criteria['size']['min_sqm']} sqm")
        rejected = True
    beds = facts.get("bedrooms")
    if beds is not None and beds < criteria["bedrooms"]["min"]:
        reasons.append("studio")
        rejected = True
    if "short_let" in (facts.get("features") or []):
        reasons.append("short let or serviced")
        rejected = True
    if facts.get("status") in ("let_agreed", "removed"):
        reasons.append(f"status {facts['status']}")
        rejected = True
    if rejected:
        return "rejected", reasons
    missing = []
    if size is None:
        missing.append("size unknown")
    if boundary_status in (UNKNOWN, POSSIBLE):
        missing.append("exact location unknown")
    if rent is None:
        missing.append("rent unknown")
    if missing:
        return "needs_info", missing + flags
    return "candidate", flags


def _content_hash(c: ListingCandidate) -> str:
    payload = {k: getattr(c, k) for k in SNAPSHOT_FIELDS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _merge_facts(existing: dict[str, Any], c: ListingCandidate) -> dict[str, Any]:
    """Keep the best-evidenced value of each field across all adverts of a flat."""
    facts = dict(existing)
    for name in ("rent_pcm", "rent_pw", "bedrooms", "bathrooms", "size_sqm", "size_sqft", "floor",
                 "furnishing", "available_from", "address", "postcode", "agent_name", "landlord_name"):
        value = getattr(c, name)
        if value in (None, "", []):
            continue
        ev = c.evidence.get(name, INFERRED)
        old_ev = facts.get(f"{name}_evidence")
        # Rent and availability follow the latest advert; other facts keep the best evidence
        if name in ("rent_pcm", "rent_pw", "available_from") or EVIDENCE_RANK.get(ev, 0) >= EVIDENCE_RANK.get(old_ev, 0):
            facts[name] = value
            facts[f"{name}_evidence"] = ev
    feats = set(facts.get("features") or []) | set(c.features or [])
    facts["features"] = sorted(feats)
    facts["status"] = c.status
    return facts


def ensure_source(conn: sqlite3.Connection, source_id: str, channel: str) -> None:
    if conn.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone():
        return
    portal = source_id.replace("_email", "")
    org = upsert_organisation(conn, portal.capitalize() if portal != "onthemarket" else "OnTheMarket", "portal")
    conn.execute(
        "INSERT INTO sources(id, name, kind, organisation_id, interval_minutes, enabled) VALUES (?,?,?,?,?,0)",
        (source_id, f"{portal} alert emails", channel, org, 0),
    )


def _event(conn: sqlite3.Connection, stats: IngestStats, property_id: int, listing_id: int | None, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO events(property_id, listing_id, kind, detail, created_at) VALUES (?,?,?,?,?)",
        (property_id, listing_id, kind, dumps(detail), utcnow()),
    )
    stats.events.append((kind, property_id))


# Facts some runs read from a detail page and others don't (index-only runs):
# keep the last known value so the listing doesn't look changed every run.
_CARRY = ("description", "floor", "available_from", "furnishing", "floorplan_urls", "size_sqm", "size_sqft", "bathrooms")
_CARRY_RAW = ("agent_emails", "agent_phones", "agent_whatsapp", "detail_fetched")


def _carry_forward(conn: sqlite3.Connection, listing_id: int, c: ListingCandidate) -> None:
    row = conn.execute("SELECT data FROM listing_snapshots WHERE listing_id = ? ORDER BY id DESC LIMIT 1", (listing_id,)).fetchone()
    if not row:
        return
    old = json.loads(row["data"])
    for k in _CARRY:
        if not getattr(c, k, None) and old.get(k):
            setattr(c, k, old[k])
            if old.get("evidence", {}).get(k):
                c.evidence.setdefault(k, old["evidence"][k])
    if len(old.get("image_urls") or []) > len(c.image_urls or []):
        c.image_urls = old["image_urls"]
    feats = set(c.features or []) | set(old.get("features") or [])
    c.features = sorted(feats)
    for k in _CARRY_RAW:
        if k in (old.get("raw") or {}) and k not in c.raw:
            c.raw[k] = old["raw"][k]


def ingest(
    conn: sqlite3.Connection,
    c: ListingCandidate,
    boundary: Boundary,
    criteria: dict,
    stats: IngestStats,
    geocoder: Callable[[str], tuple[float, float] | None] | None = None,
    photo_hasher: Callable[[str], str | None] | None = None,
    street_geocoder: Callable[[str, str], tuple[float, float] | None] | None = None,
) -> int:
    """Store one candidate. Returns the property id."""
    now = utcnow()
    stats.seen += 1
    ensure_source(conn, c.source_id, c.channel)
    loc = locate(c, boundary, criteria, geocoder, street_geocoder)
    street = n.street_name(c.address) or n.street_name(c.title)
    akey = n.address_key(c.address, c.postcode or loc.district)

    existing_listing = conn.execute(
        "SELECT * FROM listings WHERE source_id = ? AND external_id = ?", (c.source_id, c.external_id)
    ).fetchone()

    if existing_listing is not None:
        _carry_forward(conn, existing_listing["id"], c)

    photo_hash = None
    if existing_listing is None and photo_hasher and c.image_urls:
        photo_hash = photo_hasher(c.image_urls[0])

    match = find_match(
        conn, source_id=c.source_id, external_id=c.external_id, address_key=akey, street=street,
        district=loc.district, lat=loc.lat, lng=loc.lng, precise_location=loc.precision == "exact",
        bedrooms=c.bedrooms, size_sqm=c.size_sqm, rent_pcm=c.rent_pcm, photo_hash=photo_hash,
    )

    landlord_id = upsert_organisation(conn, c.landlord_name, "estate") if c.landlord_name else None
    agent_id = upsert_organisation(conn, c.agent_name, "agency") if c.agent_name else None

    if match.property_id is None:
        facts = _merge_facts({}, c)
        verdict, reasons = phase1_verdict(facts, loc.boundary.status, loc.boundary.flags + _floor_flags(facts, criteria), criteria)
        cur = conn.execute(
            """INSERT INTO properties(address, address_key, street, postcode, district, lat, lng, location_precision,
                 boundary_status, boundary_zone, floor, size_sqm, bedrooms, bathrooms, landlord_org_id,
                 managing_agent_org_id, first_seen_at, last_seen_at, current_rent_pcm, current_status,
                 phase1_verdict, phase1_reasons, facts)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (c.address, akey, street, c.postcode, loc.district, loc.lat, loc.lng, loc.precision,
             loc.boundary.status, loc.boundary.zone, c.floor, c.size_sqm, c.bedrooms, c.bathrooms, landlord_id,
             agent_id, now, now, c.rent_pcm, c.status, verdict, dumps(reasons), dumps(facts)),
        )
        property_id = int(cur.lastrowid)
        stats.new_properties += 1
        _event(conn, stats, property_id, None, "new_property", {"verdict": verdict, "source": c.source_id})
    else:
        property_id = match.property_id
        prop = conn.execute("SELECT * FROM properties WHERE id = ?", (property_id,)).fetchone()
        facts = _merge_facts(json.loads(prop["facts"] or "{}"), c)
        better_loc = LOCATION_RANK[loc.precision] > LOCATION_RANK.get(prop["location_precision"], 0)
        lat, lng, prec = (loc.lat, loc.lng, loc.precision) if better_loc else (prop["lat"], prop["lng"], prop["location_precision"])
        bstatus, bzone, bflags = (loc.boundary.status, loc.boundary.zone, loc.boundary.flags) if better_loc else (
            prop["boundary_status"], prop["boundary_zone"], [])
        if not better_loc:
            bflags = [f for f in json.loads(prop["phase1_reasons"] or "[]") if f in (
                "near_boundary_edge", "just_outside_boundary", "extended_area", "near_edgware_road",
                "location_postcode_centroid", "location_district_only", "district_partly_outside")]
        verdict, reasons = phase1_verdict(facts, bstatus, bflags + _floor_flags(facts, criteria), criteria)
        conn.execute(
            """UPDATE properties SET last_seen_at = ?, lat = ?, lng = ?, location_precision = ?, boundary_status = ?,
                 boundary_zone = ?, district = COALESCE(NULLIF(district, ''), ?), street = COALESCE(NULLIF(street, ''), ?),
                 postcode = COALESCE(NULLIF(postcode, ''), ?), floor = ?, size_sqm = ?, bedrooms = ?, bathrooms = ?,
                 landlord_org_id = COALESCE(landlord_org_id, ?), managing_agent_org_id = COALESCE(managing_agent_org_id, ?),
                 current_rent_pcm = ?, current_status = ?, phase1_verdict = ?, phase1_reasons = ?, facts = ?
               WHERE id = ?""",
            (now, lat, lng, prec, bstatus, bzone, loc.district, street, c.postcode, facts.get("floor"),
             facts.get("size_sqm"), facts.get("bedrooms"), facts.get("bathrooms"), landlord_id, agent_id,
             facts.get("rent_pcm"), facts.get("status"), verdict, dumps(reasons), dumps(facts), property_id),
        )

    chash = _content_hash(c)
    if existing_listing is None:
        cur = conn.execute(
            """INSERT INTO listings(property_id, source_id, external_id, url, channel, agent_name, title, first_seen_at,
                 last_seen_at, last_fetched_at, status, rent_pcm, match_method, match_confidence)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (property_id, c.source_id, c.external_id, c.url, c.channel, c.agent_name, c.title, now, now, now,
             c.status, c.rent_pcm, match.method, match.confidence),
        )
        listing_id = int(cur.lastrowid)
        stats.new_listings += 1
        if match.property_id is not None:
            _event(conn, stats, property_id, listing_id, "new_listing",
                   {"source": c.source_id, "match": match.method, "confidence": match.confidence})
    else:
        listing_id = existing_listing["id"]
        old_rent, old_status = existing_listing["rent_pcm"], existing_listing["status"]
        conn.execute(
            "UPDATE listings SET last_seen_at = ?, last_fetched_at = ?, status = ?, rent_pcm = ?, title = ?, url = ? WHERE id = ?",
            (now, now, c.status, c.rent_pcm, c.title, c.url, listing_id),
        )
        if c.rent_pcm and old_rent and abs(c.rent_pcm - old_rent) >= 1:
            _event(conn, stats, property_id, listing_id, "price_change", {"from": old_rent, "to": c.rent_pcm})
        if old_status != c.status and c.status != "unknown":
            kind = "relisted" if old_status in ("let_agreed", "removed") and c.status == "available" else "status_change"
            _event(conn, stats, property_id, listing_id, kind, {"from": old_status, "to": c.status})

    last = conn.execute(
        "SELECT content_hash FROM listing_snapshots WHERE listing_id = ? ORDER BY id DESC LIMIT 1", (listing_id,)
    ).fetchone()
    if last is None or last["content_hash"] != chash:
        conn.execute(
            """INSERT INTO listing_snapshots(listing_id, observed_at, content_hash, status, rent_pcm, available_from, furnishing, data)
               VALUES (?,?,?,?,?,?,?,?)""",
            (listing_id, now, chash, c.status, c.rent_pcm, c.available_from, c.furnishing, dumps(c.to_dict())),
        )
        if last is not None:
            stats.changed += 1

    for kind, urls in (("photo", c.image_urls[:12]), ("floorplan", c.floorplan_urls)):
        for i, url in enumerate(urls):
            conn.execute(
                "INSERT OR IGNORE INTO media(property_id, listing_id, kind, url, dhash, first_seen_at) VALUES (?,?,?,?,?,?)",
                (property_id, listing_id, kind, url, photo_hash if (kind == "photo" and i == 0) else None, now),
            )
    return property_id


def _floor_flags(facts: dict, criteria: dict) -> list[str]:
    floor = facts.get("floor")
    if floor in (criteria.get("flags", {}).get("avoid_floors") or []):
        return [f"floor_{floor}"]
    return []


def touch_seen(conn: sqlite3.Connection, source_id: str, external_ids: set[str]) -> None:
    now = utcnow()
    for ext in external_ids:
        conn.execute("UPDATE listings SET last_seen_at = ? WHERE source_id = ? AND external_id = ?", (now, source_id, ext))


def mark_removed(conn: sqlite3.Connection, source_id: str, seen: set[str], stats: IngestStats) -> int:
    """After a complete run, listings no longer on the source are marked removed."""
    rows = conn.execute(
        "SELECT id, property_id, external_id, status FROM listings WHERE source_id = ? AND status != 'removed'",
        (source_id,),
    ).fetchall()
    count = 0
    for r in rows:
        if r["external_id"] in seen:
            continue
        conn.execute("UPDATE listings SET status = 'removed' WHERE id = ?", (r["id"],))
        _event(conn, stats, r["property_id"], r["id"], "status_change", {"from": r["status"], "to": "removed"})
        live = conn.execute(
            "SELECT COUNT(*) FROM listings WHERE property_id = ? AND status != 'removed'", (r["property_id"],)
        ).fetchone()[0]
        if live == 0:
            conn.execute("UPDATE properties SET current_status = 'removed' WHERE id = ?", (r["property_id"],))
        count += 1
    return count


def needs_detail_fn(conn: sqlite3.Connection) -> Callable[[str, str], bool]:
    """True when a listing's detail page has never been read (new, or collected before details were read)."""
    def fn(source_id: str, external_id: str) -> bool:
        row = conn.execute(
            """SELECT s.data FROM listings l JOIN listing_snapshots s ON s.listing_id = l.id
               WHERE l.source_id = ? AND l.external_id = ? ORDER BY s.id DESC LIMIT 1""", (source_id, external_id)).fetchone()
        return row is None or not (json.loads(row["data"]).get("raw") or {}).get("detail_fetched")

    return fn


def hours_since_fetch_fn(conn: sqlite3.Connection) -> Callable[[str, str], float | None]:
    def fn(source_id: str, external_id: str) -> float | None:
        row = conn.execute(
            "SELECT last_fetched_at FROM listings WHERE source_id = ? AND external_id = ?", (source_id, external_id)
        ).fetchone()
        if not row or not row["last_fetched_at"]:
            return None
        then = datetime.fromisoformat(row["last_fetched_at"])
        return (datetime.now(timezone.utc) - then).total_seconds() / 3600

    return fn
