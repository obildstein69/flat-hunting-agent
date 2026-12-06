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
from . import scoring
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


def _bedrooms(beds: Any) -> str:
    if beds is None:
        return "bedrooms not stated"
    return "studio" if beds == 0 else f"{beds} bedroom{'s' if beds != 1 else ''}"


def property_card(conn: sqlite3.Connection, pid: int, header: str = "") -> tuple[str, list[str]]:
    """Telegram HTML for one flat, plus its photo URLs.

    Layout (one line each): rating - address in bold; estimated monthly cost
    including bills; size - bedrooms; the landlord when it is one of the big
    estates; links to the listing.
    """
    p = conn.execute("SELECT * FROM properties WHERE id = ?", (pid,)).fetchone()
    facts = json.loads(p["facts"] or "{}")
    s = latest_score(conn, pid)
    extra = json.loads(s["flags"]) if s else {}
    addr = p["address"] or facts.get("address") or "Address not given"
    lines = []
    if header:
        lines.append(f"<i>{_esc(header)}</i>")
    rating = f"{s['total']:.1f}/10" if s else "Not rated yet"
    lines.append(f"<b>{_esc(rating)} - {_esc(addr)}</b>")
    rent = facts.get("rent_pcm")
    if extra.get("all_in_pcm"):
        lines.append(f"About £{extra['all_in_pcm']:,.0f} a month including bills")
    elif rent:
        lines.append(f"£{rent:,.0f} a month before bills")
    else:
        lines.append("Price not given")
    size, size_ev = extra.get("size_sqm") or facts.get("size_sqm"), extra.get("size_evidence") or facts.get("size_sqm_evidence")
    size_txt = (f"About {size:.0f} sqm (estimated)" if size_ev == "estimated" else f"{size:.0f} sqm") if size else "Size not given"
    lines.append(f"{size_txt} - {_bedrooms(facts.get('bedrooms'))}")
    landlord = extra.get("landlord") if extra.get("landlord_tier") == 1 else None
    if landlord:
        lines.append(_esc(landlord))
    listings = conn.execute(
        "SELECT l.url, s.name FROM listings l JOIN sources s ON s.id = l.source_id "
        "WHERE l.property_id = ? AND l.status != 'removed' ORDER BY l.first_seen_at", (pid,)
    ).fetchall()
    if listings:
        lines.append(" | ".join(f'<a href="{_esc(l["url"])}">{_esc(_site_name(l["name"]))}</a>' for l in listings[:4]))
    photos = [r["url"] for r in conn.execute(
        "SELECT url FROM media WHERE property_id = ? AND kind = 'photo' ORDER BY id LIMIT 10", (pid,))]
    return "\n".join(lines), photos


def _site_name(source_name: str) -> str:
    """'Rightmove (email alerts)' -> 'Rightmove'; 'Dexters - Marylebone' -> 'Dexters'."""
    return "View listing on " + source_name.split(" (")[0].split(" - ")[0]


def buttons_for(conn: sqlite3.Connection, pid: int) -> list[list[tuple[str, str]]]:
    from .config import get_settings
    from .correspond import enquiry_button

    row: list[tuple[str, str]] = []
    try:
        enq = enquiry_button(conn, get_settings(), pid)
    except Exception as exc:  # a missing profile must not stop the alert
        log.warning("enquiry link failed for %s: %s", pid, type(exc).__name__)
        enq = None
    if enq:
        row.append(enq)
    return [row, [("Not for us", f"nfu:{pid}"), ("Tell me more", f"more:{pid}")]] if row else \
        [[("Not for us", f"nfu:{pid}"), ("Tell me more", f"more:{pid}")]]


def send_property(conn: sqlite3.Connection, tg: Telegram, pid: int, header: str = "", note: str = "") -> int:
    text, photos = property_card(conn, pid, header)
    if note:
        text += f"\n{_esc(note)}"
    return tg.send_card(text, photos, buttons_for(conn, pid))


def _already_sent(conn: sqlite3.Connection, pid: int) -> bool:
    return conn.execute("SELECT 1 FROM notifications WHERE property_id = ? AND kind IN ('instant', 'digest')", (pid,)).fetchone() is not None


def _log(conn: sqlite3.Connection, pid: int | None, kind: str, score: float | None, msg_id: int | None) -> None:
    conn.execute("INSERT INTO notifications(property_id, kind, score, telegram_message_id, sent_at) VALUES (?,?,?,?,?)",
                 (pid, kind, score, msg_id, utcnow()))
    conn.commit()


# A flat is "new to the market" when at least one of its listings appeared after that
# source's first successful run. Listings found on a source's first run were already on
# the market (the backlog) and are never alerted as new; /top still shows them.
FRESH_SQL = """EXISTS (SELECT 1 FROM listings l WHERE l.property_id = p.id
                 AND l.first_seen_at > (SELECT MIN(r.finished_at) FROM source_runs r WHERE r.source_id = l.source_id AND r.ok = 1))"""


def eligible(conn: sqlite3.Connection, fresh_only: bool = True) -> list[tuple[int, float, str]]:
    """(property id, score, confidence) for live flats worth showing, best first."""
    rows = conn.execute(
        f"""SELECT p.id, s.total, s.confidence FROM properties p
           JOIN scores s ON s.id = (SELECT id FROM scores WHERE property_id = p.id ORDER BY id DESC LIMIT 1)
           WHERE (p.current_status NOT IN ('let_agreed', 'removed') OR p.current_status IS NULL)
           {"AND " + FRESH_SQL if fresh_only else ""}
           ORDER BY s.total DESC"""
    ).fetchall()
    out = []
    for r in rows:
        if not scoring.worth_sharing(r["total"], r["confidence"]):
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
        mid = send_property(conn, tg, pid, "Top match")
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


def digest_title(label: str, now: datetime | None = None) -> str:
    """'01/12 - 6pm update' for label '18:00'."""
    from zoneinfo import ZoneInfo

    now = now or datetime.now(ZoneInfo("Europe/London"))
    h = int(label.split(":")[0])
    hour = "12pm" if h == 12 else f"{h - 12}pm" if h > 12 else f"{h}am"
    return f"{now:%d/%m} - {hour} update"


def send_selection(conn: sqlite3.Connection, tg: Telegram, hours: int = 24, limit: int = 10) -> int:
    """Re-send the flats above the bar that came in over the last `hours`, best first."""
    from zoneinfo import ZoneInfo

    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    recent = {r["id"] for r in conn.execute("SELECT id FROM properties WHERE first_seen_at >= ?", (since,))}
    rows = [r for r in eligible(conn, fresh_only=False) if r[0] in recent][:limit]
    now = datetime.now(ZoneInfo("Europe/London"))
    if not rows:
        tg.send(f"<b>{now:%d/%m} - Selection of the day</b>\nNo new flats of 5.5/10 or more in the last {hours} hours. /top shows the best live ones.")
        return 0
    tg.send(f"<b>{now:%d/%m} - Selection of the day: {len(rows)} flat{'s' if len(rows) != 1 else ''} of 5.5/10 or more</b>")
    for pid, _total, _conf in rows:
        send_property(conn, tg, pid)
    return len(rows)


def send_digest(conn: sqlite3.Connection, tg: Telegram, label: str) -> int:
    new = [(pid, t, c) for pid, t, c in eligible(conn) if not _already_sent(conn, pid)]
    changes = pending_changes(conn)
    pages = conn.execute(
        "SELECT sp.id, sp.content_hash, sp.text, s.name FROM source_pages sp JOIN sources s ON s.id = sp.source_id WHERE sp.notified_at IS NULL"
    ).fetchall()
    last = conn.execute("SELECT MAX(sent_at) AS t FROM notifications WHERE kind = 'system'").fetchone()["t"]
    since = last or (datetime.now(timezone.utc) - timedelta(hours=24)).replace(microsecond=0).isoformat()
    reviewed = conn.execute("SELECT COUNT(*) AS n FROM properties WHERE first_seen_at >= ?", (since,)).fetchone()["n"]
    reviewed = max(reviewed, len(new))
    head = [f"<b>{_esc(digest_title(label))}: {len(new)} flat{'s' if len(new) != 1 else ''} with potential "
            f"out of {reviewed} flat{'s' if reviewed != 1 else ''} reviewed since last update</b>"]
    for line in health_lines(conn):
        head.append(_esc(line))
    for pg in pages:
        if pg["content_hash"] == "email":
            head.append(_esc(pg["text"]))
        else:
            head.append(_esc(f"Page changed: {pg['name']}. Worth a look."))
        conn.execute("UPDATE source_pages SET notified_at = ? WHERE id = ?", (utcnow(), pg["id"]))
    if not new and not changes:
        head.append("Nothing new this time. The agent is running.")
    tg.send("\n".join(head))
    _log(conn, None, "system", None, None)
    for pid, total, _ in new[:10]:
        mid = send_property(conn, tg, pid)
        _log(conn, pid, "digest", total, mid)
    if len(new) > 10:
        tg.send(f"{len(new) - 10} more with potential. Send /top to see the best ones.")
        for pid, total, _ in new[10:]:
            _log(conn, pid, "digest", total, None)
    for kind, pid, detail in changes:
        send_property(conn, tg, pid, "Price drop" if kind == "price_change" else "Back on the market", detail)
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
