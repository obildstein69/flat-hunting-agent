"""Optional Claude calls, behind a hard monthly spend cap.

Off by default (AI_ENABLED=false), so the agent runs at $0. When enabled:
  - Claude Haiku 5.5 fills facts the rule-based parser missed (rent, size, floor)
    and reads viewing times out of agent replies
  - Claude Sonnet 5.5 looks at photos and the floor plan of shortlisted flats only

Every call is logged in `ai_usage` with its cost; a call that could take the
month over AI_MONTHLY_CAP_USD is refused before it is sent. Set the same cap as
a spend limit in the Anthropic Console as a second safety net.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .db import utcnow

log = logging.getLogger(__name__)

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"
# USD per million tokens (input, output), Anthropic API list prices
PRICES = {HAIKU: (0.10, 0.50), SONNET: (2.00, 10.00)}

AI_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL NOT NULL
);
"""


class SpendCapReached(Exception):
    pass


def enabled() -> bool:
    return os.environ.get("AI_ENABLED", "false").lower() in ("1", "true", "yes") and bool(os.environ.get("ANTHROPIC_API_KEY"))


def monthly_cap() -> float:
    return float(os.environ.get("AI_MONTHLY_CAP_USD", "10"))


def month_spend(conn: sqlite3.Connection) -> float:
    conn.executescript(AI_SCHEMA)
    start = datetime.now(timezone.utc).strftime("%Y-%m-01")
    row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM ai_usage WHERE created_at >= ?", (start,)).fetchone()
    return float(row[0])


def _get(conn: sqlite3.Connection, key: str) -> str | None:
    r = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r[0] if r else None


def _set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()


def spend_notice(conn: sqlite3.Connection) -> str | None:
    """A Telegram message the first time each month spend passes 80%, and when the cap stops Claude."""
    if not enabled():
        return None
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    spent, cap = month_spend(conn), monthly_cap()
    if _get(conn, "ai_cap_hit") == month and _get(conn, "ai_cap_told") != month:
        _set(conn, "ai_cap_told", month)
        return (f"Claude has reached this month's ${cap:.0f} limit (${spent:.2f} spent), so I've stopped using it until the "
                "1st. Flats are still found, rated and sent; sizes and condition are judged from the listing text only.")
    if spent >= 0.8 * cap and _get(conn, "ai_warn_told") != month:
        _set(conn, "ai_warn_told", month)
        return f"Heads-up: Claude has used ${spent:.2f} of this month's ${cap:.0f} limit. It stops by itself at ${cap:.0f}."
    return None


def _cost(model: str, inp: int, out: int) -> float:
    pi, po = PRICES[model]
    return inp / 1e6 * pi + out / 1e6 * po


def _call(conn: sqlite3.Connection, model: str, purpose: str, content: list[dict], schema: dict, max_tokens: int,
          est_input_tokens: int) -> dict[str, Any]:
    if not enabled():
        raise SpendCapReached("AI disabled")
    worst_case = _cost(model, est_input_tokens, max_tokens)
    if month_spend(conn) + worst_case > monthly_cap():
        _set(conn, "ai_cap_hit", datetime.now(timezone.utc).strftime("%Y-%m"))
        raise SpendCapReached(f"monthly cap ${monthly_cap():.2f} would be exceeded")
    import anthropic  # optional dependency

    client = anthropic.Anthropic(max_retries=2, timeout=120)
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": content}],
    )
    cost = _cost(model, resp.usage.input_tokens, resp.usage.output_tokens)
    conn.execute(
        "INSERT INTO ai_usage(created_at, model, purpose, input_tokens, output_tokens, cost_usd) VALUES (?,?,?,?,?,?)",
        (utcnow(), model, purpose, resp.usage.input_tokens, resp.usage.output_tokens, cost),
    )
    conn.commit()
    if resp.stop_reason == "refusal":
        raise RuntimeError("model declined the request")
    text = next((b.text for b in resp.content if b.type == "text"), "{}")
    return json.loads(text)


EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "rent_pcm": {"type": ["number", "null"]},
        "bedrooms": {"type": ["integer", "null"]},
        "size_sqm": {"type": ["number", "null"]},
        "floor": {"type": ["string", "null"], "description": "basement, lower_ground, ground, raised_ground, top, or a number"},
        "furnishing": {"anyOf": [{"type": "string", "enum": ["furnished", "unfurnished", "part_furnished", "flexible"]},
                                  {"type": "null"}]},
        "available_from": {"type": ["string", "null"], "description": "ISO date or 'now'"},
        "landlord": {"type": ["string", "null"]},
        "porter": {"type": "boolean"},
        "lift": {"type": "boolean"},
        "south_facing": {"type": "boolean"},
        "short_let": {"type": "boolean"},
    },
    "required": ["rent_pcm", "bedrooms", "size_sqm", "floor", "furnishing", "available_from", "landlord",
                 "porter", "lift", "south_facing", "short_let"],
    "additionalProperties": False,
}


def extract_listing(conn: sqlite3.Connection, text: str) -> dict[str, Any]:
    """Haiku: structured facts from listing text. Only facts stated in the text; null otherwise."""
    prompt = (
        "Extract facts about this London rental flat from the listing text. Use null when the text does not state "
        "a fact; do not guess. Convert weekly rent to monthly as pw x 52 / 12. Size in square metres "
        "(sq ft / 10.764). 'landlord' only if the text names the owner or estate.\n\n" + text[:12000]
    )
    return _call(conn, HAIKU, "extract", [{"type": "text", "text": prompt}], EXTRACT_SCHEMA, 600, 4000)


ASSESS_SCHEMA = {
    "type": "object",
    "properties": {
        "quality": {"type": "number", "description": "0-10 overall finish and condition"},
        "light": {"type": "number"},
        "kitchen": {"type": "number"},
        "bathroom": {"type": "number"},
        "size_sqm_from_floorplan": {"type": ["number", "null"]},
        "floor_from_floorplan": {"type": ["string", "null"]},
        "size_sqm_estimate": {"type": ["number", "null"],
                              "description": "if no floor plan figure: your estimate of total internal area from the photos and rooms"},
        "aspect": {"type": ["string", "null"], "description": "e.g. 'rear facing', 'street facing', 'dual aspect'"},
        "notes": {"type": "string", "description": "two short sentences a tenant would care about"},
    },
    "required": ["quality", "light", "kitchen", "bathroom", "size_sqm_from_floorplan", "floor_from_floorplan", "size_sqm_estimate", "aspect", "notes"],
    "additionalProperties": False,
}


def _https(url: str) -> str | None:
    if url.startswith("https://"):
        return url
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    if url.startswith("//"):
        return "https:" + url
    return None


def assess_media(conn: sqlite3.Connection, photo_urls: list[str], floorplan_urls: list[str]) -> dict[str, Any]:
    """Sonnet: judge finish quality and read the floor plan (shortlisted flats only)."""
    content: list[dict] = []
    # The API only fetches https images; most agency image hosts serve both
    photo_urls = [_https(u) for u in photo_urls if _https(u)]
    floorplan_urls = [_https(u) for u in floorplan_urls if _https(u)]
    for url in photo_urls[:6]:
        content.append({"type": "image", "source": {"type": "url", "url": url}})
    for url in floorplan_urls[:1]:
        if not url.lower().endswith(".pdf"):
            content.append({"type": "image", "source": {"type": "url", "url": url}})
    content.append({"type": "text", "text": (
        "These are marketing photos (and possibly a floor plan) of a London rental flat. Score finish quality, light, "
        "kitchen and bathroom from 0 to 10, where 5 is an average well-kept central London rental and 9 is a fresh "
        "high-specification refurbishment. Marketing photos flatter, so be conservative. If a floor plan is shown, "
        "give the total internal area it states in square metres (null if not stated) and the floor it is on. "
        "If there is no stated area, estimate the total internal area in square metres from the photos and the "
        "number and size of rooms; be conservative."
    )})
    return _call(conn, SONNET, "assess_media", content, ASSESS_SCHEMA, 800, 9000)


SLOTS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "slots": {"type": "array", "items": {"type": "string", "description": "ISO 8601 local London datetime"}},
        "still_available": {"type": ["boolean", "null"]},
        "asks_for": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "slots", "still_available", "asks_for"],
    "additionalProperties": False,
}


def read_agent_reply(conn: sqlite3.Connection, reply_text: str, today_iso: str) -> dict[str, Any]:
    """Haiku: summary of an agent's reply and any viewing times it proposes."""
    prompt = (
        f"Today is {today_iso} (London). Summarise this letting agent's email in one sentence, list every viewing "
        "time it proposes as ISO 8601 London local datetimes, say whether the flat is still available (null if "
        "unclear), and list anything the agent asks the tenant for.\n\n" + reply_text[:8000]
    )
    return _call(conn, HAIKU, "agent_reply", [{"type": "text", "text": prompt}], SLOTS_SCHEMA, 500, 3000)
