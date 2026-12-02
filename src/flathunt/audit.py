"""Data quality report: how often each fact behind the rating is found, per source.

`flathunt audit` prints counts and a few sample listings per source (public
listing data only: no messages, contacts or personal details), so it is safe
in a public GitHub Actions log.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict

FIELDS = ["rent", "size", "bedrooms", "floor", "exact_location", "available_from", "status", "landlord_or_agent",
          "photos", "floorplans", "agent_email", "agent_phone", "description"]


def _facts(d: dict) -> dict[str, bool]:
    raw = d.get("raw") or {}
    return {
        "rent": bool(d.get("rent_pcm")),
        "size": bool(d.get("size_sqm") or d.get("size_sqft")),
        "bedrooms": d.get("bedrooms") is not None,
        "floor": bool(d.get("floor")),
        "exact_location": d.get("lat") is not None,
        "available_from": bool(d.get("available_from")),
        "status": (d.get("status") or "unknown") != "unknown",
        "landlord_or_agent": bool(d.get("landlord_name") or d.get("agent_name")),
        "photos": bool(d.get("image_urls")),
        "floorplans": bool(d.get("floorplan_urls")),
        "agent_email": bool(raw.get("agent_emails")),
        "agent_phone": bool(raw.get("agent_phones")),
        "description": len(d.get("description") or "") > 200,
    }


def report(conn: sqlite3.Connection, samples: int = 4) -> str:
    rows = conn.execute(
        """SELECT l.source_id, l.url, l.status AS lstatus, p.boundary_status, p.facts, s.data
           FROM listings l JOIN properties p ON p.id = l.property_id
           JOIN listing_snapshots s ON s.id = (SELECT MAX(id) FROM listing_snapshots WHERE listing_id = l.id)
           WHERE l.status != 'removed'"""
    ).fetchall()
    by_src: dict[str, list] = defaultdict(list)
    for r in rows:
        by_src[r["source_id"]].append(r)
    out = [f"{len(rows)} live listings, {conn.execute('SELECT COUNT(*) FROM properties').fetchone()[0]} flats"]
    for src, items in sorted(by_src.items()):
        inside = [r for r in items if r["boundary_status"] in ("inside", "near_edge")]
        c: Counter = Counter()
        suspicious = []
        for r in inside:
            d = json.loads(r["data"])
            for k, v in _facts(d).items():
                c[k] += v
            rent = d.get("rent_pcm")
            if rent and not (1500 <= rent <= 25000):
                suspicious.append(f"rent £{rent:,.0f} pcm: {r['url']}")
            size = d.get("size_sqm")
            beds = d.get("bedrooms")
            if size and beds and (size / max(beds, 1) < 15 or size / max(beds, 1) > 90):
                suspicious.append(f"{size:.0f} sqm for {beds} bed: {r['url']}")
        n = max(len(inside), 1)
        out.append(f"\n== {src}: {len(items)} live, {len(inside)} inside the area ==")
        out.append("  " + ", ".join(f"{k} {c[k] * 100 // n}%" for k in FIELDS))
        ev = Counter((json.loads(r["facts"] or "{}").get("size_sqm_evidence") or "none") for r in inside)
        out.append("  size evidence (merged): " + ", ".join(f"{k} {v}" for k, v in ev.most_common()))
        for s_ in suspicious[:5]:
            out.append("  CHECK " + s_)
        for r in (inside or items)[:samples]:
            d = json.loads(r["data"])
            out.append(f"  sample {r['url']}\n    rent_pcm={d.get('rent_pcm')} rent_pw={d.get('rent_pw')} size_sqm={d.get('size_sqm')} "
                       f"beds={d.get('bedrooms')} floor={d.get('floor')} avail={d.get('available_from')} status={d.get('status')} "
                       f"agent={d.get('agent_name')} photos={len(d.get('image_urls') or [])} plans={len(d.get('floorplan_urls') or [])}")
    plan_no_size = conn.execute(
        """SELECT COUNT(*) FROM properties p WHERE p.size_sqm IS NULL
           AND EXISTS (SELECT 1 FROM media m WHERE m.property_id = p.id AND m.kind = 'floorplan')""").fetchone()[0]
    out.append(f"\nFlats with no size but a floor plan (to be read): {plan_no_size}")
    return "\n".join(out)
