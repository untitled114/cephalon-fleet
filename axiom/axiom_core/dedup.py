"""Message deduplication: each Discord message is claimed by its id before it is handled, in the
state file, and dropped when the claim can't be checked. Processes with one state file share it."""

import contextlib
import logging
import os
import sqlite3

from .state import db_path

log = logging.getLogger("axiom.dedup")

# ── Cross-process message deduplication ───────────────────────────────────────

_dedup_db_path: str | None = None


def _get_dedup_db() -> str:
    global _dedup_db_path
    if _dedup_db_path is None:
        _dedup_db_path = db_path()
    return _dedup_db_path


def _create_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_messages (
            message_id INTEGER PRIMARY KEY,
            processed_at TEXT DEFAULT (datetime('now'))
        )
        """
    )


def init_dedup_table() -> None:
    """Create the processed_messages table if it doesn't exist."""
    db = _get_dedup_db()
    os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
    with contextlib.closing(sqlite3.connect(db, timeout=5)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        _create_table(conn)
        # Prune entries older than 24 hours
        conn.execute(
            "DELETE FROM processed_messages WHERE processed_at < datetime('now', '-1 day')"
        )


def claim_message(message_id: int) -> bool:
    """Atomically claim a Discord message ID.

    Returns True if this process is first to claim it (should handle it).
    Returns False if another process already claimed it (skip it).
    Fails closed: on any error it returns False, so a message is dropped, never answered twice.
    """
    try:
        with contextlib.closing(sqlite3.connect(_get_dedup_db(), timeout=2)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            _create_table(conn)  # the first claim may come before startup has made it
            cur = conn.execute(
                "INSERT OR IGNORE INTO processed_messages (message_id) VALUES (?)",
                (message_id,),
            )
            return cur.rowcount > 0
    except Exception as e:
        log.warning(f"claim_message failed (fail-closed): {e}")
        return False  # Fail closed: drop the message rather than risk double output
