"""Rotations posts in the database, with this week's real times."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from amir.storage import db as dbmod
from amir.storage.db import Database
from amir.storage.repos import RotationPostRepo, StoredRotationPost

WEEK = "1795996800"
END = datetime(2026, 12, 7, tzinfo=UTC)
SECOND = timedelta(seconds=1)


@pytest.fixture
def repo(db: Database) -> RotationPostRepo:
    return RotationPostRepo(db)


async def test_a_week_is_stored_whole(repo, db):
    await repo.add(week=WEEK, expiry=END, complete=False)

    assert await repo.get(WEEK) == StoredRotationPost(
        week=WEEK, expiry=END, message_id=None, complete=False
    )
    assert await repo.get("1") is None
    assert repo.db is db


async def test_a_week_that_was_complete_from_the_start(repo):
    await repo.add(week=WEEK, expiry=END, complete=True)

    assert (await repo.get(WEEK)).complete is True


async def test_what_is_learned_later(repo):
    await repo.add(week="1792972800", expiry=END - timedelta(days=35), complete=False)
    await repo.add(week=WEEK, expiry=END, complete=False)
    await repo.save_message(WEEK, 42)
    await repo.mark_complete(WEEK)

    assert await repo.get(WEEK) == StoredRotationPost(WEEK, END, 42, True)
    other = await repo.get("1792972800")
    assert other.message_id is None and other.complete is False


async def test_a_week_is_stored_once(repo):
    await repo.add(week=WEEK, expiry=END, complete=False)
    with pytest.raises(sqlite3.IntegrityError):
        await repo.add(week=WEEK, expiry=END, complete=True)


async def test_the_weeks_that_have_not_ended(repo):
    await repo.add(week=WEEK, expiry=END, complete=False)
    await repo.add(week="1795392000", expiry=END - timedelta(days=7), complete=False)

    async def live(now):
        return [post.week for post in await repo.live(now)]

    assert await live(END - timedelta(days=8)) == ["1795392000", WEEK]
    assert await live(END - SECOND) == [WEEK]
    assert await live(END) == []


async def test_the_table_comes_with_the_second_schema(tmp_path, monkeypatch):
    """A database from before 0.2.0, migrated."""
    path = tmp_path / "old.sqlite3"
    with monkeypatch.context() as m:
        m.setattr(dbmod, "MIGRATIONS", dbmod.MIGRATIONS[:1])
        old = await Database.open(path)
        assert await old.migrate() == 1
        await old.close()

    database = await Database.open(path)
    try:
        assert await database.migrate() == 2
        repo = RotationPostRepo(database)
        await repo.add(week=WEEK, expiry=END, complete=False)
        assert (await repo.get(WEEK)).expiry == END
    finally:
        await database.close()
