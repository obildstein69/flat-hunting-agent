"""Phase 2 scoring: hard filters, seven weighted sub-scores (0-10), confidence.

Plain code, so every number is reproducible and explainable. Claude (when
enabled) only supplies extra facts such as quality or floor from photos;
it never computes the score.
"""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from .db import dumps, utcnow
from .geo.transport import Transport, TransportCheck
from .models import ESTIMATED, INFERRED, STATED

RULES_VERSION = "2026-12-01.1"

DEFAULT_WEIGHTS = {
    "landlord": 0.25,
    "quality": 0.20,
    "location": 0.15,
    "value": 0.15,
    "size": 0.10,
    "quietness": 0.10,
    "extras": 0.05,
}

# Monthly council tax by band, 2026/27 approximations (Westminster is among the
# lowest in England, Camden among the higher). Label: estimated.
COUNCIL_TAX_PCM = {
    "westminster": {"A": 58, "B": 68, "C": 78, "D": 88, "E": 107, "F": 127, "G": 146, "H": 205},
    "camden": {"A": 122, "B": 142, "C": 162, "D": 183, "E": 224, "F": 264, "G": 305, "H": 366},
}

QUALITY_CUES = {
    r"\b(?:newly|recently|fully|beautifully) (?:refurbished|renovated)\b": 1.5,
    r"\bhigh[\s-](?:spec|specification)\b": 1.0,
    r"\b(?:wooden|oak|parquet|engineered wood|herringbone) floor": 0.5,
    r"\bunderfloor heating\b": 0.5,
    r"\bair[\s-]con": 0.5,
    r"\b(?:bright|light[\s-]filled|lateral|high ceilings?|double[\s-]height|floor[\s-]to[\s-]ceiling)\b": 0.7,
    r"\b(?:period|georgian|mansion block)\b": 0.4,
    r"\b(?:integrated appliances|miele|gaggenau|bulthaup|bosch|siemens)\b": 0.4,
    r"\b(?:en[\s-]suite|ensuite)\b": 0.4,
    r"\b(?:in need of (?:modernisation|updating)|dated|tired|compact)\b": -1.5,
    r"\bstudent\b|\bhouse ?share\b|\broom to rent\b": -3.0,
}


@dataclass
class ScoreResult:
    total: float
    confidence: str
    sub_scores: dict[str, float]
    reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    hard_fail: list[str] = field(default_factory=list)
    all_in_pcm: float | None = None
    bills: dict[str, Any] = field(default_factory=dict)
    transport: dict[str, Any] = field(default_factory=dict)

    @property
    def show(self) -> bool:
        """Notify only above 5/10; low-confidence flats need 6.5 to avoid false positives."""
        if self.hard_fail:
            return False
        return self.total >= 6.5 if self.confidence == "Low" else self.total > 5.0


def council_for(district: str) -> str:
    d = (district or "").upper()
    return "camden" if d.startswith("WC1") or d == "NW1" else "westminster"


def estimate_bills(size_sqm: float | None, district: str, band: str | None = None) -> dict[str, Any]:
    size = size_sqm or 75.0
    council = council_for(district)
    if not band:
        band = "D" if size < 60 else "E" if size < 85 else "F" if size < 120 else "G"
    ct = COUNCIL_TAX_PCM[council][band]
    energy = round(35 + 1.0 * size)  # electricity + gas, flat in a period or modern block
    water = 35
    broadband = 35
    return {
        "council": council, "band": band, "band_evidence": ESTIMATED if band else STATED,
        "council_tax": ct, "energy": energy, "water": water, "broadband": broadband,
        "total": ct + energy + water + broadband, "evidence": ESTIMATED,
    }


def _lin(x: float, x0: float, y0: float, x1: float, y1: float) -> float:
    if x <= x0:
        return y0
    if x >= x1:
        return y1
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def _floor_number(floor: str | None) -> int | None:
    if floor is None:
        return None
    if floor in ("basement", "lower_ground"):
        return -1
    if floor in ("ground", "raised_ground"):
        return 0
    if floor == "top":
        return 5
    try:
        return int(floor)
    except ValueError:
        return None


def comparable_rent_per_sqm(conn: sqlite3.Connection, district: str, exclude_id: int) -> tuple[float | None, int]:
    rows = conn.execute(
        """SELECT current_rent_pcm / size_sqm AS r FROM properties
           WHERE size_sqm >= 40 AND current_rent_pcm > 0 AND id != ? AND district = ?""",
        (exclude_id, district),
    ).fetchall()
    vals = [r["r"] for r in rows if r["r"]]
    if len(vals) < 5:
        rows = conn.execute(
            "SELECT current_rent_pcm / size_sqm AS r FROM properties WHERE size_sqm >= 40 AND current_rent_pcm > 0 AND id != ?",
            (exclude_id,),
        ).fetchall()
        vals = [r["r"] for r in rows if r["r"]]
    if len(vals) < 5:
        return None, len(vals)
    return statistics.median(vals), len(vals)


def score_property(
    conn: sqlite3.Connection,
    prop: sqlite3.Row,
    criteria: dict,
    transport: Transport,
    weights: dict[str, float] | None = None,
    today: date | None = None,
) -> ScoreResult:
    w = weights or DEFAULT_WEIGHTS
    facts: dict[str, Any] = json.loads(prop["facts"] or "{}")
    reasons: list[str] = []
    flags: list[str] = []
    hard: list[str] = []
    unknowns = 0
    features = set(facts.get("features") or [])
    text = " ".join(
        json.loads(r["data"]).get("description", "")
        for r in conn.execute(
            """SELECT s.data FROM listing_snapshots s JOIN listings l ON l.id = s.listing_id
               WHERE l.property_id = ? ORDER BY s.id DESC LIMIT 3""",
            (prop["id"],),
        )
    ).lower()

    rent = facts.get("rent_pcm")
    size = facts.get("size_sqm")
    size_ev = facts.get("size_sqm_evidence")
    beds = facts.get("bedrooms")
    floor = facts.get("floor")
    district = prop["district"] or ""

    # ---------------- hard filters ----------------
    budget = criteria["budget"]
    bills = estimate_bills(size, district)
    all_in = (rent + bills["total"]) if rent else None
    if rent is not None and rent > budget["max_rent_pcm"]:
        hard.append(f"rent £{rent:,.0f} pcm over £{budget['max_rent_pcm']:,}")
    if all_in is not None and all_in > budget["max_all_in_pcm"]:
        if not hard:
            hard.append(f"estimated all-in £{all_in:,.0f} pcm over £{budget['max_all_in_pcm']:,}")
    if prop["boundary_status"] in ("outside", "edgware_buffer"):
        hard.append("outside search area" if prop["boundary_status"] == "outside" else "within 100 m of Edgware Road")
    if size is not None and size_ev in (STATED, INFERRED) and size < criteria["size"]["min_sqm"]:
        hard.append(f"{size:.0f} sqm under {criteria['size']['min_sqm']} sqm")
    if beds is not None and beds < criteria["bedrooms"]["min"]:
        hard.append("studio")
    if "short_let" in features:
        hard.append("short let or serviced apartment")
    if prop["current_status"] in ("let_agreed", "removed"):
        hard.append(f"no longer available ({prop['current_status']})")

    # ---------------- landlord and management ----------------
    tier = None
    landlord_name = None
    for col in ("landlord_org_id", "managing_agent_org_id"):
        if prop[col]:
            org = conn.execute("SELECT name, tier, kind, quality FROM organisations WHERE id = ?", (prop[col],)).fetchone()
            if org and org["tier"] and (tier is None or org["tier"] < tier):
                tier, landlord_name = org["tier"], org["name"]
    tier1_names = [n.lower() for n in criteria.get("landlords", {}).get("tier1", [])]
    if tier is None and any(n.split()[0] in text for n in tier1_names if n):
        hit = next(n for n in tier1_names if n.split()[0] in text)
        tier, landlord_name = 1, hit.title()
        reasons.append(f"listing mentions {landlord_name} (inferred)")
    if tier == 1:
        s_landlord = 9.5
        reasons.append(f"institutional landlord: {landlord_name}")
    elif tier == 2:
        s_landlord = 7.5
    elif re.search(r"\b(?:managed by|management by) (?:the )?(?:landlord|agent|estate)\b|\bprofessionally managed\b", text):
        s_landlord = 6.0
    else:
        s_landlord = 4.5
        unknowns += 1

    # ---------------- apartment quality ----------------
    s_quality = 5.5
    for pat, delta in QUALITY_CUES.items():
        if re.search(pat, text):
            s_quality += delta
    ai_quality = facts.get("ai_quality")
    if ai_quality is not None:
        s_quality = 0.3 * s_quality + 0.7 * float(ai_quality)
        reasons.append(f"photo assessment {ai_quality}/10")
    s_quality = max(0.0, min(10.0, s_quality))

    # ---------------- location and noise ----------------
    tc: TransportCheck | None = None
    s_location = 6.0
    s_quiet = 6.0
    if prop["lat"] is not None and prop["location_precision"] in ("exact", "postcode"):
        tc = transport.check(prop["lat"], prop["lng"])
        approx = prop["location_precision"] != "exact" or tc.evidence == ESTIMATED
        if tc.main_road_m is not None:
            if tc.main_road_m < 25:
                s_location -= 2.0
                s_quiet -= 3.0
                flags.append(f"on or next to {tc.main_road}")
            elif tc.main_road_m < 60:
                s_location -= 0.8
                s_quiet -= 1.5
            elif tc.main_road_m > 150:
                s_location += 1.5
                s_quiet += 1.5
        if tc.tunnel_m is not None:
            near = 20 if tc.shallow_line else 15
            if tc.tunnel_m < near:
                s_quiet -= 4.0
                flags.append(f"Tube line likely underneath ({tc.tunnel_line}, ~{tc.tunnel_m} m{' approx' if approx else ''})")
            elif tc.tunnel_m < 50:
                s_quiet -= 2.0
                flags.append(f"Tube line close ({tc.tunnel_line}, ~{tc.tunnel_m} m{' approx' if approx else ''})")
            elif tc.tunnel_m < 100:
                s_quiet -= 0.8
            else:
                s_quiet += 1.0
        if prop["boundary_status"] == "near_edge":
            s_location -= 0.7
        if approx:
            unknowns += 0 if prop["location_precision"] == "exact" else 1
    else:
        unknowns += 1
        flags.append("exact location unknown")
    if prop["boundary_zone"] == "covent_garden":
        s_location -= 1.0
        flags.append("Covent Garden (extended area)")
    fl = _floor_number(floor)
    if fl is not None:
        if fl >= 3:
            s_quiet += 1.0
        elif fl <= 0:
            s_quiet -= 1.0
    s_location = max(0.0, min(10.0, s_location))
    s_quiet = max(0.0, min(10.0, s_quiet))

    # ---------------- value for money ----------------
    s_value = 5.0
    if rent and size:
        ref, n_comps = comparable_rent_per_sqm(conn, district, prop["id"])
        if ref is None:
            ref = budget["max_rent_pcm"] / criteria["size"]["min_sqm"] * 0.95  # ~£53/sqm/month reference
        mine = rent / size
        s_value = max(0.0, min(10.0, 5.0 + (ref - mine) / ref * 15))
        reasons.append(f"£{mine:.0f}/sqm/month vs £{ref:.0f} typical")
    else:
        unknowns += 1

    # ---------------- size and layout ----------------
    if size:
        s_size = _lin(size, 70, 5.0, 90, 9.0) if size < 90 else _lin(size, 90, 9.0, 100, 10.0)
        if size < 70:
            s_size = _lin(size, 50, 1.0, 70, 5.0)
    else:
        s_size = 5.0
        flags.append("size unverified")
        unknowns += 1
    if beds and beds >= criteria["bedrooms"].get("preferred", 2):
        s_size = min(10.0, s_size + 1.0)

    # ---------------- extras ----------------
    s_extras = 4.0
    for feat, pts, label in (
        ("porter", 2.0, "porter/concierge"), ("lift", 1.5, "lift"), ("south_facing", 1.5, "south facing"),
        ("motorcycle_parking", 1.0, "motorcycle parking"), ("parking", 0.5, "parking"),
        ("balcony", 0.5, "balcony"), ("terrace", 0.7, "terrace"),
    ):
        if feat in features:
            s_extras += pts
            reasons.append(label)
    if fl is not None and fl >= 3:
        s_extras += 1.5
    if floor in (criteria.get("flags", {}).get("avoid_floors") or []):
        s_extras -= 3.0
        flags.append(f"{floor.replace('_', ' ')} floor")
    if fl is not None and fl >= 2 and "lift" not in features:
        flags.append("no lift mentioned")
    if facts.get("furnishing") in ("unfurnished", "flexible"):
        s_extras += 0.5
    avail = facts.get("available_from")
    mv = criteria.get("move_in", {})
    if avail and avail != "now" and mv:
        if str(mv["earliest"]) <= avail <= str(mv["latest"]):
            s_extras += 1.5
            reasons.append(f"available {avail}, fits move-in window")
    elif avail == "now":
        flags.append("available now (earlier than your move-in)")
    s_extras = max(0.0, min(10.0, s_extras))

    subs = {
        "landlord": round(s_landlord, 1), "quality": round(s_quality, 1), "location": round(s_location, 1),
        "value": round(s_value, 1), "size": round(s_size, 1), "quietness": round(s_quiet, 1), "extras": round(s_extras, 1),
    }
    total = sum(subs[k] * w.get(k, 0) for k in subs) / max(1e-9, sum(w.values()))
    if hard:
        total = 0.0

    verified = sum(
        1 for ok in (
            size_ev == STATED, facts.get("floor_evidence") in (STATED, INFERRED),
            tier is not None, prop["location_precision"] == "exact",
        ) if ok
    )
    confidence = "High" if verified >= 4 else "Medium" if verified >= 2 else "Low"

    return ScoreResult(
        total=round(total, 1), confidence=confidence, sub_scores=subs, reasons=reasons, flags=flags,
        hard_fail=hard, all_in_pcm=round(all_in) if all_in else None, bills=bills,
        transport=asdict(tc) if tc else {},
    )


def load_weights(conn: sqlite3.Connection) -> dict[str, float]:
    row = conn.execute("SELECT value FROM meta WHERE key = 'weights'").fetchone()
    if row:
        try:
            return {**DEFAULT_WEIGHTS, **json.loads(row["value"])}
        except json.JSONDecodeError:
            pass
    return dict(DEFAULT_WEIGHTS)


def save_score(conn: sqlite3.Connection, property_id: int, s: ScoreResult) -> None:
    conn.execute(
        """INSERT INTO scores(property_id, rules_version, total, confidence, sub_scores, reasons, flags, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (property_id, RULES_VERSION, s.total, s.confidence, dumps(s.sub_scores), dumps(s.reasons + s.hard_fail),
         dumps({"flags": s.flags, "all_in_pcm": s.all_in_pcm, "bills": s.bills, "transport": s.transport}), utcnow()),
    )


def latest_score(conn: sqlite3.Connection, property_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM scores WHERE property_id = ? ORDER BY id DESC LIMIT 1", (property_id,)
    ).fetchone()


def rescore_changed(conn: sqlite3.Connection, criteria: dict, transport: Transport, all_props: bool = False) -> list[tuple[int, ScoreResult, float | None]]:
    """Score properties seen since their last score. Returns (id, new score, previous total)."""
    weights = load_weights(conn)
    q = """SELECT p.* FROM properties p
           LEFT JOIN (SELECT property_id, MAX(created_at) AS at FROM scores GROUP BY property_id) s ON s.property_id = p.id"""
    if not all_props:
        q += " WHERE s.at IS NULL OR p.last_seen_at > s.at"
    out = []
    for prop in conn.execute(q).fetchall():
        prev = latest_score(conn, prop["id"])
        s = score_property(conn, prop, criteria, transport, weights)
        if prev is None or prev["total"] != s.total or prev["rules_version"] != RULES_VERSION or json.loads(prev["sub_scores"]) != s.sub_scores:
            save_score(conn, prop["id"], s)
            out.append((prop["id"], s, prev["total"] if prev else None))
    conn.commit()
    return out
