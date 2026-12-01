"""Emails with letting agents. Nothing is sent without your approval in Telegram.

Flow: you press "Enquire" -> a draft is built from config/profile.yaml and the
listing -> you see it in Telegram with "Send" / "Cancel" -> only "Send" writes
an approval record and sends it over SMTP from your address. Replies are read
over IMAP, matched to the conversation, summarised, and any proposed viewing
times are offered to you as buttons.
"""

from __future__ import annotations

import email
import imaplib
import json
import logging
import os
import re
import smtplib
import sqlite3
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any
from urllib.parse import quote


from .config import Settings
from .db import utcnow

log = logging.getLogger(__name__)


class SendBlocked(Exception):
    pass


def _profile(settings: Settings) -> dict[str, Any]:
    return settings.yaml("profile.yaml")


def agent_contact(conn: sqlite3.Connection, settings: Settings, pid: int) -> tuple[str | None, str | None, str | None]:
    """(email, agent name, listing url) for the best live listing of a property."""
    agents_cfg = (settings.yaml("agents.yaml").get("agents") or {}) if (settings.config_dir / "agents.yaml").exists() else {}
    rows = conn.execute(
        """SELECT l.id, l.url, l.agent_name, l.channel, s.organisation_id FROM listings l JOIN sources s ON s.id = l.source_id
           WHERE l.property_id = ? AND l.status != 'removed' ORDER BY CASE l.channel WHEN 'website' THEN 0 ELSE 1 END, l.first_seen_at""",
        (pid,),
    ).fetchall()
    for r in rows:
        snap = conn.execute("SELECT data FROM listing_snapshots WHERE listing_id = ? ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
        raw = json.loads(snap["data"]).get("raw", {}) if snap else {}
        for addr in raw.get("agent_emails") or []:
            return addr, r["agent_name"], r["url"]
        name = r["agent_name"]
        if not name and r["organisation_id"]:
            org = conn.execute("SELECT name FROM organisations WHERE id = ?", (r["organisation_id"],)).fetchone()
            name = org["name"] if org else None
        entry = agents_cfg.get(name) if name else None
        email_ = entry.get("email") if isinstance(entry, dict) else entry
        if email_:
            return email_, name, r["url"]
    if rows:
        return None, rows[0]["agent_name"], rows[0]["url"]
    return None, None, None


def _agents_cfg(settings: Settings) -> dict[str, Any]:
    if not (settings.config_dir / "agents.yaml").exists():
        return {}
    return settings.yaml("agents.yaml").get("agents") or {}


def _uk_mobile(num: str) -> str | None:
    """'07700 900123' or '+44 7700 900123' as '447700900123'; None for landlines (not on WhatsApp)."""
    d = re.sub(r"\D", "", num or "")
    if d.startswith("0044"):
        d = d[2:]
    if d.startswith("07") and len(d) == 11:
        d = "44" + d[1:]
    return d if d.startswith("447") and len(d) == 12 else None


def contact_channels(conn: sqlite3.Connection, settings: Settings, pid: int) -> dict[str, Any]:
    """Best ways to reach whoever lets this flat: WhatsApp number, email, agent name, listing url."""
    cfg = _agents_cfg(settings)
    out: dict[str, Any] = {"whatsapp": None, "email": None, "agent": None, "url": None}
    rows = conn.execute(
        """SELECT l.id, l.url, l.agent_name, l.channel, s.organisation_id FROM listings l JOIN sources s ON s.id = l.source_id
           WHERE l.property_id = ? AND l.status != 'removed' ORDER BY CASE l.channel WHEN 'website' THEN 0 ELSE 1 END, l.first_seen_at""",
        (pid,),
    ).fetchall()
    for r in rows:
        out["url"] = out["url"] or r["url"]
        snap = conn.execute("SELECT data FROM listing_snapshots WHERE listing_id = ? ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
        raw = json.loads(snap["data"]).get("raw", {}) if snap else {}
        name = r["agent_name"]
        if not name and r["organisation_id"]:
            org = conn.execute("SELECT name FROM organisations WHERE id = ?", (r["organisation_id"],)).fetchone()
            name = org["name"] if org else None
        out["agent"] = out["agent"] or name
        entry = cfg.get(name) if name else None
        if isinstance(entry, str):
            entry = {"email": entry}
        entry = entry or {}
        # A WhatsApp link on the agent's own page works even for an office line (WhatsApp Business)
        if raw.get("agent_whatsapp"):
            d = re.sub(r"\D", "", raw["agent_whatsapp"])
            out["whatsapp"] = out["whatsapp"] or ("44" + d[1:] if d.startswith("0") else d)
        for num in [entry.get("whatsapp") or ""] + list(raw.get("agent_phones") or []):
            out["whatsapp"] = out["whatsapp"] or _uk_mobile(num)
        out["email"] = out["email"] or next(iter(raw.get("agent_emails") or []), None) or entry.get("email") or None
    return out


def pitch(conn: sqlite3.Connection, settings: Settings, pid: int, short: bool = False) -> tuple[str, str]:
    """(subject, message) asking for a viewing soon, presenting you at your best."""
    prof = _profile(settings)
    p = conn.execute("SELECT * FROM properties WHERE id = ?", (pid,)).fetchone()
    facts = json.loads(p["facts"] or "{}")
    addr = (p["address"] or facts.get("address") or "the flat").split(",")[0].strip()
    beds = facts.get("bedrooms")
    rent = facts.get("rent_pcm")
    what = f"the {beds}-bedroom flat on {addr}" if beds else f"the flat on {addr}"
    if rent:
        what += f" (£{rent:,.0f} pcm)"
    first = (prof.get("sender_name") or "").split()[0] if prof.get("sender_name") else ""
    summary = " ".join((prof.get("summary") or "").split())
    move_in = prof.get("move_in") or "soon"
    body = (
        f"Hello, I've just seen {what} and it looks like exactly what we're looking for. "
        "Could we arrange a viewing in the next few days? We're flexible, including early evenings and Saturday mornings.\n\n"
        f"A little about us: {summary}\n\n"
        f"We're looking to move in {move_in}. Thank you, and I look forward to hearing from you.\n\n"
        f"{first or prof.get('sender_name', '')}"
        + (f"\n{prof['phone']}" if prof.get("phone") else "")
    )
    subject = f"Viewing request: {beds}-bed on {addr}" if beds else f"Viewing request: {addr}"
    return subject, body


def enquiry_button(conn: sqlite3.Connection, settings: Settings, pid: int) -> tuple[str, str] | None:
    """The 'Enquire' button: WhatsApp if there is a mobile, else a Gmail draft, else the listing page.

    You send it yourself: the link only opens the app with the message written.
    """
    ch = contact_channels(conn, settings, pid)
    subject, body = pitch(conn, settings, pid)
    if ch["whatsapp"]:
        return "Enquire on WhatsApp", f"https://wa.me/{ch['whatsapp']}?text={quote(body)}"
    if ch["email"]:
        return "Enquire by email", ("https://mail.google.com/mail/?view=cm&fs=1"
                                    f"&to={quote(ch['email'])}&su={quote(subject)}&body={quote(body)}")
    if ch["url"]:
        return "Enquire on the listing", ch["url"]
    return None


def build_enquiry(conn: sqlite3.Connection, settings: Settings, pid: int) -> int:
    """Create a draft enquiry. Returns the message id (table `messages`)."""
    prof = _profile(settings)
    p = conn.execute("SELECT * FROM properties WHERE id = ?", (pid,)).fetchone()
    facts = json.loads(p["facts"] or "{}")
    to, agent_name, url = agent_contact(conn, settings, pid)
    addr = p["address"] or facts.get("address") or "the flat"
    beds = facts.get("bedrooms")
    rent = facts.get("rent_pcm")
    subject = f"Enquiry: {beds} bed, {addr}" if beds else f"Enquiry: {addr}"
    greeting = f"Dear {agent_name.split(',')[0]}" if agent_name else "Hello"
    body = (
        f"{greeting},\n\n"
        f"I am writing about the flat at {addr}"
        + (f" advertised at £{rent:,.0f} pcm" if rent else "")
        + (f" ({url})" if url else "")
        + ".\n\n"
        f"{prof['summary'].strip()}\n\n"
        f"We are looking to move in {prof['move_in']}. Could you confirm the flat is still available, "
        "and suggest a time to view? Weekday evenings or Saturday mornings suit us best.\n\n"
        "It would also help to know the floor, whether there is a lift, the council tax band and the EPC rating, "
        "if these are not already in the particulars.\n\n"
        f"{prof['signature'].strip()}"
        + (f"\n{prof['phone']}" if prof.get("phone") else "")
    )
    now = utcnow()
    conv = conn.execute(
        "INSERT INTO conversations(property_id, agent_email, agent_name, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (pid, to, agent_name, "draft", now, now),
    ).lastrowid
    mid = conn.execute(
        "INSERT INTO messages(conversation_id, direction, subject, body, status, created_at) VALUES (?,?,?,?,?,?)",
        (conv, "out", subject, body, "draft", now),
    ).lastrowid
    conn.commit()
    return int(mid)


def approve_and_send(conn: sqlite3.Connection, settings: Settings, message_row_id: int, approved_by: str) -> str:
    """Record the approval, then send. Raises SendBlocked when a rule forbids it."""
    m = conn.execute(
        "SELECT m.*, c.agent_email, c.id AS conv_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id = ?",
        (message_row_id,),
    ).fetchone()
    if m is None or m["status"] != "draft":
        raise SendBlocked("this draft was already sent or cancelled")
    if not m["agent_email"]:
        raise SendBlocked("no email address for this agent; use the listing's enquiry form (text above)")
    limits = _profile(settings).get("limits", {})
    since = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
    sent_today = conn.execute("SELECT COUNT(*) FROM messages WHERE direction = 'out' AND sent_at >= ?", (since,)).fetchone()[0]
    if sent_today >= int(limits.get("max_emails_per_day", 10)):
        raise SendBlocked("daily email limit reached")
    if re.search(r"\b(?:passport|bank statement|payslip|account number|sort code|national insurance)\b", m["body"], re.I):
        raise SendBlocked("draft mentions documents or financial details; edit and send it yourself")
    now = utcnow()
    conn.execute("INSERT INTO approvals(action, ref_id, approved_by, approved_at) VALUES (?,?,?,?)",
                 ("send_email", message_row_id, approved_by, now))
    conn.commit()
    msg_id = send_email(m["agent_email"], m["subject"], m["body"], in_reply_to=_last_inbound_id(conn, m["conv_id"]))
    conn.execute("UPDATE messages SET status = 'sent', sent_at = ?, message_id = ? WHERE id = ?", (utcnow(), msg_id, message_row_id))
    conn.execute("UPDATE conversations SET status = 'sent', updated_at = ? WHERE id = ?", (utcnow(), m["conv_id"]))
    conn.commit()
    return m["agent_email"]


def _last_inbound_id(conn: sqlite3.Connection, conv_id: int) -> str | None:
    r = conn.execute(
        "SELECT message_id FROM messages WHERE conversation_id = ? AND direction = 'in' ORDER BY id DESC LIMIT 1", (conv_id,)
    ).fetchone()
    return r["message_id"] if r else None


def send_email(to: str, subject: str, body: str, in_reply_to: str | None = None, attachments: list[tuple[str, bytes, str]] | None = None) -> str:
    host = os.environ.get("SMTP_HOST", "")
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("MAIL_FROM", user)
    name = os.environ.get("MAIL_FROM_NAME", "")
    if not (host and user and password and sender):
        raise SendBlocked("SMTP_HOST, SMTP_USER, SMTP_PASSWORD and MAIL_FROM must be set")
    msg = EmailMessage()
    msg["From"] = f"{name} <{sender}>" if name else sender
    msg["To"] = to
    msg["Subject"] = subject
    msg_id = make_msgid(domain=sender.split("@")[-1])
    msg["Message-ID"] = msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    for filename, data, mime in attachments or []:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    port = int(os.environ.get("SMTP_PORT", "587"))
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=60) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls()
            s.login(user, password)
            s.send_message(msg)
    return msg_id


def _plain_body(msg: email.message.Message) -> str:
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/plain" and part.get_content_disposition() != "attachment":
            payload = part.get_payload(decode=True)
            if payload:
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if payload:
                from bs4 import BeautifulSoup

                return BeautifulSoup(payload, "lxml").get_text("\n", strip=True)
    return ""


def _strip_quoted(text: str) -> str:
    """Drop the quoted history below the agent's new text."""
    cut = re.split(r"\n(?:On .{5,80}wrote:|-----Original Message-----|From: .+\nSent: )", text, maxsplit=1)
    return cut[0].strip()


def poll_replies(conn: sqlite3.Connection, settings: Settings, since_days: int = 7) -> list[dict[str, Any]]:
    """Find agent replies to our sent emails. Returns new inbound messages (read-only IMAP)."""
    if not (settings.imap_host and settings.imap_user and settings.imap_password):
        return []
    ours = {r["message_id"]: r["conversation_id"] for r in conn.execute(
        "SELECT message_id, conversation_id FROM messages WHERE direction = 'out' AND message_id IS NOT NULL")}
    by_sender = {r["agent_email"].lower(): r["id"] for r in conn.execute(
        "SELECT id, agent_email FROM conversations WHERE agent_email IS NOT NULL AND status IN ('sent', 'replied', 'viewing_proposed')")}
    if not ours and not by_sender:
        return []
    seen = {r["message_id"] for r in conn.execute("SELECT message_id FROM messages WHERE direction = 'in'")}
    since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")
    found = []
    with imaplib.IMAP4_SSL(settings.imap_host) as imap:
        imap.login(settings.imap_user, settings.imap_password)
        imap.select(settings.imap_folder, readonly=True)
        typ, data = imap.search(None, "SINCE", since)
        for num in (data[0].split() if typ == "OK" and data and data[0] else []):
            typ, msgdata = imap.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO REFERENCES FROM)])")
            if typ != "OK" or not msgdata or not isinstance(msgdata[0], tuple):
                continue
            hdr = email.message_from_bytes(msgdata[0][1])
            mid = (hdr.get("Message-ID") or "").strip()
            if not mid or mid in seen:
                continue
            refs = f"{hdr.get('In-Reply-To', '')} {hdr.get('References', '')}"
            conv = next((cid for our_id, cid in ours.items() if our_id and our_id in refs), None)
            sender = parseaddr(hdr.get("From", ""))[1].lower()
            if conv is None:
                conv = by_sender.get(sender)
            if conv is None:
                continue
            typ, full = imap.fetch(num, "(BODY.PEEK[])")
            if typ != "OK" or not isinstance(full[0], tuple):
                continue
            msg = email.message_from_bytes(full[0][1])
            body = _strip_quoted(_plain_body(msg))
            subject = str(email.header.make_header(email.header.decode_header(msg.get("Subject", ""))))
            row = conn.execute(
                "INSERT INTO messages(conversation_id, direction, message_id, subject, body, status, created_at) VALUES (?,?,?,?,?,?,?)",
                (conv, "in", mid, subject, body, "received", utcnow()),
            ).lastrowid
            conn.execute("UPDATE conversations SET status = 'replied', updated_at = ? WHERE id = ?", (utcnow(), conv))
            conn.commit()
            seen.add(mid)
            found.append({"message_row_id": row, "conversation_id": conv, "sender": sender, "subject": subject, "body": body})
    return found


_DAYS = "monday|tuesday|wednesday|thursday|friday|saturday|sunday"


def find_slots_without_ai(text: str, today: datetime) -> list[str]:
    """Rule-based extraction of 'Tuesday at 6pm' / '3rd December 10:30' style proposals."""
    from dateutil import parser as dp

    out: list[str] = []
    for m in re.finditer(
        rf"\b((?:{_DAYS})?\s*(?:\d{{1,2}}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*)?)\s*(?:at|@|from)?\s*(\d{{1,2}}(?::|\.)?\d{{0,2}}\s*(?:am|pm))",
        text, re.I,
    ):
        day_part, time_part = m.group(1).strip(), m.group(2).replace(".", ":")
        if not day_part:
            continue
        try:
            base = today.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
            dt = dp.parse(f"{day_part} {time_part}", default=base, dayfirst=True, fuzzy=True)
            if re.fullmatch(rf"(?:{_DAYS})", day_part.strip(), re.I):
                target = [d.lower() for d in _DAYS.split("|")].index(day_part.strip().lower())
                delta = (target - base.weekday()) % 7 or 7
                dt = (base + timedelta(days=delta)).replace(hour=dt.hour, minute=dt.minute)
            if dt < base:
                dt = dt.replace(year=dt.year + 1)
            out.append(dt.strftime("%Y-%m-%dT%H:%M"))
        except (ValueError, OverflowError):
            continue
    return list(dict.fromkeys(out))[:6]
