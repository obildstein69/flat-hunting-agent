"""Run one source end to end: collect, ingest, record health."""

from __future__ import annotations

import logging
import sqlite3
import traceback
from dataclasses import dataclass
from typing import Any

from .collectors.base import CollectContext, build
from .collectors.email_alerts import ImapAlertCollector
from .config import Settings
from .db import utcnow
from .dedup import dhash
from .geo.boundary import load_boundary
from .geo.geocode import geocode_postcode, geocode_street
from .http import PoliteClient
from .pipeline import IngestStats, hours_since_fetch_fn, needs_detail_fn, ingest, mark_removed, touch_seen

log = logging.getLogger(__name__)


@dataclass
class RunReport:
    source_id: str
    ok: bool
    stats: IngestStats
    notes: list[str]
    error: str | None = None


def boundary_for(settings: Settings):
    crit = settings.criteria
    loc = crit["location"]
    return load_boundary(
        str(settings.config_dir / loc["boundary_file"]), float(loc["edgware_road_buffer_m"]), float(loc["edge_tolerance_m"])
    )


def run_source(conn: sqlite3.Connection, settings: Settings, source: dict[str, Any], client: PoliteClient | None = None) -> RunReport:
    own_client = client is None
    client = client or PoliteClient(settings.user_agent)
    started = utcnow()
    run_id = conn.execute(
        "INSERT INTO source_runs(source_id, started_at) VALUES (?, ?)", (source["id"], started)
    ).lastrowid
    conn.commit()
    stats = IngestStats()
    notes: list[str] = []
    criteria = settings.criteria
    boundary = boundary_for(settings)

    def geocoder(pc: str):
        return geocode_postcode(conn, pc)

    def street_geocoder(street: str, district: str):
        return geocode_street(conn, street, district, settings.user_agent)

    def photo_hasher(url: str) -> str | None:
        try:
            r = client.get(url, retries=0)
            return dhash(r.content)
        except Exception as exc:  # photos are a nice-to-have for dedup
            log.debug("photo hash failed %s: %s", url, exc)
            return None

    try:
        collector = build(source)
        if isinstance(collector, ImapAlertCollector):
            from .collectors.email_alerts import PARSER_VERSION, REREAD_DAYS, rebuild_portal_email_flats

            done = conn.execute("SELECT value FROM meta WHERE key = 'portal_email_parser'").fetchone()
            if (done["value"] if done else None) != PARSER_VERSION:
                n = rebuild_portal_email_flats(conn)
                collector.source = {**collector.source, "since_days": REREAD_DAYS}
                conn.execute("INSERT INTO meta(key, value) VALUES ('portal_email_parser', ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (PARSER_VERSION,))
                notes.append(f"re-reading portal alert emails from the last {REREAD_DAYS} days ({n} listings reset)")
            # A portal alert that gave no listings is read again next time (its parser may have been fixed)
            collector.processed = {r[0] for r in conn.execute(
                "SELECT message_id FROM processed_emails WHERE COALESCE(listings_found, 0) > 0 OR sender NOT LIKE '%rightmove%' "
                "AND sender NOT LIKE '%zoopla%' AND sender NOT LIKE '%onthemarket%'")}
        ctx = CollectContext(client=client, hours_since_fetch=hours_since_fetch_fn(conn), needs_detail=needs_detail_fn(conn))
        result = collector.collect(ctx)
        notes.extend(result.notes)
        hasher = photo_hasher if source.get("photo_dedup", True) and collector.kind != "imap_alerts" else None
        for cand in result.candidates:
            try:
                ingest(conn, cand, boundary, criteria, stats, geocoder=geocoder, photo_hasher=hasher, street_geocoder=street_geocoder)
                conn.commit()
            except Exception:
                conn.rollback()
                log.exception("%s: failed to ingest %s", source["id"], cand.url)
                notes.append(f"ingest failed: {cand.url}")
        touch_seen(conn, source["id"], result.seen_external_ids)
        if result.complete:
            mark_removed(conn, source["id"], result.seen_external_ids, stats)
        if isinstance(collector, ImapAlertCollector):
            _ingest_agency_links(conn, settings, client, collector.agency_links, boundary, criteria, stats,
                                 geocoder, notes)
            for note in collector.agency_notes:
                conn.execute(
                    "INSERT INTO source_pages(source_id, content_hash, text, created_at) VALUES (?,?,?,?)",
                    (source["id"], "email", note[:500], utcnow()),
                )
            for m in collector.messages:
                conn.execute(
                    "INSERT INTO processed_emails(message_id, received_at, sender, subject, listings_found, processed_at) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(message_id) DO UPDATE SET listings_found = excluded.listings_found, processed_at = excluded.processed_at",
                    (m["message_id"], m["received_at"], m["sender"], m["subject"], m["listings_found"], utcnow()),
                )
        if collector.kind == "page_watch":
            _record_page_watch(conn, source["id"], notes)
        conn.execute(
            """UPDATE source_runs SET finished_at = ?, ok = 1, listings_seen = ?, listings_new = ?, listings_changed = ? WHERE id = ?""",
            (utcnow(), stats.seen, stats.new_listings, stats.changed, run_id),
        )
        conn.execute(
            "UPDATE sources SET last_run_at = ?, last_success_at = ?, consecutive_errors = 0, last_error = NULL WHERE id = ?",
            (started, utcnow(), source["id"]),
        )
        conn.commit()
        return RunReport(source["id"], True, stats, notes)
    except Exception as exc:
        conn.rollback()
        err = f"{type(exc).__name__}: {exc}"
        log.warning("%s failed: %s", source["id"], err)
        log.debug(traceback.format_exc())
        conn.execute("UPDATE source_runs SET finished_at = ?, ok = 0, error = ? WHERE id = ?", (utcnow(), err[:1000], run_id))
        conn.execute(
            "UPDATE sources SET last_run_at = ?, consecutive_errors = consecutive_errors + 1, last_error = ? WHERE id = ?",
            (started, err[:1000], source["id"]),
        )
        conn.commit()
        return RunReport(source["id"], False, stats, notes, err)
    finally:
        if own_client:
            client.close()


def _ingest_agency_links(conn, settings, client, links, boundary, criteria, stats, geocoder, notes) -> None:
    """Fetch listings linked from agency mailing-list emails through their own source's parser."""
    from .collectors.generic import GenericHtmlCollector
    from .collectors.html_extract import parse_detail

    by_id = {s["id"]: s for s in settings.sources}
    for source_id, url in links:
        src = by_id.get(source_id)
        if not src:
            continue
        coll = GenericHtmlCollector(src)
        ext = coll.external_id(url)
        if conn.execute("SELECT 1 FROM listings WHERE source_id = ? AND external_id = ?", (source_id, ext)).fetchone():
            continue
        try:
            r = client.get(url)
            cand = parse_detail(r.text, str(r.url), source_id, ext)
            cand.channel = "agency_email"
            cand.agent_name = cand.agent_name or src.get("organisation", "")
            ingest(conn, cand, boundary, criteria, stats, geocoder=geocoder)
            conn.commit()
        except Exception as exc:
            notes.append(f"agency email link failed {url}: {exc}")


def _record_page_watch(conn: sqlite3.Connection, source_id: str, notes: list[str]) -> None:
    h = next((x.split(":", 1)[1] for x in notes if x.startswith("page_hash:")), None)
    text = next((x.split(":", 1)[1] for x in notes if x.startswith("page_text:")), "")
    if not h:
        return
    last = conn.execute(
        "SELECT content_hash FROM source_pages WHERE source_id = ? ORDER BY id DESC LIMIT 1", (source_id,)
    ).fetchone()
    if last is None or last["content_hash"] != h:
        # The first capture is a baseline, so it is stored as already notified
        conn.execute(
            "INSERT INTO source_pages(source_id, content_hash, text, created_at, notified_at) VALUES (?,?,?,?,?)",
            (source_id, h, text, utcnow(), utcnow() if last is None else None),
        )
