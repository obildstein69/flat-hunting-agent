"""Fill gaps with Claude (when enabled), within the spend cap.

Only flats that pass the hard limits and look promising are sent to Claude:
  - Haiku reads the listing text when rent, size or floor is still missing
  - Sonnet looks at photos and the floor plan once a flat scores 6+ without it
"""

from __future__ import annotations

import json
import logging
import sqlite3

from . import ai
from .db import dumps, utcnow
from .models import ESTIMATED, INFERRED
from .normalise import parse_floor

log = logging.getLogger(__name__)


def _record(conn: sqlite3.Connection, pid: int, field: str, value, evidence: str, origin: str) -> None:
    conn.execute(
        "INSERT INTO assessments(property_id, field, value, evidence, origin, created_at) VALUES (?,?,?,?,?,?)",
        (pid, field, json.dumps(value), evidence, origin, utcnow()),
    )


def _latest_text(conn: sqlite3.Connection, pid: int) -> str:
    row = conn.execute(
        """SELECT s.data FROM listing_snapshots s JOIN listings l ON l.id = s.listing_id
           WHERE l.property_id = ? ORDER BY s.id DESC LIMIT 1""",
        (pid,),
    ).fetchone()
    if not row:
        return ""
    d = json.loads(row["data"])
    return f"{d.get('title', '')}\n{d.get('address', '')}\n{d.get('description', '')}"


def enrich(conn: sqlite3.Connection, property_ids: list[int], prelim_scores: dict[int, float]) -> list[int]:
    """Returns the ids whose facts changed (to be re-scored)."""
    if not ai.enabled():
        return []
    changed: list[int] = []
    for pid in property_ids:
        prop = conn.execute("SELECT * FROM properties WHERE id = ?", (pid,)).fetchone()
        facts = json.loads(prop["facts"] or "{}")
        done = {r["field"] for r in conn.execute("SELECT DISTINCT field FROM assessments WHERE property_id = ?", (pid,))}
        updated = False
        try:
            if "ai_extract" not in done and any(facts.get(k) is None for k in ("rent_pcm", "size_sqm", "floor")):
                out = ai.extract_listing(conn, _latest_text(conn, pid))
                _record(conn, pid, "ai_extract", out, INFERRED, ai.HAIKU)
                for k in ("rent_pcm", "size_sqm", "bedrooms", "furnishing", "available_from"):
                    if facts.get(k) is None and out.get(k) is not None:
                        facts[k], facts[f"{k}_evidence"] = out[k], INFERRED
                if facts.get("floor") is None and out.get("floor"):
                    facts["floor"] = parse_floor(f"{out['floor']} floor") or out["floor"]
                    facts["floor_evidence"] = INFERRED
                feats = set(facts.get("features") or [])
                for k in ("porter", "lift", "south_facing", "short_let"):
                    if out.get(k):
                        feats.add(k)
                if out.get("landlord"):
                    facts["landlord_name"], facts["landlord_name_evidence"] = out["landlord"], INFERRED
                facts["features"] = sorted(feats)
                updated = True
            if "ai_media" not in done and prelim_scores.get(pid, 0) >= 6.0:
                photos = [r["url"] for r in conn.execute(
                    "SELECT url FROM media WHERE property_id = ? AND kind = 'photo' ORDER BY id LIMIT 6", (pid,))]
                plans = [r["url"] for r in conn.execute(
                    "SELECT url FROM media WHERE property_id = ? AND kind = 'floorplan' ORDER BY id LIMIT 1", (pid,))]
                if photos:
                    out = ai.assess_media(conn, photos, plans)
                    _record(conn, pid, "ai_media", out, ESTIMATED, ai.SONNET)
                    facts["ai_quality"] = out["quality"]
                    facts["ai_notes"] = out["notes"]
                    facts["ai_aspect"] = out.get("aspect")
                    if out.get("size_sqm_from_floorplan") and facts.get("size_sqm_evidence") != "stated":
                        facts["size_sqm"], facts["size_sqm_evidence"] = out["size_sqm_from_floorplan"], INFERRED
                        facts["size_source"] = "floor plan"
                    elif out.get("size_sqm_estimate") and facts.get("size_sqm") is None:
                        facts["size_sqm"], facts["size_sqm_evidence"] = out["size_sqm_estimate"], ESTIMATED
                    if out.get("floor_from_floorplan") and facts.get("floor") is None:
                        facts["floor"] = parse_floor(f"{out['floor_from_floorplan']} floor") or out["floor_from_floorplan"]
                        facts["floor_evidence"] = INFERRED
                    if out.get("aspect") and "south" in out["aspect"].lower():
                        facts["features"] = sorted(set(facts.get("features") or []) | {"south_facing"})
                    updated = True
        except ai.SpendCapReached as exc:
            log.info("AI skipped: %s", exc)
            break
        except Exception as exc:
            log.warning("AI enrichment failed for %s: %s", pid, exc)
            continue
        if updated:
            conn.execute(
                "UPDATE properties SET facts = ?, size_sqm = ?, floor = ?, last_seen_at = ? WHERE id = ?",
                (dumps(facts), facts.get("size_sqm"), facts.get("floor"), utcnow(), pid),
            )
            conn.commit()
            changed.append(pid)
    return changed
