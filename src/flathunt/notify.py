"""Telegram alerts: instant (8.5+), 12:00 and 18:00 digests, price drops, relists.

Each flat is sent once; later changes (price drop, back on the market) are
sent only for flats that were alerted before or that you marked interested.
"""

from __future__ import annotations

import html
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import utcnow
from .scoring import latest_score
from .telegram import Telegram

log = logging.getLogger(__name__)

INSTANT_THRESHOLD = 8.5
FLOOR_LABEL = {"basement": "basement", "lower_ground": "lower ground floor", "ground": "ground floor",
               "raised_ground": "raised ground floor", "top": "top floor"}


def _esc(s: Any) -> str:
    return html.escape(str(s or ""))


def _ev(facts: dict, key: str) -> str:
    ev = facts.get(f"{key}_evidence")
    return "" if ev == "stated" else f" ({ev})" if ev else ""


def _floor_text(floor: str | None) -> str:
    if not floor:
        return "floor unknown"
    if floor in FLOOR_LABEL:
        return FLOOR_LABEL[floor]
    n = int(floor) if floor.isdigit() else None
    if n is None:
        return f"floor {floor}"
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix} floor"


def property_card(conn: sqlite3.Connection, pid: int, header: str = "") -> tuple[str, str | None]:
    """Telegram HTML text for one flat, plus the lead photo URL."""
    p = conn.execute("SELECT * FROM properties WHERE id = ?", (pid,)).fetchone()
    facts = json.loads(p["facts"] or "{}")
    s = latest_score(conn, pid)
    extra = json.loads(s["flags"]) if s else {}
    reasons = json.loads(s["reasons"]) if s else []
    flags = extra.get("flags", [])
    listings = conn.execute(
        "SELECT l.url, l.source_id, l.first_seen_at, s.name FROM listings l JOIN sources s ON s.id = l.source_id "
        "WHERE l.property_id = ? AND l.status != 'removed' ORDER BY l.first_seen_at", (pid,)
    ).fetchall()
    landlord = None
    for col in ("landlord_org_id", "managing_agent_org_id"):
        if p[col]:
            org = conn.execute("SELECT name FROM organisations WHERE id = ?", (p[col],)).fetchone()
            if org:
                landlord = landlord or org["name"]
    lines = []
    if header:
        lines.append(f"<b>{_esc(header)}</b>")
    if s:
        lines.append(f"<b>{s['total']:.1f}/10</b> ({_esc(s['confidence'])} confidence)")
    rent = facts.get("rent_pcm")
    rent_txt = f"£{rent:,.0f} pcm{_ev(facts, 'rent_pcm')}" if rent else "rent unknown"
    if extra.get("all_in_pcm"):
        rent_txt += f", about £{extra['all_in_pcm']:,} with bills (estimated)"
    lines.append(rent_txt)
    beds = facts.get("bedrooms")
    size = facts.get("size_sqm")
    parts = [f"{beds} bed" if beds is not None else "beds unknown",
             f"{size:.0f} sqm{_ev(facts, 'size_sqm')}" if size else "size unverified",
             _floor_text(facts.get("floor")) + _ev(facts, "floor")]
    feats = [f.replace("_", " ") for f in facts.get("features", []) if f in ("porter", "lift", "south_facing", "motorcycle_parking", "terrace", "balcony")]
    if facts.get("furnishing"):
        feats.append(facts["furnishing"].replace("_", " "))
    if facts.get("available_from"):
        feats.append(f"available {facts['available_from']}")
    lines.append(", ".join(parts + feats))
    addr = p["address"] or facts.get("address") or ""
    lines.append(f"{_esc(addr)}{' - ' + _esc(landlord) if landlord else ''}")
    if facts.get("ai_notes"):
        lines.append(f"<i>{_esc(facts['ai_notes'])}</i>")
    if reasons:
        lines.append("Why: " + _esc("; ".join(reasons[:5])))
    if flags:
        lines.append("Watch: " + _esc("; ".join(flags[:5])))
    if listings:
        first = min(l["first_seen_at"] for l in listings)
        age = datetime.now(timezone.utc) - datetime.fromisoformat(first)
        hrs = int(age.total_seconds() // 3600)
        seen = f"{hrs} h ago" if hrs < 48 else f"{hrs // 24} days ago"
        links = " | ".join(f'<a href="{_esc(l["url"])}">{_esc(l["name"].split(" (")[0].split(" - ")[0])}</a>' for l in listings[:4])
        lines.append(f"First seen {seen}: {links}")
    photo = conn.execute("SELECT url FROM media WHERE property_id = ? AND kind = 'photo' ORDER BY id LIMIT 1", (pid,)).fetchone()
    return "\n".join(lines), (photo["url"] if photo else None)


def buttons_for(pid: int) -> list[list[tuple[str, str]]]:
    return [[("Enquire", f"enq:{pid}"), ("Not for us", f"nfu:{pid}"), ("Tell me more", f"more:{pid}")]]


def _already_sent(conn: sqlite3.Connection, pid: int) -> bool:
    return conn.execute("SELECT 1 FROM notifications WHERE property_id = ? AND kind IN ('instant', 'digest')", (pid,)).fetchone() is not None


def _log(conn: sqlite3.Connection, pid: int | None, kind: str, score: float | None, msg_id: int | None) -> None:
    conn.execute("INSERT INTO notifications(property_id, kind, score, telegram_message_id, sent_at) VALUES (?,?,?,?,?)",
                 (pid, kind, score, msg_id, utcnow()))
    conn.commit()


def eligible(conn: sqlite3.Connection) -> list[tuple[int, float, str]]:
    """(property id, score, confidence) for live flats worth showing, best first."""
    rows = conn.execute(
        """SELECT p.id, s.total, s.confidence FROM properties p
           JOIN scores s ON s.id = (SELECT id FROM scores WHERE property_id = p.id ORDER BY id DESC LIMIT 1)
           WHERE p.current_status NOT IN ('let_agreed', 'removed') OR p.current_status IS NULL
           ORDER BY s.total DESC"""
    ).fetchall()
    out = []
    for r in rows:
        if r["total"] is None or r["total"] <= 5.0:
            continue
        if r["confidence"] == "Low" and r["total"] < 6.5:
            continue
        if conn.execute("SELECT 1 FROM feedback WHERE property_id = ? AND label = 'not_for_us'", (r["id"],)).fetchone():
            continue
        out.append((r["id"], r["total"], r["confidence"]))
    return out


def send_instant(conn: sqlite3.Connection, tg: Telegram) -> int:
    sent = 0
    for pid, total, _conf in eligible(conn):
        if total < INSTANT_THRESHOLD or _already_sent(conn, pid):
            continue
        text, photo = property_card(conn, pid, "New flat, top match")
        mid = tg.send_photo(photo, text, buttons_for(pid)) if photo else tg.send(text, buttons_for(pid))
        _log(conn, pid, "instant", total, mid)
        sent += 1
    return sent


def health_lines(conn: sqlite3.Connection) -> list[str]:
    lines = []
    for s in conn.execute("SELECT id, name, last_success_at, consecutive_errors, last_error FROM sources WHERE enabled = 1"):
        if s["consecutive_errors"] >= 3:
            lines.append(f"Source down: {s['name']} ({s['consecutive_errors']} failures: {(s['last_error'] or '')[:80]})")
        elif s["last_success_at"]:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(s["last_success_at"])
            if age > timedelta(hours=12):
                lines.append(f"Source quiet: {s['name']} (last success {int(age.total_seconds() // 3600)} h ago)")
    return lines


def send_digest(conn: sqlite3.Connection, tg: Telegram, label: str) -> int:
    new = [(pid, t, c) for pid, t, c in eligible(conn) if not _already_sent(conn, pid)]
    changes = pending_changes(conn)
    pages = conn.execute(
        "SELECT sp.id, sp.content_hash, sp.text, s.name FROM source_pages sp JOIN sources s ON s.id = sp.source_id WHERE sp.notified_at IS NULL"
    ).fetchall()
    stats = conn.execute(
        "SELECT COUNT(*) AS n FROM properties WHERE first_seen_at >= ?",
        ((datetime.now(timezone.utc) - timedelta(hours=24)).replace(microsecond=0).isoformat(),),
    ).fetchone()["n"]
    head = [f"<b>{_esc(label)} update</b>: {len(new)} new flat{'s' if len(new) != 1 else ''} above 5/10"
            f" ({stats} flats checked in the last 24 h)"]
    for line in health_lines(conn):
        head.append(_esc(line))
    for pg in pages:
        if pg["content_hash"] == "email":
            head.append(_esc(pg["text"]))
        else:
            head.append(_esc(f"Page changed: {pg['name']}. Worth a look."))
        conn.execute("UPDATE source_pages SET notified_at = ? WHERE id = ?", (utcnow(), pg["id"]))
    if not new and not changes:
        head.append("Nothing new. The agent is running.")
    tg.send("\n".join(head))
    _log(conn, None, "system", None, None)
    for pid, total, _ in new[:10]:
        text, photo = property_card(conn, pid)
        mid = tg.send_photo(photo, text, buttons_for(pid)) if photo else tg.send(text, buttons_for(pid))
        _log(conn, pid, "digest", total, mid)
    if len(new) > 10:
        tg.send(f"{len(new) - 10} more above 5/10. Send /top to list them.")
        for pid, total, _ in new[10:]:
            _log(conn, pid, "digest", total, None)
    for kind, pid, detail in changes:
        text, _ = property_card(conn, pid, "Price drop" if kind == "price_change" else "Back on the market")
        tg.send(text + f"\n{_esc(detail)}", buttons_for(pid))
        _log(conn, pid, "price_drop" if kind == "price_change" else "relisted", None, None)
    conn.execute("UPDATE events SET notified_at = ? WHERE notified_at IS NULL", (utcnow(),))
    conn.commit()
    return len(new)


def pending_changes(conn: sqlite3.Connection) -> list[tuple[str, int, str]]:
    """Price drops and relists, only for flats you were shown or liked."""
    out = []
    for e in conn.execute("SELECT * FROM events WHERE notified_at IS NULL AND kind IN ('price_change', 'relisted') ORDER BY id"):
        pid = e["property_id"]
        interested = conn.execute("SELECT 1 FROM feedback WHERE property_id = ? AND label = 'interested'", (pid,)).fetchone()
        rejected = conn.execute("SELECT 1 FROM feedback WHERE property_id = ? AND label = 'not_for_us'", (pid,)).fetchone()
        if rejected or not (interested or _already_sent(conn, pid)):
            continue
        d = json.loads(e["detail"] or "{}")
        if e["kind"] == "price_change":
            if d.get("to") and d.get("from") and d["to"] < d["from"]:
                out.append(("price_change", pid, f"Was £{d['from']:,.0f}, now £{d['to']:,.0f} pcm"))
        else:
            out.append(("relisted", pid, "It came back after being let agreed or withdrawn"))
    return out
