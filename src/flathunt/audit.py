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
    out.extend(_emails(conn))
    out.extend(_funnel(conn))
    out.extend(_diagnose(conn))
    return "\n".join(out)


def _emails(conn: sqlite3.Connection) -> list[str]:
    """Portal alert emails read, per sender domain (no subjects: they contain names)."""
    out = ["\n== Portal alert emails =="]
    rows = conn.execute(
        """SELECT substr(sender, instr(sender, '@') + 1) AS dom, COUNT(*) AS n,
                  SUM(listings_found) AS found, SUM(listings_found = 0) AS empty, MAX(received_at) AS last
           FROM processed_emails GROUP BY dom ORDER BY n DESC""").fetchall()
    if not rows:
        out.append("  none read yet")
    for r in rows:
        out.append(f"  {r['dom']}: {r['n']} emails, {r['found'] or 0} listings, {r['empty'] or 0} with none found, last {r['last']}")
    return out


def _funnel(conn: sqlite3.Connection) -> list[str]:
    """Where in-area flats drop out: ruled out (and why), below the bar, or shared."""
    from .scoring import worth_sharing

    rows = conn.execute(
        """SELECT p.id, p.boundary_status, s.total, s.confidence, s.flags FROM properties p
           JOIN scores s ON s.id = (SELECT MAX(id) FROM scores WHERE property_id = p.id)
           WHERE p.boundary_status IN ('inside', 'near_edge', 'possible', 'unknown')
           AND (p.current_status NOT IN ('let_agreed', 'removed') OR p.current_status IS NULL)""").fetchall()
    reasons: Counter = Counter()
    shared = below = 0
    bands: Counter = Counter()
    for r in rows:
        flags = json.loads(r["flags"] or "{}")
        hard = flags.get("hard_fail") or []
        if hard:
            for h in hard:
                reasons[h.split(":")[0].split("(")[0].strip()[:60]] += 1
            continue
        bands[int(r["total"] or 0)] += 1
        if worth_sharing(r["total"], r["confidence"]):
            shared += 1
        else:
            below += 1
    where = Counter(r["boundary_status"] for r in rows)
    out = [f"\n== Live flats inside the area: {len(rows)} ==",
           "  location: " + ", ".join(f"{k} {v}" for k, v in where.most_common()) + " (possible = only the postcode district is known)",
           f"  shared (above the bar): {shared}, rated but below the bar: {below}, ruled out: {sum(1 for r in rows if (json.loads(r['flags'] or '{}').get('hard_fail')))}",
           "  ratings of the rest: " + ", ".join(f"{k}-{k + 1}: {v}" for k, v in sorted(bands.items()))]
    out += [f"  ruled out - {k}: {v}" for k, v in reasons.most_common(12)]
    return out


def _diagnose(conn: sqlite3.Connection, days: int = 7) -> list[str]:
    """Why few flats reach Telegram: flow per day, floor plan reading, near misses."""
    from datetime import datetime, timedelta, timezone

    from .scoring import SHARE_MIN, worth_sharing

    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    out = [f"\n== Last {days} days =="]
    for r in conn.execute(
        """SELECT substr(first_seen_at, 1, 10) AS d, source_id, COUNT(*) AS n FROM listings
           WHERE first_seen_at >= ? GROUP BY d, source_id ORDER BY d, source_id""", (since,)):
        out.append(f"  new listings {r['d']} {r['source_id']}: {r['n']}")
    for r in conn.execute(
        """SELECT substr(sent_at, 1, 10) AS d, kind, COUNT(*) AS n FROM notifications
           WHERE sent_at >= ? GROUP BY d, kind ORDER BY d""", (since,)):
        out.append(f"  telegram {r['d']} {r['kind']}: {r['n']}")
    ocr = conn.execute(
        """SELECT COUNT(*) AS n, SUM(value NOT IN ('null', '') AND value IS NOT NULL) AS ok
           FROM assessments WHERE field = 'floorplan_ocr'""").fetchone()
    out.append(f"  floor plans read: {ocr['n']}, size found in {ocr['ok'] or 0}")
    ai = conn.execute("SELECT field, COUNT(*) AS n FROM assessments WHERE field LIKE 'ai_%' GROUP BY field").fetchall()
    out.append("  AI checks: " + (", ".join(f"{r['field']} {r['n']}" for r in ai) or "none"))

    rows = conn.execute(
        """SELECT p.id, p.address, p.size_sqm, p.bedrooms, p.facts, p.boundary_status, s.total, s.confidence, s.sub_scores, s.flags,
                  (SELECT source_id FROM listings WHERE property_id = p.id ORDER BY id LIMIT 1) AS src
           FROM properties p JOIN scores s ON s.id = (SELECT MAX(id) FROM scores WHERE property_id = p.id)
           WHERE p.boundary_status IN ('inside', 'near_edge', 'possible', 'unknown')
           AND (p.current_status NOT IN ('let_agreed', 'removed') OR p.current_status IS NULL)""").fetchall()
    size_fail: Counter = Counter()
    rent_band: Counter = Counter()
    near = []
    for r in rows:
        flags = json.loads(r["flags"] or "{}")
        hard = flags.get("hard_fail") or []
        facts = json.loads(r["facts"] or "{}")
        for h in hard:
            if "sqm" in h or "size" in h:
                ev = facts.get("size_sqm_evidence") or "none"
                size_fail[f"{r['src']} / size {ev} / {r['bedrooms']} bed"] += 1
            if h.startswith("rent"):
                rent = facts.get("rent_pcm") or 0
                rent_band["£3,900-4,250" if rent <= 4250 else "£4,250-5,000" if rent <= 5000 else "over £5,000"] += 1
        if not hard and not worth_sharing(r["total"], r["confidence"]):
            near.append(r)
    out.append("  ruled out on size, by source / how size is known / bedrooms:")
    out += [f"    {k}: {v}" for k, v in size_fail.most_common(15)]
    out.append("  ruled out on rent: " + ", ".join(f"{k} {v}" for k, v in rent_band.most_common()))
    out.append(f"  rated but under {SHARE_MIN}: {len(near)}")
    for r in sorted(near, key=lambda r: -(r["total"] or 0))[:12]:
        subs = json.loads(r["sub_scores"] or "{}")
        weak = ", ".join(f"{k} {v:g}" for k, v in sorted(subs.items(), key=lambda kv: kv[1])[:3])
        out.append(f"    {r['total']:.1f} {r['confidence']} {r['src']} {r['bedrooms']} bed {r['size_sqm'] or '?'} sqm "
                   f"{r['boundary_status']} - weakest: {weak}")
    return out


def lookup(conn: sqlite3.Connection, ids: list[str]) -> str:
    """Trace listings by portal id: what was read, how it was rated, what was sent."""
    out = []
    for lid in ids:
        rows = conn.execute("SELECT * FROM listings WHERE external_id = ? OR url LIKE ?", (lid, f"%{lid}%")).fetchall()
        if not rows:
            out.append(f"{lid}: never seen")
            continue
        for l in rows:
            p = conn.execute("SELECT * FROM properties WHERE id = ?", (l["property_id"],)).fetchone()
            facts = json.loads(p["facts"] or "{}")
            out.append(f"{lid}: listing {l['source_id']} first seen {l['first_seen_at']} status {l['status']} rent {l['rent_pcm']} -> flat #{p['id']}")
            out.append(f"  address {p['address']} | boundary {p['boundary_status']} ({p['location_precision']}) | "
                       f"beds {p['bedrooms']} size {p['size_sqm']} ({facts.get('size_sqm_evidence')}) floor {p['floor']} | status {p['current_status']}")
            others = conn.execute("SELECT source_id, external_id FROM listings WHERE property_id = ? AND id != ?", (p["id"], l["id"])).fetchall()
            if others:
                out.append("  also listed as: " + ", ".join(f"{o['source_id']} {o['external_id']}" for o in others))
            for s_ in conn.execute("SELECT total, confidence, flags, created_at FROM scores WHERE property_id = ? ORDER BY id DESC LIMIT 3", (p["id"],)):
                f = json.loads(s_["flags"] or "{}")
                out.append(f"  score {s_['total']} {s_['confidence']} at {s_['created_at']} ruled out: {f.get('hard_fail') or 'no'} flags: {f.get('flags')}")
            for n_ in conn.execute("SELECT kind, score, sent_at FROM notifications WHERE property_id = ?", (p["id"],)):
                out.append(f"  sent {n_['kind']} {n_['score']} at {n_['sent_at']}")
            fb = conn.execute("SELECT label, reason FROM feedback WHERE property_id = ?", (p["id"],)).fetchall()
            if fb:
                out.append("  feedback: " + ", ".join(f"{r['label']} {r['reason'] or ''}" for r in fb))
    return "\n".join(out)
