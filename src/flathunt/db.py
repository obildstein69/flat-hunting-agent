"""SQLite database: schema, migrations and small query helpers.

One row per physical flat in `properties`; one row per advert in `listings`
(many listings can point to one property after deduplication); every change
to price, status or text is kept in `listing_snapshots` for history.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS organisations (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'agency',      -- estate, landlord, agency, portal
    tier INTEGER,                              -- 1 = institutional estate ... 4 = private
    quality REAL,                              -- 0-10, adjustable by the user
    website TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,                       -- 'hdwe', 'glp', 'rightmove_email'
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                        -- collector type
    organisation_id INTEGER REFERENCES organisations(id),
    url TEXT,
    interval_minutes INTEGER NOT NULL DEFAULT 30,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    last_success_at TEXT,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    ok INTEGER,
    listings_seen INTEGER DEFAULT 0,
    listings_new INTEGER DEFAULT 0,
    listings_changed INTEGER DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS properties (
    id INTEGER PRIMARY KEY,
    address TEXT,
    address_key TEXT,
    street TEXT,
    postcode TEXT,
    district TEXT,
    uprn TEXT,
    lat REAL,
    lng REAL,
    location_precision TEXT,                   -- exact, postcode, district, unknown
    boundary_status TEXT,                      -- inside, near_edge, outside, edgware_buffer, unknown
    boundary_zone TEXT,                        -- core, covent_garden
    floor TEXT,
    size_sqm REAL,
    bedrooms INTEGER,
    bathrooms INTEGER,
    building TEXT,
    landlord_org_id INTEGER REFERENCES organisations(id),
    managing_agent_org_id INTEGER REFERENCES organisations(id),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    current_rent_pcm REAL,
    current_status TEXT,
    phase1_verdict TEXT,                       -- candidate, rejected, needs_info
    phase1_reasons TEXT,                       -- JSON list
    facts TEXT                                 -- JSON: merged best-known facts with evidence
);
CREATE INDEX IF NOT EXISTS ix_properties_address_key ON properties(address_key);
CREATE INDEX IF NOT EXISTS ix_properties_postcode ON properties(postcode);
CREATE INDEX IF NOT EXISTS ix_properties_district ON properties(district);
CREATE INDEX IF NOT EXISTS ix_properties_verdict ON properties(phase1_verdict);

CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    property_id INTEGER NOT NULL REFERENCES properties(id),
    source_id TEXT NOT NULL REFERENCES sources(id),
    external_id TEXT NOT NULL,
    url TEXT NOT NULL,
    channel TEXT NOT NULL,                     -- website, portal_email, agency_email
    agent_name TEXT,
    title TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_fetched_at TEXT,
    status TEXT,
    rent_pcm REAL,
    match_method TEXT,                         -- new, same_listing, address, geo_attributes, photo, street_attributes
    match_confidence REAL,
    UNIQUE (source_id, external_id)
);
CREATE INDEX IF NOT EXISTS ix_listings_property ON listings(property_id);

CREATE TABLE IF NOT EXISTS listing_snapshots (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    observed_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT,
    rent_pcm REAL,
    available_from TEXT,
    furnishing TEXT,
    data TEXT NOT NULL                         -- JSON of the full candidate
);
CREATE INDEX IF NOT EXISTS ix_snapshots_listing ON listing_snapshots(listing_id);

CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY,
    property_id INTEGER REFERENCES properties(id),
    listing_id INTEGER REFERENCES listings(id),
    kind TEXT NOT NULL,                        -- photo, floorplan, epc
    url TEXT NOT NULL,
    dhash TEXT,                                -- 64-bit perceptual hash, hex
    first_seen_at TEXT NOT NULL,
    UNIQUE (listing_id, url)
);
CREATE INDEX IF NOT EXISTS ix_media_dhash ON media(dhash);

CREATE TABLE IF NOT EXISTS assessments (
    -- Phase 2: every extracted or derived fact, with its evidence level and origin
    id INTEGER PRIMARY KEY,
    property_id INTEGER NOT NULL REFERENCES properties(id),
    field TEXT NOT NULL,
    value TEXT,
    evidence TEXT NOT NULL,                    -- stated, inferred, estimated, unknown
    origin TEXT,                               -- listing id, model name, rule name
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scores (
    -- Phase 2: weighted 0-10 score per property per rules version
    id INTEGER PRIMARY KEY,
    property_id INTEGER NOT NULL REFERENCES properties(id),
    rules_version TEXT NOT NULL,
    total REAL,
    confidence TEXT,
    sub_scores TEXT,
    reasons TEXT,
    flags TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    -- What changed and when: new property, price drop, relist, status change.
    -- Phase 3 notifications read from here.
    id INTEGER PRIMARY KEY,
    property_id INTEGER NOT NULL REFERENCES properties(id),
    listing_id INTEGER REFERENCES listings(id),
    kind TEXT NOT NULL,                        -- new_property, new_listing, price_change, status_change, relisted
    detail TEXT,
    created_at TEXT NOT NULL,
    notified_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_unnotified ON events(notified_at);

CREATE TABLE IF NOT EXISTS processed_emails (
    message_id TEXT PRIMARY KEY,
    received_at TEXT,
    sender TEXT,
    subject TEXT,
    listings_found INTEGER,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_pages (
    -- page_watch sources: one row per detected change of the watched page
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id),
    content_hash TEXT NOT NULL,
    text TEXT,
    created_at TEXT NOT NULL,
    notified_at TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    property_id INTEGER REFERENCES properties(id),
    kind TEXT NOT NULL,                        -- instant, digest, price_drop, relisted, source_change, system
    score REAL,
    telegram_message_id INTEGER,
    sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_notifications_property ON notifications(property_id);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY,
    property_id INTEGER NOT NULL REFERENCES properties(id),
    label TEXT NOT NULL,                       -- interested, not_for_us
    reason TEXT,
    score_at_time REAL,
    sub_scores TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    -- One thread with an agent about one property
    id INTEGER PRIMARY KEY,
    property_id INTEGER NOT NULL REFERENCES properties(id),
    agent_email TEXT,
    agent_name TEXT,
    status TEXT NOT NULL,                      -- draft, approved, sent, replied, viewing_proposed, viewing_booked, closed
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    direction TEXT NOT NULL,                   -- out, in
    message_id TEXT,                           -- RFC 5322 Message-ID
    subject TEXT,
    body TEXT,
    status TEXT NOT NULL,                      -- draft, approved, sent, received, cancelled
    created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_messages_msgid ON messages(message_id);

CREATE TABLE IF NOT EXISTS approvals (
    -- Audit trail: nothing leaves the system without a row here
    id INTEGER PRIMARY KEY,
    action TEXT NOT NULL,                      -- send_email, book_viewing
    ref_id INTEGER NOT NULL,
    approved_by TEXT NOT NULL,                 -- Telegram user id
    approved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS viewings (
    id INTEGER PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    property_id INTEGER NOT NULL REFERENCES properties(id),
    proposed_slots TEXT,                       -- JSON list of ISO datetimes
    confirmed_start TEXT,
    status TEXT NOT NULL,                      -- proposed, confirmed, cancelled
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS geocode_cache (
    query TEXT PRIMARY KEY,
    lat REAL,
    lng REAL,
    precision TEXT,
    response TEXT,
    fetched_at TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def upsert_organisation(
    conn: sqlite3.Connection, name: str, kind: str = "agency", tier: int | None = None,
    website: str | None = None,
) -> int:
    row = conn.execute("SELECT id FROM organisations WHERE name = ?", (name,)).fetchone()
    if row:
        if tier is not None:
            conn.execute("UPDATE organisations SET tier = COALESCE(tier, ?) WHERE id = ?", (tier, row["id"]))
        return row["id"]
    cur = conn.execute(
        "INSERT INTO organisations(name, kind, tier, website) VALUES (?, ?, ?, ?)",
        (name, kind, tier, website),
    )
    return int(cur.lastrowid)


def sync_sources(conn: sqlite3.Connection, sources: Iterable[dict[str, Any]]) -> None:
    """Make the `sources` table match config/sources.yaml (config wins)."""
    seen = set()
    for s in sources:
        seen.add(s["id"])
        org_id = None
        if s.get("organisation"):
            org_id = upsert_organisation(
                conn, s["organisation"], s.get("organisation_kind", "agency"),
                s.get("tier"), s.get("website"),
            )
        conn.execute(
            """INSERT INTO sources(id, name, kind, organisation_id, url, interval_minutes, enabled)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET name = excluded.name, kind = excluded.kind,
                 organisation_id = excluded.organisation_id, url = excluded.url,
                 interval_minutes = excluded.interval_minutes, enabled = excluded.enabled""",
            (
                s["id"], s.get("name", s["id"]), s["kind"], org_id,
                s.get("url") or (s.get("index_urls") or [None])[0],
                int(s.get("interval_minutes", 30)), 1 if s.get("enabled", True) else 0,
            ),
        )
    if seen:
        placeholders = ",".join("?" * len(seen))
        conn.execute(f"UPDATE sources SET enabled = 0 WHERE id NOT IN ({placeholders})", tuple(seen))
    conn.commit()
