"""The always-on service: collectors on their intervals, scoring, alerts, replies."""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import threading
from datetime import datetime

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from . import bot, enrich, notify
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
    changed = rescore_changed(conn, criteria, transport)
    promising = {pid: s.total for pid, s, _ in changed if not s.hard_fail and s.total >= 5.0}
    if promising:
        enriched = enrich.enrich(conn, list(promising), promising)
        if enriched:
            rescore_changed(conn, criteria, transport)
    if tg and tg.configured and not bot.paused(conn):
        notify.send_instant(conn, tg)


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
