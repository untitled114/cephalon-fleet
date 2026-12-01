"""What Axiom has posted (axiom_posts) and what each operator wants posted (axiom_memory). Real
reads, and a write as he would send it (cut copies, provenance in each): a post already sent, one
not on record and the record Axiom writes once it goes out, and an operator's settings. A database
that can't be read is injected into them.
"""

import json
import logging

import psycopg2
import time_machine

from axiom_core import db, posts
from tests.axiom.machinery.conftest import FIXTURE, capture, moment
from tests.axiom.replay import decode, recorded_writes


def _read(recorded: dict, table: str) -> tuple[tuple, list]:
    """The capture's read of an axiom table: its parameters and rows."""
    read = next(q for q in recorded["queries"] if f"FROM {table}" in q["query"])
    return decode(read["params"]), decode(read["rows"])


def _replayed(replay_of, name: str):
    recorded = capture(name)
    return (
        recorded,
        replay_of(FIXTURE / f"{name}.json"),
        time_machine.travel(moment(recorded), tick=False),
    )


def _unreadable(monkeypatch):
    def down(db_name, query, params=None):  # failure injection: the database went away
        error = psycopg2.OperationalError("server closed the connection unexpectedly")
        raise db.QueryError(db_name, error)

    monkeypatch.setattr(db, "execute_query", down)


def test_a_post_on_record_was_sent(replay_of):
    recorded, _, frozen = _replayed(replay_of, "brief_post_already_sent")
    (run_date, post_type), rows = _read(recorded, "axiom_posts")
    assert rows  # the capture's database held the post

    with frozen:
        assert posts.already_posted(run_date, post_type) is True


def test_a_post_not_on_record_was_not_sent(replay_of):
    recorded, _, frozen = _replayed(replay_of, "brief_post_not_on_record")
    (run_date, post_type), rows = _read(recorded, "axiom_posts")
    assert rows == []

    with frozen:
        assert posts.already_posted(run_date, post_type) is False


def test_an_unreadable_post_log_reads_as_unsent(monkeypatch, caplog):
    (run_date, post_type), _ = _read(capture("brief_post_already_sent"), "axiom_posts")
    _unreadable(monkeypatch)

    assert posts.already_posted(run_date, post_type) is False
    assert f"treating {post_type} for {run_date} as unsent" in caplog.text


def test_a_sent_post_is_recorded_with_the_moment_it_went_out(replay_of):
    recorded, replay, frozen = _replayed(replay_of, "brief_post_not_on_record")
    (run_date, post_type), _ = _read(recorded, "axiom_posts")

    with frozen:
        posts.record_post(run_date, post_type)

    ((db_name, query, params),) = replay.writes
    assert (db_name, params) == ("axiom", (run_date, post_type, None, moment(recorded)))
    assert " ".join(query.split()).startswith("INSERT INTO axiom.axiom_posts")


def test_an_operator_with_no_settings_wants_every_post(replay_of):
    recorded, _, frozen = _replayed(replay_of, "slash_settings_alerts_off")
    (key,), rows = _read(recorded, "axiom_memory")
    user_id = int(key.removeprefix("settings:"))
    assert rows == []

    with frozen:
        assert posts.load_settings(user_id) == {}
        assert all(posts.wants(user_id, feature) for feature in posts.FEATURES)


def test_settings_are_saved_by_the_recorded_statement(replay_of):
    recorded, replay, frozen = _replayed(replay_of, "slash_settings_alerts_off")
    (wrote,) = recorded_writes(recorded)
    key, value, updated_at = decode(wrote["params"])

    with frozen:
        assert posts.save_settings(int(key.removeprefix("settings:")), json.loads(value)) is True

    ((db_name, query, params),) = replay.writes
    assert (db_name, " ".join(query.split()), params) == (
        wrote["db"],
        " ".join(wrote["query"].split()),
        (key, value, updated_at),
    )


def test_settings_that_did_not_land_say_so(replay_of, monkeypatch):
    recorded, _, frozen = _replayed(replay_of, "slash_settings_alerts_off")
    key, value, _ = decode(recorded["writes"][0]["params"])
    monkeypatch.setattr(db, "execute_write", lambda *args: 0)  # failure injection: as on an error

    with frozen:
        assert posts.save_settings(int(key.removeprefix("settings:")), json.loads(value)) is False


def test_unreadable_settings_read_as_the_default(monkeypatch, caplog):
    (key,), _ = _read(capture("slash_settings_alerts_off"), "axiom_memory")
    _unreadable(monkeypatch)

    with caplog.at_level(logging.ERROR):
        assert posts.wants(int(key.removeprefix("settings:")), "alerts") is True
    assert "unreadable, sending alerts" in caplog.text
