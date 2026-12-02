"""The always-on service: collectors on their intervals, scoring, alerts, replies."""

from __future__ import annotations

import logging
import os
import time
import signal
import sqlite3
import threading
from datetime import datetime

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from . import bot, enrich, floorplan, notify
from .config import Settings, get_settings
from .db import connect, init_db, sync_sources
from .geo.transport import load_transport
from .http import PoliteClient
from .runner import run_source
from .scoring import rescore_changed
from .telegram import Telegram

log = logging.getLogger(__name__)
LONDON = "Europe/London"
_lock = threading.Lock()  # one writer at a time keeps SQLite simple


def transport_for(settings: Settings):
    geo = settings.config_dir / "geodata"
    return load_transport(str(geo) if geo.exists() else None)


def score_and_alert(conn: sqlite3.Connection, settings: Settings, tg: Telegram | None) -> None:
    criteria = settings.criteria
    transport = transport_for(settings)
    floorplan.fill_sizes(conn, criteria, settings.user_agent)  # free OCR of floor plans for flats with no size
    changed = rescore_changed(conn, criteria, transport)
    promising = {pid: s.total for pid, s, _ in changed if not s.hard_fail and s.total >= 5.0}
    # Flats ruled out only because nothing gives their size: let Claude estimate it from the photos
    size_only = ("size not given", "size and number of bedrooms unknown")
    for pid, s, _ in changed:
        if s.hard_fail and all(h.startswith(size_only) for h in s.hard_fail):
            promising.setdefault(pid, 6.0)
    if promising:
        enriched = enrich.enrich(conn, list(promising), promising)
        if enriched:
            rescore_changed(conn, criteria, transport)
    if tg and tg.configured and not bot.paused(conn):
        notify.send_instant(conn, tg)
    if tg and tg.configured:
        from . import ai

        note = ai.spend_notice(conn)
        if note:
            tg.send(note)


def cycle(settings: Settings, source: dict, tg: Telegram | None) -> None:
    with _lock:
        conn = connect(settings.db_path)
        try:
            with PoliteClient(settings.user_agent) as client:
                rep = run_source(conn, settings, source, client)
            log.info("%s: ok=%s seen=%d new_props=%d new_listings=%d changed=%d %s", source["id"], rep.ok, rep.stats.seen,
                     rep.stats.new_properties, rep.stats.new_listings, rep.stats.changed, rep.error or "")
            score_and_alert(conn, settings, tg)
        finally:
            conn.close()


def digest(settings: Settings, tg: Telegram, label: str) -> None:
    with _lock:
        conn = connect(settings.db_path)
        try:
            if not bot.paused(conn):
                notify.send_digest(conn, tg, label)
        finally:
            conn.close()


def replies(settings: Settings, tg: Telegram) -> None:
    with _lock:
        conn = connect(settings.db_path)
        try:
            bot.process_replies(conn, settings, tg)
        finally:
            conn.close()


def serve() -> None:
    settings = get_settings()
    conn = connect(settings.db_path)
    init_db(conn)
    sync_sources(conn, settings.sources)
    conn.close()
    tg = Telegram()
    if not tg.configured:
        log.warning("Telegram not configured: collecting and scoring only")
    sched = BlockingScheduler(timezone=LONDON)
    for i, src in enumerate(settings.sources):
        if not src.get("enabled", True):
            continue
        minutes = int(src.get("interval_minutes", 30))
        sched.add_job(cycle, "interval", minutes=minutes, args=[settings, src, tg], id=src["id"],
                      next_run_time=datetime.now().astimezone(), jitter=60, max_instances=1, coalesce=True,
                      misfire_grace_time=300)
    if tg.configured:
        sched.add_job(digest, CronTrigger(hour=12, minute=0, timezone=LONDON), args=[settings, tg, "12:00"], id="digest_noon")
        sched.add_job(digest, CronTrigger(hour=18, minute=0, timezone=LONDON), args=[settings, tg, "18:00"], id="digest_evening")
        if os.environ.get("SMTP_HOST"):
            sched.add_job(replies, "interval", minutes=10, args=[settings, tg], id="replies", max_instances=1, coalesce=True)
        stop = threading.Event()
        threading.Thread(target=bot.poll_forever, args=(settings, tg, stop), daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *_: (stop.set(), sched.shutdown(wait=False)))
    log.info("flathunt running with %d jobs", len(sched.get_jobs()))
    sched.start()


# ---- One-shot mode for a scheduler such as GitHub Actions -------------------

def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    r = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r["value"] if r else None


def _due(conn: sqlite3.Connection, src: dict, now: datetime, slack_minutes: int) -> bool:
    r = conn.execute("SELECT last_run_at FROM sources WHERE id = ?", (src["id"],)).fetchone()
    if not r or not r["last_run_at"]:
        return True
    age = (now - datetime.fromisoformat(r["last_run_at"])).total_seconds() / 60
    return age >= int(src.get("interval_minutes", 30)) - slack_minutes


def digest_due(conn: sqlite3.Connection, london_now: datetime) -> str | None:
    """Which digest a late-running tick still owes today: '18:00', '12:00' or None."""
    today = london_now.date().isoformat()
    if london_now.hour >= 18:
        return None if _meta(conn, "digest_18:00") == today else "18:00"
    if london_now.hour >= 12:
        return None if _meta(conn, "digest_12:00") == today else "12:00"
    return None


def tick(slack_minutes: int = 10, listen_seconds: int = 0) -> dict:
    """Run everything that is due once, then exit.

    Sources run when their interval has passed (less `slack_minutes`, so a
    30-minute schedule that fires a little early still picks them up). The
    12:00 and 18:00 digests are sent by the first tick after those times, so a
    delayed scheduler never skips one. Telegram button taps queued since the
    last tick are handled at the start and end.
    """
    from datetime import timezone
    from zoneinfo import ZoneInfo

    from .db import utcnow

    settings = get_settings()
    conn = connect(settings.db_path)
    init_db(conn)
    sync_sources(conn, settings.sources)
    tg = Telegram()
    summary = {"sources": 0, "failed": 0, "updates": 0, "digest": None}

    def telegram_updates(timeout: int = 0) -> bool:
        if not tg.configured:
            return False
        off = _meta(conn, "tg_offset")
        try:
            for upd in tg.get_updates(int(off) if off else None, timeout=timeout):
                bot._set_meta(conn, "tg_offset", str(upd["update_id"] + 1))
                conn.commit()
                bot.handle_update(conn, settings, tg, upd)
                summary["updates"] += 1
        except Exception as exc:
            log.warning("Telegram updates failed: %s", type(exc).__name__)
            return False
        return True

    def maybe_digest() -> None:
        label = digest_due(conn, datetime.now(ZoneInfo(LONDON)))
        if label and tg.configured:
            if not bot.paused(conn):
                notify.send_digest(conn, tg, label)
            today = datetime.now(ZoneInfo(LONDON)).date().isoformat()
            bot._set_meta(conn, f"digest_{label}", today)
            if label == "18:00":
                bot._set_meta(conn, "digest_12:00", today)
            conn.commit()
            summary["digest"] = label

    started = time.monotonic()
    try:
        telegram_updates()
        now = datetime.now(timezone.utc)
        with PoliteClient(settings.user_agent) as client:
            for src in settings.sources:
                if not src.get("enabled", True) or not _due(conn, src, now, slack_minutes):
                    continue
                rep = run_source(conn, settings, src, client)
                summary["sources"] += 1
                summary["failed"] += 0 if rep.ok else 1
        score_and_alert(conn, settings, tg if tg.configured else None)
        if tg.configured and os.environ.get("SMTP_HOST"):
            bot.process_replies(conn, settings, tg)
        maybe_digest()
        # Stay on the line for button taps and commands so they are answered in seconds
        deadline = started + listen_seconds
        while True:
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                break
            maybe_digest()  # 12pm and 6pm updates go out on time even mid-listen
            if not telegram_updates(timeout=min(remaining, 50)):
                if not tg.configured:
                    break
                time.sleep(min(remaining, 10))
        bot._set_meta(conn, "last_tick_at", utcnow())
        conn.commit()
    finally:
        conn.close()
    return summary
