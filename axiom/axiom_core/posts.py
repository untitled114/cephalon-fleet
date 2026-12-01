"""What Axiom has posted (axiom_posts) and what each operator wants posted (axiom_memory)."""

import json
import logging

from . import db
from .clock import eastern_now

log = logging.getLogger("axiom.posts")

# The proactive posts an operator can switch off; all are on by default.
FEATURES = ("morning_brief", "alerts", "pregame")


def already_posted(run_date: str, post_type: str) -> bool:
    """True if axiom_posts records this post for run_date. An unreadable log reads as unsent."""
    try:
        rows = db.execute_query(
            "axiom",
            "SELECT id FROM axiom.axiom_posts WHERE run_date = %s AND post_type = %s LIMIT 1",
            (run_date, post_type),
        )
    except db.QueryError as error:
        log.error(f"Post log unreadable, treating {post_type} for {run_date} as unsent: {error}")
        return False
    return bool(rows)


def record_post(run_date: str, post_type: str, data: dict | None = None) -> None:
    """Record a sent post in axiom_posts, where already_posted finds it after a restart. A write
    that fails only warns, and the post then reads as unsent."""
    db.execute_write(
        "axiom",
        """
        INSERT INTO axiom.axiom_posts (run_date, post_type, trigger, picks_sent, sent_at)
        VALUES (%s, %s, 'bot', %s, %s)
        """,
        (run_date, post_type, json.dumps(data) if data else None, eastern_now()),
    )


def load_settings(user_id: int) -> dict:
    """An operator's settings, as stored in axiom_memory (jsonb)."""
    rows = db.execute_query(
        "axiom", "SELECT value FROM axiom.axiom_memory WHERE key = %s", (f"settings:{user_id}",)
    )
    return rows[0]["value"] if rows else {}


def save_settings(user_id: int, settings: dict) -> bool:
    """Store an operator's settings; False if the write didn't land."""
    now = eastern_now()
    written = db.execute_write(
        "axiom",
        """
        INSERT INTO axiom.axiom_memory (key, value, updated_at)
        VALUES (%s, %s, %s)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
        """,
        (f"settings:{user_id}", json.dumps(settings), now),
    )
    return written > 0


def wants(user_id: int, feature: str) -> bool:
    """Whether an operator wants a proactive post. Unreadable settings read as the default: on."""
    try:
        return bool(load_settings(user_id).get(feature, True))
    except db.QueryError as error:
        log.error(f"Settings for {user_id} unreadable, sending {feature}: {error}")
        return True
