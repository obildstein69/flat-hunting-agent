"""Learning from your feedback ("Enquire" = interested, "Not for us").

After every 5 new feedback items the seven criterion weights are nudged
towards the criteria that separate flats you liked from flats you rejected.
Changes are small (at most 3 points of weight per step), bounded, and every
version is kept in `meta` so it can be inspected or reset with
`flathunt weights --reset`.
"""

from __future__ import annotations

import json
import sqlite3

from .db import dumps, utcnow
from .scoring import DEFAULT_WEIGHTS, latest_score, load_weights

MIN_W, MAX_W, STEP = 0.03, 0.40, 0.03


def record_feedback(conn: sqlite3.Connection, pid: int, label: str, reason: str | None = None) -> None:
    s = latest_score(conn, pid)
    conn.execute(
        "INSERT INTO feedback(property_id, label, reason, score_at_time, sub_scores, created_at) VALUES (?,?,?,?,?,?)",
        (pid, label, reason, s["total"] if s else None, s["sub_scores"] if s else None, utcnow()),
    )
    conn.commit()


def retrain(conn: sqlite3.Connection, min_new: int = 5) -> dict[str, float] | None:
    last = conn.execute("SELECT value FROM meta WHERE key = 'weights_feedback_count'").fetchone()
    rows = conn.execute("SELECT label, sub_scores FROM feedback WHERE sub_scores IS NOT NULL").fetchall()
    if len(rows) - int(last["value"] if last else 0) < min_new:
        return None
    liked = [json.loads(r["sub_scores"]) for r in rows if r["label"] == "interested"]
    disliked = [json.loads(r["sub_scores"]) for r in rows if r["label"] == "not_for_us"]
    if not liked or not disliked:
        return None
    w = load_weights(conn)
    for k in DEFAULT_WEIGHTS:
        diff = sum(s.get(k, 5) for s in liked) / len(liked) - sum(s.get(k, 5) for s in disliked) / len(disliked)
        # diff is in score points (-10..10); a 3-point gap moves the weight by one step
        w[k] = min(MAX_W, max(MIN_W, w[k] + STEP * max(-1.0, min(1.0, diff / 3))))
    total = sum(w.values())
    w = {k: round(v / total, 4) for k, v in w.items()}
    history = conn.execute("SELECT value FROM meta WHERE key = 'weights_history'").fetchone()
    hist = json.loads(history["value"]) if history else []
    hist.append({"at": utcnow(), "weights": w, "feedback": len(rows)})
    for key, value in (("weights", dumps(w)), ("weights_feedback_count", str(len(rows))), ("weights_history", dumps(hist[-50:]))):
        conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()
    return w


def reset(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM meta WHERE key IN ('weights', 'weights_feedback_count')")
    conn.commit()
