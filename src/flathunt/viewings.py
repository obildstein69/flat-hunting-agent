"""Viewings and your calendar, at $0 and without a Google Cloud project.

- Free/busy: read from your Google Calendar's private iCal address
  (Calendar settings > "Secret address in iCal format"), read-only
- Booking: after you confirm a slot in Telegram, the agent replies to the letting
  agent and emails a calendar invitation (.ics) to your calendar address, which
  Google Calendar adds automatically
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)
LONDON = ZoneInfo("Europe/London")
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _parse_dt(value: str, params: str) -> datetime:
    m = re.search(r"TZID=([^;:]+)", params)
    if re.fullmatch(r"\d{8}", value):
        d = datetime.strptime(value, "%Y%m%d")
        return d.replace(tzinfo=LONDON)
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC"))
    tz = ZoneInfo(m.group(1)) if m else LONDON
    return datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=tz)


def busy_intervals(ics_text: str, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Busy intervals in [start, end). Uses recurring_ical_events when installed, else a simple parser."""
    try:
        import icalendar
        import recurring_ical_events

        cal = icalendar.Calendar.from_ical(ics_text)
        out = []
        for ev in recurring_ical_events.of(cal).between(start, end):
            if str(ev.get("TRANSP", "")).upper() == "TRANSPARENT":
                continue
            s, e = ev["DTSTART"].dt, ev.get("DTEND", ev["DTSTART"]).dt
            if isinstance(s, date) and not isinstance(s, datetime):
                s = datetime.combine(s, time.min, LONDON)
                e = datetime.combine(e, time.min, LONDON)
            out.append((s.astimezone(LONDON), e.astimezone(LONDON)))
        return out
    except ImportError:
        pass
    text = re.sub(r"\r?\n[ \t]", "", ics_text)  # unfold lines
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        if "TRANSP:TRANSPARENT" in block:
            continue
        ms = re.search(r"^DTSTART([^:\n]*):(\S+)", block, re.M)
        me = re.search(r"^DTEND([^:\n]*):(\S+)", block, re.M)
        if not ms:
            continue
        s = _parse_dt(ms.group(2), ms.group(1))
        e = _parse_dt(me.group(2), me.group(1)) if me else s + timedelta(hours=1)
        if e > start and s < end:
            out.append((s.astimezone(LONDON), e.astimezone(LONDON)))
    return out


def fetch_busy(start: datetime, end: datetime) -> list[tuple[datetime, datetime]] | None:
    url = os.environ.get("GOOGLE_CALENDAR_ICS_URL", "")
    if not url:
        return None
    try:
        r = httpx.get(url, timeout=30, follow_redirects=True)
        r.raise_for_status()
        return busy_intervals(r.text, start, end)
    except Exception as exc:
        log.warning("calendar fetch failed: %s", exc)
        return None


def in_windows(dt: datetime, windows: list[dict], minutes: int) -> bool:
    local = dt.astimezone(LONDON)
    day = DAYS[local.weekday()]
    for w in windows:
        if day not in w["days"]:
            continue
        ws = datetime.combine(local.date(), time.fromisoformat(w["start"]), LONDON)
        we = datetime.combine(local.date(), time.fromisoformat(w["end"]), LONDON)
        if ws <= local and local + timedelta(minutes=minutes) <= we:
            return True
    return False


def is_free(dt: datetime, busy: list[tuple[datetime, datetime]] | None, minutes: int, buffer: int) -> bool | None:
    if busy is None:
        return None
    s = dt - timedelta(minutes=buffer)
    e = dt + timedelta(minutes=minutes + buffer)
    return not any(bs < e and be > s for bs, be in busy)


def check_slots(slots: list[str], profile: dict) -> list[dict]:
    """Annotate agent-proposed slots with window fit and calendar availability."""
    minutes = int(profile.get("viewing_minutes", 30))
    buffer = int(profile.get("travel_buffer_minutes", 20))
    parsed = []
    for s in slots:
        try:
            dt = datetime.fromisoformat(s)
            dt = dt.replace(tzinfo=LONDON) if dt.tzinfo is None else dt.astimezone(LONDON)
            parsed.append(dt)
        except ValueError:
            continue
    if not parsed:
        return []
    busy = fetch_busy(min(parsed) - timedelta(hours=2), max(parsed) + timedelta(hours=3))
    return [{
        "start": dt.isoformat(timespec="minutes"),
        "in_window": in_windows(dt, profile.get("viewing_windows", []), minutes),
        "free": is_free(dt, busy, minutes, buffer),
    } for dt in parsed]


def suggest_slots(profile: dict, days_ahead: int = 7, count: int = 3, now: datetime | None = None) -> list[str]:
    """Free slots in your viewing windows over the next days, for proposing to an agent."""
    now = (now or datetime.now(LONDON)).astimezone(LONDON)
    minutes = int(profile.get("viewing_minutes", 30))
    buffer = int(profile.get("travel_buffer_minutes", 20))
    busy = fetch_busy(now, now + timedelta(days=days_ahead + 1))
    out = []
    for d in range(1, days_ahead + 1):
        day = (now + timedelta(days=d)).date()
        for w in profile.get("viewing_windows", []):
            if DAYS[day.weekday()] not in w["days"]:
                continue
            t = datetime.combine(day, time.fromisoformat(w["start"]), LONDON)
            end = datetime.combine(day, time.fromisoformat(w["end"]), LONDON)
            while t + timedelta(minutes=minutes) <= end:
                if is_free(t, busy, minutes, buffer) is not False:
                    out.append(t.isoformat(timespec="minutes"))
                    break
                t += timedelta(minutes=30)
        if len(out) >= count:
            break
    return out


def invite_ics(start: datetime, minutes: int, summary: str, location: str, description: str, organizer: str, attendee: str) -> str:
    def fmt(dt: datetime) -> str:
        return dt.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")

    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

    end = start + timedelta(minutes=minutes)
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//flathunt//viewings//EN", "METHOD:REQUEST",
        "BEGIN:VEVENT", f"UID:{uuid.uuid4()}@flathunt", f"DTSTAMP:{fmt(datetime.now(ZoneInfo('UTC')))}",
        f"DTSTART:{fmt(start)}", f"DTEND:{fmt(end)}", f"SUMMARY:{esc(summary)}", f"LOCATION:{esc(location)}",
        f"DESCRIPTION:{esc(description)}", f"ORGANIZER:mailto:{organizer}",
        f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee}",
        "BEGIN:VALARM", "TRIGGER:-PT60M", "ACTION:DISPLAY", "DESCRIPTION:Viewing in 1 hour", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR", "",
    ])
