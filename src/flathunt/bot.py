"""Telegram buttons and commands. Every outgoing email or booking needs a tap here."""

from __future__ import annotations

import html
import json
import logging
import sqlite3
from datetime import datetime

from . import ai, correspond, learn, viewings
from .config import Settings
from .db import utcnow
from .notify import buttons_for, eligible, property_card
from .scoring import latest_score
from .telegram import Telegram

log = logging.getLogger(__name__)

HELP = (
    "Commands:\n/top - best live flats\n/status - sources and spend\n/pause and /resume - stop or restart alerts\n"
    "/weights - current scoring weights\n/help - this list\n\n"
    "Buttons: Enquire drafts an email to the agent (you approve before it is sent); Not for us teaches the scoring; "
    "Tell me more shows the full breakdown."
)


def _esc(s) -> str:
    return html.escape(str(s or ""))


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()


def paused(conn: sqlite3.Connection) -> bool:
    r = conn.execute("SELECT value FROM meta WHERE key = 'paused'").fetchone()
    return bool(r and r["value"] == "1")


def details_text(conn: sqlite3.Connection, pid: int) -> str:
    s = latest_score(conn, pid)
    p = conn.execute("SELECT * FROM properties WHERE id = ?", (pid,)).fetchone()
    facts = json.loads(p["facts"] or "{}")
    lines = [f"<b>Details for flat #{pid}</b>"]
    if s:
        subs = json.loads(s["sub_scores"])
        lines.append("Scores: " + ", ".join(f"{k} {v}" for k, v in subs.items()))
        extra = json.loads(s["flags"])
        b = extra.get("bills") or {}
        if b:
            lines.append(f"Bills (estimated): council tax £{b['council_tax']} ({b['council'].title()} band {b['band']}, estimated), "
                         f"energy £{b['energy']}, water £{b['water']}, broadband £{b['broadband']} = £{b['total']}/month")
        t = extra.get("transport") or {}
        if t:
            lines.append(f"Nearest Tube line: {t.get('tunnel_line')} ~{t.get('tunnel_m')} m; nearest main road: "
                         f"{t.get('main_road')} ~{t.get('main_road_m')} m ({t.get('evidence')})")
    ev = [f"{k}: {facts[k]} ({facts.get(k + '_evidence', 'unknown')})" for k in
          ("rent_pcm", "size_sqm", "bedrooms", "floor", "furnishing", "available_from") if facts.get(k) is not None]
    lines.append("Facts: " + _esc("; ".join(ev)))
    lines.append(f"Location: {_esc(p['location_precision'])}, {_esc(p['boundary_status'])}")
    hist = conn.execute(
        """SELECT s.observed_at, s.rent_pcm, s.status, l.source_id FROM listing_snapshots s JOIN listings l ON l.id = s.listing_id
           WHERE l.property_id = ? ORDER BY s.id""", (pid,)).fetchall()
    if len(hist) > 1:
        lines.append("History: " + _esc("; ".join(f"{h['observed_at'][:10]} {h['source_id']} £{h['rent_pcm'] or 0:,.0f} {h['status']}" for h in hist[-6:])))
    for l in conn.execute("SELECT url, source_id, match_method FROM listings WHERE property_id = ?", (pid,)):
        lines.append(f'<a href="{_esc(l["url"])}">{_esc(l["source_id"])}</a> (match: {_esc(l["match_method"])})')
    return "\n".join(lines)


def handle_update(conn: sqlite3.Connection, settings: Settings, tg: Telegram, upd: dict) -> None:
    if "callback_query" in upd:
        cq = upd["callback_query"]
        user = cq.get("from", {}).get("id")
        chat = cq.get("message", {}).get("chat", {}).get("id")
        if not tg.is_allowed(user, chat):
            return
        tg.answer_callback(cq["id"])
        _handle_callback(conn, settings, tg, cq.get("data", ""), str(user))
    elif "message" in upd:
        msg = upd["message"]
        if not tg.is_allowed(msg.get("from", {}).get("id"), msg.get("chat", {}).get("id")):
            return
        _handle_command(conn, settings, tg, (msg.get("text") or "").strip())


def _handle_command(conn: sqlite3.Connection, settings: Settings, tg: Telegram, text: str) -> None:
    cmd = text.split()[0].split("@")[0].lower() if text else ""
    if cmd in ("/start", "/help"):
        tg.send(HELP)
    elif cmd == "/top":
        rows = eligible(conn)[:8]
        if not rows:
            tg.send("No live flats above 5/10 right now.")
        for pid, _, _ in rows:
            text_, _photo = property_card(conn, pid)
            tg.send(text_, buttons_for(pid))
    elif cmd == "/status":
        lines = ["<b>Sources</b>"]
        for s in conn.execute("SELECT name, last_success_at, consecutive_errors FROM sources WHERE enabled = 1 ORDER BY name"):
            state = "ok" if s["consecutive_errors"] == 0 else f"{s['consecutive_errors']} failures"
            lines.append(f"{_esc(s['name'])}: {state}, last success {_esc((s['last_success_at'] or 'never')[:16])}")
        n = conn.execute("SELECT COUNT(*) FROM properties").fetchone()[0]
        lines.append(f"{n} flats in the database")
        lines.append(f"Claude spend this month: ${ai.month_spend(conn):.2f} of ${ai.monthly_cap():.2f}"
                     + ("" if ai.enabled() else " (AI off)"))
        lines.append("Alerts paused" if paused(conn) else "Alerts on")
        tg.send("\n".join(lines))
    elif cmd == "/pause":
        _set_meta(conn, "paused", "1")
        tg.send("Alerts paused. Collection continues. /resume to restart.")
    elif cmd == "/resume":
        _set_meta(conn, "paused", "0")
        tg.send("Alerts back on.")
    elif cmd == "/weights":
        from .scoring import load_weights

        w = load_weights(conn)
        tg.send("Weights: " + ", ".join(f"{k} {v:.0%}" for k, v in w.items()))


def _handle_callback(conn: sqlite3.Connection, settings: Settings, tg: Telegram, data: str, user: str) -> None:
    action, _, rest = data.partition(":")
    try:
        if action == "nfu":
            pid = int(rest)
            learn.record_feedback(conn, pid, "not_for_us")
            learn.retrain(conn)
            tg.send(f"Noted, flat #{pid} hidden. This feedback tunes the scoring.")
        elif action == "more":
            tg.send(details_text(conn, int(rest)))
        elif action == "enq":
            pid = int(rest)
            learn.record_feedback(conn, pid, "interested")
            learn.retrain(conn)
            mid = correspond.build_enquiry(conn, settings, pid)
            _show_draft(conn, tg, mid)
        elif action == "send":
            mid = int(rest)
            try:
                to = correspond.approve_and_send(conn, settings, mid, user)
                tg.send(f"Sent to {_esc(to)}. I will tell you when they reply.")
            except correspond.SendBlocked as exc:
                tg.send(f"Not sent: {_esc(exc)}")
        elif action == "cancel":
            conn.execute("UPDATE messages SET status = 'cancelled' WHERE id = ? AND status = 'draft'", (int(rest),))
            conn.commit()
            tg.send("Draft cancelled.")
        elif action == "slot":
            vid, idx = (int(x) for x in rest.split(":"))
            _confirm_slot(conn, settings, tg, vid, idx, user)
        elif action == "slotsown":
            _propose_own_slots(conn, settings, tg, int(rest))
    except Exception as exc:
        log.exception("callback %s failed", data)
        tg.send(f"Something went wrong: {_esc(exc)}")


def _show_draft(conn: sqlite3.Connection, tg: Telegram, mid: int) -> None:
    m = conn.execute(
        "SELECT m.*, c.agent_email, c.property_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = ?",
        (mid,),
    ).fetchone()
    to = m["agent_email"] or "no email found: copy this into the listing's enquiry form"
    text = f"<b>Draft to {_esc(to)}</b>\nSubject: {_esc(m['subject'])}\n\n{_esc(m['body'])}"
    buttons = [[("Send", f"send:{mid}"), ("Cancel", f"cancel:{mid}")]] if m["agent_email"] else [[("Done", f"cancel:{mid}")]]
    tg.send(text, buttons)


def process_replies(conn: sqlite3.Connection, settings: Settings, tg: Telegram) -> int:
    """Read new agent replies, summarise them and offer viewing slots as buttons."""
    profile = settings.yaml("profile.yaml")
    new = correspond.poll_replies(conn, settings)
    for r in new:
        conv = conn.execute("SELECT * FROM conversations WHERE id = ?", (r["conversation_id"],)).fetchone()
        summary, slots = None, []
        if ai.enabled():
            try:
                out = ai.read_agent_reply(conn, r["body"], datetime.now().date().isoformat())
                summary, slots = out["summary"], out["slots"]
            except Exception as exc:
                log.info("AI reply reading skipped: %s", exc)
        if not slots:
            slots = correspond.find_slots_without_ai(r["body"], datetime.now())
        checked = viewings.check_slots(slots, profile)
        vid = None
        if checked:
            vid = conn.execute(
                "INSERT INTO viewings(conversation_id, property_id, proposed_slots, status, created_at) VALUES (?,?,?,?,?)",
                (conv["id"], conv["property_id"], json.dumps(checked), "proposed", utcnow()),
            ).lastrowid
            conn.execute("UPDATE conversations SET status = 'viewing_proposed' WHERE id = ?", (conv["id"],))
            conn.commit()
        lines = [f"<b>Reply from {_esc(r['sender'])}</b> about flat #{conv['property_id']}"]
        if summary:
            lines.append(_esc(summary))
        lines.append(f"<i>{_esc(r['body'][:900])}</i>")
        buttons = []
        for i, s in enumerate(checked[:4]):
            dt = datetime.fromisoformat(s["start"])
            tag = "" if s["free"] is None else (" free" if s["free"] else " clash")
            tag += "" if s["in_window"] else " (outside your windows)"
            buttons.append([(f"Book {dt:%a %d %b %H:%M}{tag}", f"slot:{vid}:{i}")])
        buttons.append([("Propose my own times", f"slotsown:{conv['id']}")])
        tg.send("\n".join(lines), buttons)
    return len(new)


def _confirm_slot(conn: sqlite3.Connection, settings: Settings, tg: Telegram, vid: int, idx: int, user: str) -> None:
    import os

    v = conn.execute("SELECT * FROM viewings WHERE id = ?", (vid,)).fetchone()
    if v is None or v["status"] != "proposed":
        tg.send("That viewing was already handled.")
        return
    slot = json.loads(v["proposed_slots"])[idx]
    start = datetime.fromisoformat(slot["start"])
    conv = conn.execute("SELECT * FROM conversations WHERE id = ?", (v["conversation_id"],)).fetchone()
    p = conn.execute("SELECT * FROM properties WHERE id = ?", (v["property_id"],)).fetchone()
    profile = settings.yaml("profile.yaml")
    now = utcnow()
    conn.execute("INSERT INTO approvals(action, ref_id, approved_by, approved_at) VALUES (?,?,?,?)", ("book_viewing", vid, user, now))
    conn.commit()
    # 1. Confirm with the agent, in the same email thread
    body = (f"Thank you. {start:%A %d %B at %H:%M} works well for us, see you at the property.\n\n"
            f"{profile['signature'].strip()}")
    last = conn.execute("SELECT subject FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (conv["id"],)).fetchone()
    subject = last["subject"] if last["subject"].lower().startswith("re:") else f"Re: {last['subject']}"
    mid = conn.execute(
        "INSERT INTO messages(conversation_id, direction, subject, body, status, created_at) VALUES (?,?,?,?,?,?)",
        (conv["id"], "out", subject, body, "draft", now),
    ).lastrowid
    conn.commit()
    to = correspond.approve_and_send(conn, settings, mid, user)
    # 2. Calendar invitation to your own calendar address
    cal_to = os.environ.get("CALENDAR_INVITE_TO", "")
    if cal_to:
        ics = viewings.invite_ics(
            start, int(profile.get("viewing_minutes", 30)), f"Flat viewing: {p['address']}", p["address"] or "",
            f"Agent: {conv['agent_name'] or ''} {conv['agent_email'] or ''}\nFlat #{p['id']}",
            os.environ.get("MAIL_FROM", ""), cal_to,
        )
        correspond.send_email(cal_to, f"Viewing: {p['address']} {start:%a %d %b %H:%M}", "Calendar invitation attached.",
                              attachments=[("invite.ics", ics.encode(), "text/calendar")])
    conn.execute("UPDATE viewings SET status = 'confirmed', confirmed_start = ? WHERE id = ?", (start.isoformat(), vid))
    conn.execute("UPDATE conversations SET status = 'viewing_booked', updated_at = ? WHERE id = ?", (utcnow(), conv["id"]))
    conn.commit()
    tg.send(f"Booked {start:%a %d %b %H:%M}. Confirmed with {_esc(to)}" + (", and added to your calendar." if cal_to else "."))


def _propose_own_slots(conn: sqlite3.Connection, settings: Settings, tg: Telegram, conv_id: int) -> None:
    profile = settings.yaml("profile.yaml")
    slots = viewings.suggest_slots(profile)
    if not slots:
        tg.send("I could not find free times in your viewing windows this week.")
        return
    nice = "\n".join(f"- {datetime.fromisoformat(s):%A %d %B at %H:%M}" for s in slots)
    body = f"Thank you for coming back to us. Would any of these times work for a viewing?\n{nice}\n\n{profile['signature'].strip()}"
    last = conn.execute("SELECT subject FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (conv_id,)).fetchone()
    subject = last["subject"] if last["subject"].lower().startswith("re:") else f"Re: {last['subject']}"
    mid = conn.execute(
        "INSERT INTO messages(conversation_id, direction, subject, body, status, created_at) VALUES (?,?,?,?,?,?)",
        (conv_id, "out", subject, body, "draft", utcnow()),
    ).lastrowid
    conn.commit()
    _show_draft(conn, tg, mid)


def poll_forever(settings: Settings, tg: Telegram, stop_event) -> None:
    """Long-poll Telegram in a background thread."""
    from .db import connect

    conn = connect(settings.db_path)
    offset = None
    while not stop_event.is_set():
        try:
            for upd in tg.get_updates(offset, timeout=50):
                offset = upd["update_id"] + 1
                handle_update(conn, settings, tg, upd)
        except Exception as exc:
            log.warning("Telegram polling error: %s", exc)
            stop_event.wait(10)
