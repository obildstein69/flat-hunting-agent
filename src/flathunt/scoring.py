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

RULES_VERSION = "2026-12-02.4"  # re-check flats whose AI check failed on 2 Dec

# Your split (2026-12-01). "Not for us" feedback adjusts from here.
DEFAULT_WEIGHTS = {
    "quality": 0.20,
    "size": 0.20,
    "value": 0.15,
    "quietness": 0.15,
    "landlord": 0.10,
    "location": 0.10,
    "extras": 0.10,
}
WEIGHTS_BASE = "2026-12-01b"  # change when DEFAULT_WEIGHTS change: learned weights restart from the new base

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


# Typical central London size by bedrooms, used only when nothing else gives a size
TYPICAL_SQM_BY_BEDS = {1: 55, 2: 80, 3: 110, 4: 140}

# Plain-English names for the quality cues above (shown in "Tell me more")
QUALITY_LABELS = [
    "recently refurbished", "high specification", "wooden floors", "underfloor heating", "air conditioning",
    "bright, with good ceiling height", "period or mansion building", "good kitchen appliances", "en-suite",
    "described as dated or compact", "looks like a student let or house share",
]

# How each criterion is named for people
CRITERIA_NAMES = {
    "landlord": "Landlord", "quality": "Condition", "location": "Location", "value": "Value for money",
    "size": "Size", "quietness": "Quiet", "extras": "Extras",
}


# Telegram gets flats rated 5.5/10 or more (user, 6 Dec). When most facts are
# guessed (Low confidence) the bar is 6.0 so thin listings do not slip through.
SHARE_MIN = 5.5
SHARE_LOW_CONFIDENCE_MIN = 6.0


def worth_sharing(total: float | None, confidence: str | None) -> bool:
    if total is None:
        return False
    if confidence == "Low":
        return total >= SHARE_LOW_CONFIDENCE_MIN
    return total >= SHARE_MIN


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
    explain: dict[str, str] = field(default_factory=dict)
    landlord: str | None = None
    landlord_tier: int | None = None
    weights: dict[str, float] = field(default_factory=dict)
    size_sqm: float | None = None
    size_evidence: str | None = None

    @property
    def show(self) -> bool:
        return worth_sharing(self.total, self.confidence) and not self.hard_fail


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
    min_sqm = criteria["size"]["min_sqm"]
    if size is not None and size < min_sqm:
        hard.append(f"{size:.0f} sqm under {min_sqm} sqm" + (" (estimated)" if size_ev == ESTIMATED else ""))
    if size is None:
        # No size in the listing, on the floor plan or from the photos: fall back on the
        # number of bedrooms, and only let through flats that are very likely 70 sqm+
        guess = TYPICAL_SQM_BY_BEDS.get(min(beds, 4)) if beds else None
        if guess is None:
            hard.append("size and number of bedrooms unknown")
        elif guess < min_sqm:
            hard.append(f"size not given, and a {beds}-bedroom flat is usually under {min_sqm} sqm")
        else:
            size, size_ev = float(guess), ESTIMATED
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
    explain: dict[str, str] = {}
    if tier == 1:
        s_landlord = 9.5
        reasons.append(f"institutional landlord: {landlord_name}")
        explain["landlord"] = f"{landlord_name}, one of the big London estates"
    elif tier == 2:
        s_landlord = 7.5
        explain["landlord"] = f"{landlord_name}, a professional landlord"
    elif re.search(r"\b(?:managed by|management by) (?:the )?(?:landlord|agent|estate)\b|\bprofessionally managed\b", text):
        s_landlord = 6.0
        explain["landlord"] = "professionally managed"
    else:
        s_landlord = 4.5
        unknowns += 1
        explain["landlord"] = "private or unknown landlord"

    # ---------------- apartment quality ----------------
    s_quality = 5.5
    cues = []
    for (pat, delta), label in zip(QUALITY_CUES.items(), QUALITY_LABELS):
        if re.search(pat, text):
            s_quality += delta
            cues.append(label)
    ai_quality = facts.get("ai_quality")
    if ai_quality is not None:
        s_quality = 0.3 * s_quality + 0.7 * float(ai_quality)
        reasons.append(f"photo assessment {ai_quality}/10")
        cues.insert(0, f"photos look {ai_quality}/10")
    explain["quality"] = ", ".join(cues) if cues else "nothing in the description stands out either way"
    s_quality = max(0.0, min(10.0, s_quality))

    # ---------------- location and noise ----------------
    tc: TransportCheck | None = None
    s_location = 6.0
    s_quiet = 6.0
    loc_notes: list[str] = []
    quiet_notes: list[str] = []
    if prop["lat"] is not None and prop["location_precision"] in ("exact", "postcode", "street"):
        tc = transport.check(prop["lat"], prop["lng"])
        approx = prop["location_precision"] != "exact" or tc.evidence == ESTIMATED
        if tc.main_road_m is not None:
            if tc.main_road_m < 25:
                s_location -= 2.0
                s_quiet -= 3.0
                flags.append(f"on or next to {tc.main_road}")
                loc_notes.append(f"on {tc.main_road}")
            elif tc.main_road_m < 60:
                s_location -= 0.8
                s_quiet -= 1.5
                loc_notes.append(f"about {tc.main_road_m} m from {tc.main_road}")
            elif tc.main_road_m > 150:
                s_location += 1.5
                s_quiet += 1.5
                loc_notes.append("on a quiet street, well away from main roads")
            else:
                loc_notes.append(f"about {tc.main_road_m} m from {tc.main_road}")
        if tc.tunnel_m is not None:
            near = 20 if tc.shallow_line else 15
            line = tc.tunnel_line.split(" (")[0] if tc.tunnel_line else "a Tube line"
            if tc.tunnel_m < near:
                quiet_notes.append(f"the {line} line probably runs underneath")
                s_quiet -= 4.0
                flags.append(f"Tube line likely underneath ({tc.tunnel_line}, ~{tc.tunnel_m} m{' approx' if approx else ''})")
            elif tc.tunnel_m < 50:
                quiet_notes.append(f"the {line} line runs about {tc.tunnel_m} m away")
                s_quiet -= 2.0
                flags.append(f"Tube line close ({tc.tunnel_line}, ~{tc.tunnel_m} m{' approx' if approx else ''})")
            elif tc.tunnel_m < 100:
                quiet_notes.append(f"the {line} line is about {tc.tunnel_m} m away")
                s_quiet -= 0.8
            else:
                quiet_notes.append("no Tube line close by")
                s_quiet += 1.0
        if prop["boundary_status"] == "near_edge":
            s_location -= 0.7
            loc_notes.append("at the edge of the search area")
        if approx:
            unknowns += 0 if prop["location_precision"] == "exact" else 1
    else:
        unknowns += 1
        flags.append("exact location unknown")
        loc_notes.append("exact address not given")
    if prop["boundary_zone"] == "covent_garden":
        s_location -= 1.0
        flags.append("Covent Garden (extended area)")
        loc_notes.append("Covent Garden, just outside the core area")
    fl = _floor_number(floor)
    if fl is not None:
        if fl >= 3:
            s_quiet += 1.0
            quiet_notes.append("high floor")
        elif fl <= 0:
            s_quiet -= 1.0
            quiet_notes.append("ground level or below")
    explain["location"] = ", ".join(loc_notes) or "inside the search area"
    explain["quietness"] = ", ".join(quiet_notes) or "nothing notable"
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
        cmp_ = "cheaper than" if mine < ref * 0.97 else "dearer than" if mine > ref * 1.03 else "in line with"
        explain["value"] = f"£{mine:.0f} a month per square metre, {cmp_} the £{ref:.0f} typical nearby"
    else:
        unknowns += 1
        explain["value"] = "can't tell without both the rent and the size"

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
    if size and size_ev == ESTIMATED:
        s_size = min(s_size, 6.0)  # an estimate never earns full marks
        flags.append("size estimated, check the floor plan")
        unknowns += 1
    size_src = facts.get("size_source")
    explain["size"] = ((f"about {size:.0f} sqm (estimated)" if size and size_ev == ESTIMATED
                        else f"{size:.0f} sqm" + (f" (from the {size_src})" if size_src else "") if size else "size not stated")
                       + (f", {beds} bedroom{'s' if beds != 1 else ''}" if beds else ""))

    # ---------------- extras ----------------
    s_extras = 4.0
    extra_notes: list[str] = []
    for feat, pts, label in (
        ("porter", 2.0, "porter/concierge"), ("lift", 1.5, "lift"), ("south_facing", 1.5, "south facing"),
        ("motorcycle_parking", 1.0, "motorcycle parking"), ("parking", 0.5, "parking"),
        ("balcony", 0.5, "balcony"), ("terrace", 0.7, "terrace"),
    ):
        if feat in features:
            s_extras += pts
            reasons.append(label)
            extra_notes.append(label)
    if fl is not None and fl >= 3:
        s_extras += 1.5
        extra_notes.append(f"floor {fl}")
    if floor in (criteria.get("flags", {}).get("avoid_floors") or []):
        s_extras -= 3.0
        flags.append(f"{floor.replace('_', ' ')} floor")
        extra_notes.append(f"{floor.replace('_', ' ')} floor (one you wanted to avoid)")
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
            extra_notes.append("available when you want to move")
    elif avail == "now":
        flags.append("available now (earlier than your move-in)")
        extra_notes.append("available now, earlier than your move")
    s_extras = max(0.0, min(10.0, s_extras))
    explain["extras"] = ", ".join(extra_notes) or "none mentioned"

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
        transport=asdict(tc) if tc else {}, explain=explain,
        landlord=landlord_name, landlord_tier=tier, weights=dict(w),
        size_sqm=size, size_evidence=size_ev,
    )


def load_weights(conn: sqlite3.Connection) -> dict[str, float]:
    base = conn.execute("SELECT value FROM meta WHERE key = 'weights_base'").fetchone()
    if not base or base["value"] != WEIGHTS_BASE:
        conn.execute("DELETE FROM meta WHERE key IN ('weights', 'weights_feedback_count')")
        conn.execute("INSERT INTO meta(key, value) VALUES ('weights_base', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (WEIGHTS_BASE,))
        conn.commit()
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
         dumps({"flags": s.flags, "all_in_pcm": s.all_in_pcm, "bills": s.bills, "transport": s.transport,
                "explain": s.explain, "hard_fail": s.hard_fail, "landlord": s.landlord, "landlord_tier": s.landlord_tier,
                "weights": s.weights,
                "size_sqm": s.size_sqm, "size_evidence": s.size_evidence}), utcnow()),
    )


def latest_score(conn: sqlite3.Connection, property_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM scores WHERE property_id = ? ORDER BY id DESC LIMIT 1", (property_id,)
    ).fetchone()


def rescore_changed(conn: sqlite3.Connection, criteria: dict, transport: Transport, all_props: bool = False) -> list[tuple[int, ScoreResult, float | None]]:
    """Score properties seen since their last score. Returns (id, new score, previous total)."""
    weights = load_weights(conn)
    rv = conn.execute("SELECT value FROM meta WHERE key = 'rules_version'").fetchone()
    if not rv or rv["value"] != RULES_VERSION:
        all_props = True  # new scoring rules: re-score everything once
        conn.execute("INSERT INTO meta(key, value) VALUES ('rules_version', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (RULES_VERSION,))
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
