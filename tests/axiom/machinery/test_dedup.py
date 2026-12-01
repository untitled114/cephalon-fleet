"""Each Discord message is claimed once, across processes; a broken database drops the message."""

import sqlite3

import pytest

from axiom_core import dedup

MESSAGE_ID = 175928847299117063  # the example snowflake in Discord's documentation


@pytest.fixture
def db_file(tmp_path, monkeypatch):
    path = tmp_path / "axiom.db"
    monkeypatch.setattr(dedup, "_dedup_db_path", str(path))
    return path


def test_a_message_is_claimed_once(db_file):
    dedup.init_dedup_table()
    assert dedup.claim_message(MESSAGE_ID) is True
    assert dedup.claim_message(MESSAGE_ID) is False


def test_every_connection_is_closed(db_file, monkeypatch):
    opened, connect = [], sqlite3.connect

    def recorded(*args, **kwargs):
        opened.append(connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(dedup.sqlite3, "connect", recorded)
    dedup.init_dedup_table()
    dedup.claim_message(MESSAGE_ID)

    assert len(opened) == 2
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_claims_older_than_a_day_are_dropped_at_startup(db_file):
    dedup.init_dedup_table()
    dedup.claim_message(MESSAGE_ID)
    with sqlite3.connect(db_file) as conn:  # the claim's age is injected
        conn.execute(
            "UPDATE processed_messages SET processed_at = datetime('now', '-1 day', '-1 second')"
        )
    conn.close()

    dedup.init_dedup_table()

    assert dedup.claim_message(MESSAGE_ID) is True


def test_claim_fails_closed_when_the_database_errors(tmp_path, monkeypatch, caplog):
    # A directory where the database file should be: sqlite cannot open it.
    monkeypatch.setattr(dedup, "_dedup_db_path", str(tmp_path))
    assert dedup.claim_message(MESSAGE_ID) is False
    assert "claim_message failed (fail-closed)" in caplog.text
