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
from .notify import _floor_text, eligible, send_property
from .scoring import CRITERIA_NAMES, latest_score, load_weights
from .telegram import Telegram

log = logging.getLogger(__name__)

HELP = (
    "Commands:\n/today - new flats of 5.5/10 or more from the last 24 hours\n/top - best live flats\n/shortlist - flats you shortlisted\n/status - sources and spend\n/pause and /resume - stop or restart alerts\n"
    "/weights - current scoring weights\n/help - this list\n\n"
    "Buttons: Enquire opens WhatsApp (or a Gmail draft, or the listing) with a message ready for you to send; "
    "Not for us hides the flat and asks why, so the ratings learn; Tell me more explains the rating "
    "and lets you Shortlist it, which teaches the agent what you like."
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
    """'Tell me more': the rating explained in plain words."""
    s = latest_score(conn, pid)
    p = conn.execute("SELECT * FROM properties WHERE id = ?", (pid,)).fetchone()
    facts = json.loads(p["facts"] or "{}")
    addr = p["address"] or facts.get("address") or "this flat"
    lines = [f"<b>{_esc(addr)}</b>"]
    if not s:
        return "\n".join(lines + ["Not rated yet."])
    extra = json.loads(s["flags"])
    subs = json.loads(s["sub_scores"])
    why = extra.get("explain") or {}
    w = extra.get("weights") or load_weights(conn)
    lines.append(f"<b>Rated {s['total']:.1f}/10</b>, made up of:")
    for k in sorted(subs, key=lambda k: -w.get(k, 0)):
        lines.append(f"- {CRITERIA_NAMES.get(k, k)}: {subs[k]:g}/10 (counts for {w.get(k, 0):.0%})"
                     + (f", {_esc(why[k])}" if why.get(k) else ""))
    if extra.get("hard_fail"):
        lines.append("Ruled out because: " + _esc("; ".join(extra["hard_fail"])))
    confidence = {"High": "most facts are confirmed by the listing", "Medium": "some facts are estimated",
                  "Low": "several facts are missing or estimated"}.get(s["confidence"], "")
    if confidence:
        lines.append(f"How sure: {s['confidence'].lower()}, {confidence}")
    lines.append("")
    rent = facts.get("rent_pcm")
    if rent:
        lines.append(f"Rent £{rent:,.0f} a month" + (f", about £{extra['all_in_pcm']:,.0f} with bills" if extra.get("all_in_pcm") else ""))
    if facts.get("floor"):
        lines.append(_floor_text(facts["floor"]).capitalize())
    if facts.get("available_from"):
        lines.append(f"Available {'now' if facts['available_from'] == 'now' else 'from ' + facts['available_from']}")
    if facts.get("furnishing"):
        lines.append(facts["furnishing"].replace("_", " ").capitalize())
    flags = [f for f in extra.get("flags", []) if f != "size unverified"]
    if flags:
        lines.append("Worth checking: " + _esc("; ".join(flags)))
    hist = conn.execute(
        """SELECT s.observed_at, s.rent_pcm FROM listing_snapshots s JOIN listings l ON l.id = s.listing_id
           WHERE l.property_id = ? AND s.rent_pcm IS NOT NULL ORDER BY s.id""", (pid,)).fetchall()
    prices = []
    for h in hist:
        if not prices or abs(prices[-1][1] - h["rent_pcm"]) > 1:
            prices.append((h["observed_at"][:10], h["rent_pcm"]))
    if len(prices) > 1:
        lines.append("Price history: " + ", then ".join(f"£{r:,.0f} ({d[8:10]}/{d[5:7]})" for d, r in prices[-4:]))
    first = conn.execute("SELECT MIN(first_seen_at) AS t FROM listings WHERE property_id = ?", (pid,)).fetchone()["t"]
    if first:
        lines.append(f"First seen {first[8:10]}/{first[5:7]}")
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
        rows = eligible(conn, fresh_only=False)[:8]
        if not rows:
            tg.send("No live flats of 5.5/10 or more right now.")
        for pid, _, _ in rows:
            send_property(conn, tg, pid)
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
    elif cmd == "/today":
        from .notify import send_selection

        send_selection(conn, tg)
    elif cmd == "/shortlist":
        rows = conn.execute(
            """SELECT DISTINCT f.property_id FROM feedback f JOIN properties p ON p.id = f.property_id
               WHERE f.label = 'interested' AND (p.current_status NOT IN ('let_agreed', 'removed') OR p.current_status IS NULL)
               AND NOT EXISTS (SELECT 1 FROM feedback g WHERE g.property_id = f.property_id AND g.label = 'not_for_us')
               ORDER BY f.id DESC LIMIT 10"""
        ).fetchall()
        if not rows:
            tg.send("Nothing shortlisted yet. Tap Tell me more on a flat, then Shortlist it.")
        for r in rows:
            send_property(conn, tg, r["property_id"])
    elif cmd == "/weights":
        w = load_weights(conn)
        tg.send("How much each part counts in the rating now:\n" + "\n".join(
            f"- {CRITERIA_NAMES.get(k, k)}: {v:.0%}" for k, v in sorted(w.items(), key=lambda kv: -kv[1])))


def _has_feedback(conn: sqlite3.Connection, pid: int, label: str) -> bool:
    return conn.execute("SELECT 1 FROM feedback WHERE property_id = ? AND label = ?", (pid, label)).fetchone() is not None


def _rescore_all(conn: sqlite3.Connection, settings: Settings) -> None:
    from .app import transport_for
    from .scoring import rescore_changed

    rescore_changed(conn, settings.criteria, transport_for(settings), all_props=True)


def _maybe_retrain(conn: sqlite3.Connection, settings: Settings, tg: Telegram) -> None:
    """Every 5 reactions, compare shortlisted and rejected flats and nudge the weights."""
    before = load_weights(conn)
    after = learn.retrain(conn)
    if not after:
        return
    _rescore_all(conn, settings)
    moved = sorted(((k, after[k] - before.get(k, 0)) for k in after), key=lambda kv: -abs(kv[1]))
    moved = [(k, d) for k, d in moved if abs(d) >= 0.005][:3]
    if moved:
        tg.send("I compared the flats you shortlisted with the ones you turned down and fine-tuned the rating: "
                + ", ".join(f"{CRITERIA_NAMES.get(k, k)} {'up' if d > 0 else 'down'} to {after[k]:.0%}" for k, d in moved)
                + ". All flats are re-rated.")


def _handle_callback(conn: sqlite3.Connection, settings: Settings, tg: Telegram, data: str, user: str) -> None:
    action, _, rest = data.partition(":")
    try:
        if action == "nfu":
            pid = int(rest)
            learn.record_feedback(conn, pid, "not_for_us")
            p = conn.execute("SELECT address FROM properties WHERE id = ?", (pid,)).fetchone()
            keys = list(learn.REASONS)
            rows = [[(learn.REASONS[k][0], f"why:{pid}:{k}") for k in keys[i:i + 2]] for i in range(0, len(keys), 2)]
            tg.send(f"Hidden: {_esc(p['address'] if p else 'that flat')}. What put you off? I'll weigh that more from now on.", rows)
            _maybe_retrain(conn, settings, tg)
        elif action == "why":
            pid_s, _, reason = rest.partition(":")
            crit = learn.learn_from_reason(conn, int(pid_s), reason)
            if crit:
                _rescore_all(conn, settings)
                w = load_weights(conn)
                tg.send(f"Got it. {CRITERIA_NAMES[crit]} now counts for {w[crit]:.0%} of the rating, and all flats are re-rated.")
            else:
                tg.send("Got it, thanks.")
            _maybe_retrain(conn, settings, tg)
        elif action == "more":
            pid = int(rest)
            if not _has_feedback(conn, pid, "curious"):
                learn.record_feedback(conn, pid, "curious")
            btn = correspond.enquiry_button(conn, settings, pid)
            rows = [[btn]] if btn else []
            rows.append([("Shortlist it", f"like:{pid}"), ("Not for us", f"nfu:{pid}")])
            tg.send(details_text(conn, pid), rows)
        elif action == "like":
            pid = int(rest)
            if not _has_feedback(conn, pid, "interested"):
                learn.record_feedback(conn, pid, "interested")
            p = conn.execute("SELECT address FROM properties WHERE id = ?", (pid,)).fetchone()
            tg.send(f"Shortlisted: {_esc(p['address'] if p else 'that flat')}. I'll use it to learn what you like. /shortlist shows them all.")
            _maybe_retrain(conn, settings, tg)
        elif action == "enq":  # buttons on alerts sent before Enquire became a link
            pid = int(rest)
            learn.record_feedback(conn, pid, "interested")
            btn = correspond.enquiry_button(conn, settings, pid)
            tg.send("Your message is ready to send:", [[btn]] if btn else None)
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
