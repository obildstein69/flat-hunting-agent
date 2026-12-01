"""Read the flat's size from its floor plan, for free.

Most agents print the total area on the floor plan ("Approx. gross internal
area 893 sq ft / 83 sq m") rather than in the listing text. This downloads the
floor plan and reads it with Tesseract OCR (images) or pdftotext (PDFs), both
free and installed by the GitHub workflow. Each floor plan is read once; the
result is kept in `assessments` (field 'floorplan_ocr').

If neither tool is installed, this does nothing and Claude (when a key is set)
reads the floor plan instead, as part of the photo assessment.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import httpx

from .db import dumps, utcnow
from .models import INFERRED
from .normalise import parse_size

log = logging.getLogger(__name__)

_TOTAL_HINT = re.compile(r"total|gross|approx|internal|area|floor ?area", re.I)


def available() -> bool:
    return bool(shutil.which("tesseract") or shutil.which("pdftotext"))


def size_from_text(text: str) -> float | None:
    """Total area in sqm from floor plan text. Prefers the figure next to 'total/gross/approx'."""
    if not text:
        return None
    t = re.sub(r"[ \t]+", " ", text.replace(" ", " "))
    # OCR often reads "sq ft" as "sq.ft", "sqft" or "sq. ft." and m² as "m2" or "sq.m": parse_size covers these
    candidates = []
    for line_no, chunk in enumerate(re.split(r"\n", t)):
        sqm, sqft = parse_size(chunk)
        val = sqm or (round(sqft * 0.092903, 1) if sqft else None)
        if val:
            candidates.append((0 if _TOTAL_HINT.search(chunk) else 1, -val, line_no, val))
    if not candidates:
        sqm, sqft = parse_size(t)
        return sqm or (round(sqft * 0.092903, 1) if sqft else None)
    # Hinted lines first, then the largest figure (totals are larger than single rooms)
    return sorted(candidates)[0][3]


def _ocr(path: Path, is_pdf: bool) -> str:
    if is_pdf:
        if not shutil.which("pdftotext"):
            return ""
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True, timeout=60).stdout
    if not shutil.which("tesseract"):
        return ""
    return subprocess.run(["tesseract", str(path), "-", "--psm", "11"], capture_output=True, text=True, timeout=90).stdout


def read_floorplan(url: str, user_agent: str) -> float | None:
    is_pdf = url.lower().split("?")[0].endswith(".pdf")
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": user_agent}) as client:
        r = client.get(url)
        r.raise_for_status()
        is_pdf = is_pdf or "pdf" in r.headers.get("content-type", "")
    with tempfile.NamedTemporaryFile(suffix=".pdf" if is_pdf else ".img") as fh:
        fh.write(r.content)
        fh.flush()
        return size_from_text(_ocr(Path(fh.name), is_pdf))


def fill_sizes(conn: sqlite3.Connection, criteria: dict, user_agent: str, limit: int = 15) -> list[int]:
    """Read floor plans of live flats with no size yet, within budget. Returns ids that gained a size."""
    if not available():
        return []
    max_rent = criteria["budget"]["max_all_in_pcm"]
    rows = conn.execute(
        """SELECT p.id, p.facts FROM properties p
           WHERE p.size_sqm IS NULL AND (p.current_status IS NULL OR p.current_status NOT IN ('let_agreed', 'removed'))
             AND p.boundary_status NOT IN ('outside', 'edgware_buffer')
             AND EXISTS (SELECT 1 FROM media m WHERE m.property_id = p.id AND m.kind = 'floorplan')
             AND NOT EXISTS (SELECT 1 FROM assessments a WHERE a.property_id = p.id AND a.field = 'floorplan_ocr')
           ORDER BY p.first_seen_at DESC LIMIT ?""",
        (limit * 3,),
    ).fetchall()
    changed = []
    done = 0
    for row in rows:
        facts = json.loads(row["facts"] or "{}")
        if (facts.get("rent_pcm") or 0) > max_rent:
            continue
        if done >= limit:
            break
        done += 1
        size = None
        for (url,) in conn.execute("SELECT url FROM media WHERE property_id = ? AND kind = 'floorplan' ORDER BY id LIMIT 2", (row["id"],)):
            try:
                size = read_floorplan(url, user_agent)
            except Exception as exc:
                log.warning("floor plan unreadable for flat %s: %s", row["id"], type(exc).__name__)
            if size:
                break
        conn.execute(
            "INSERT INTO assessments(property_id, field, value, evidence, origin, created_at) VALUES (?,?,?,?,?,?)",
            (row["id"], "floorplan_ocr", json.dumps(size), INFERRED, "ocr", utcnow()),
        )
        if size and 20 <= size <= 1000:
            facts["size_sqm"], facts["size_sqm_evidence"], facts["size_source"] = size, INFERRED, "floor plan"
            conn.execute("UPDATE properties SET facts = ?, size_sqm = ?, last_seen_at = ? WHERE id = ?",
                         (dumps(facts), size, utcnow(), row["id"]))
            changed.append(row["id"])
        conn.commit()
    return changed
