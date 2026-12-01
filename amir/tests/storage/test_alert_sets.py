"""Alert sets in the database, with today's real set."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from amir.storage import db as dbmod
from amir.storage.db import Database
from amir.storage.repos import AlertSetRepo, StoredAlertSet

KEY = "LotusGift:1794855600:1796065200"
START = datetime(2026, 11, 16, 19, 0, tzinfo=UTC)
END = datetime(2026, 11, 30, 19, 0, tzinfo=UTC)
IDS = ("6ae391d00626089aa60f1071", "6ae3922e1fd7fa768c07b109")
SHOWN = {
    "tag": "LotusGift",
    "gifts": [{"place": "Cinxia (Ceres)", "rewards": ["Exilus Warframe Adapter"]}],
}


@pytest.fixture
def repo(db: Database) -> AlertSetRepo:
    return AlertSetRepo(db)


async def add(repo: AlertSetRepo, **changes) -> None:
    given = {
        "key": KEY,
        "tag": "LotusGift",
        "activation": START,
        "expiry": END,
        "shown": SHOWN,
        "alert_ids": IDS,
        "call_done": False,
    }
    await repo.add(**{**given, **changes})


async def test_a_set_is_stored_whole(repo):
    await add(repo)

    assert await repo.get(KEY) == StoredAlertSet(
        key=KEY,
        tag="LotusGift",
        activation=START,
        expiry=END,
        shown_json=json.dumps(SHOWN),
        alert_ids_json=json.dumps(list(IDS)),
        first_message_id=None,
        call_message_id=None,
        listed=True,
        call_done=False,
        ended_done=False,
        edit_due=False,
        first_over=False,
    )
    stored = await repo.get(KEY)
    assert (stored.shown, stored.alert_ids) == (SHOWN, IDS)
    assert await repo.get("LotusGift:1:2") is None


@pytest.mark.parametrize("column", ["shown_json", "alert_ids"])
async def test_damaged_text_is_found_only_when_it_is_read(repo, db, column):
    """So one damaged row never hides the others."""
    await add(repo)
    async with db.transaction() as conn:
        await conn.execute(f"UPDATE alert_sets SET {column} = '{{'")

    (stored,) = await repo.open()

    assert (stored.key, stored.expiry) == (KEY, END)
    assert (await repo.get(KEY)).key == KEY
    assert [s.key for s in await repo.sharing(START, END)] == [KEY]
    with pytest.raises(ValueError):
        _ = stored.shown if column == "shown_json" else stored.alert_ids


async def test_an_untagged_set_whose_call_is_done(repo):
    """Today's gifts without their tag. No real feed has shown that (injected fault)."""
    await add(repo, key=":1794855600:1796065200", tag=None, call_done=True)

    stored = await repo.get(":1794855600:1796065200")

    assert stored.tag is None and stored.call_done is True


async def test_a_set_is_stored_once(repo):
    await add(repo)
    with pytest.raises(sqlite3.IntegrityError):
        await add(repo)


async def test_flags_and_the_message_id(repo):
    await add(repo)
    await repo.set_listed(KEY, False)
    await repo.mark_call_done(KEY)
    await repo.save_first_message(KEY, 4242)

    stored = await repo.get(KEY)
    assert (stored.listed, stored.call_done, stored.first_message_id) == (False, True, 4242)

    await repo.set_listed(KEY, True)
    assert (await repo.get(KEY)).listed is True
    assert (await repo.get(KEY)).ended_done is False

    await repo.mark_ended(KEY)
    assert (await repo.get(KEY)).ended_done is True


async def test_the_call_and_the_end_of_the_first_post(repo):
    await add(repo)
    await add(repo, key="LotusGift:1:2")

    await repo.save_call_message(KEY, 4343)
    stored = await repo.get(KEY)
    assert (stored.first_message_id, stored.call_message_id) == (None, 4343)
    assert stored.first_over is False

    await repo.mark_first_over(KEY)
    stored = await repo.get(KEY)
    assert (stored.first_over, stored.ended_done) == (True, False)
    other = await repo.get("LotusGift:1:2")
    assert (other.call_message_id, other.first_over) == (None, False)


async def test_a_grown_set_owes_an_edit_until_it_is_made(repo):
    """Today's set with a gift more. No real feed has shown a set growing (injected fault)."""
    await add(repo, alert_ids=IDS[:1])
    await add(repo, key="other")
    before = await repo.get("other")
    await add(repo, key="third")
    await repo.grow("third", shown=SHOWN, alert_ids=IDS)
    grown = {**SHOWN, "gifts": [*SHOWN["gifts"], {"place": "Valefor (Europa)"}]}

    await repo.grow(KEY, shown=grown, alert_ids=IDS)

    stored = await repo.get(KEY)
    assert (stored.shown, stored.alert_ids, stored.edit_due) == (grown, IDS, True)

    await repo.mark_edited(KEY)
    stored = await repo.get(KEY)
    assert (stored.shown, stored.alert_ids, stored.edit_due) == (grown, IDS, False)
    assert await repo.get("other") == before
    assert (await repo.get("third")).edit_due is True


async def test_open_sets_come_oldest_first_until_their_end_is_done(repo):
    """Today's set with other starts, which no real feed has shown (injected fault)."""
    await add(repo, key="b", activation=START + timedelta(days=1))
    await add(repo, key="a")
    await add(repo, key="c", activation=START - timedelta(days=1))
    assert [s.key for s in await repo.open()] == ["c", "a", "b"]

    await repo.mark_ended("a")
    assert [s.key for s in await repo.open()] == ["c", "b"]


async def test_sets_that_share_a_start_or_an_end(repo):
    """Today's set with other times. No real feed has shown two sets sharing a start or an end
    (injected fault)."""
    day = timedelta(days=1)
    await add(repo, key="same start", expiry=END + day)
    await add(repo, key="same end", activation=START + day)
    await add(repo, key="neither", activation=START + day, expiry=END + day)

    assert [s.key for s in await repo.sharing(START, END)] == ["same start", "same end"]


async def test_a_database_of_the_last_release_gains_the_table_and_keeps_its_rows(tmp_path):
    path = tmp_path / "amir.sqlite3"
    old = await Database.open(path)
    await old.conn.executescript(dbmod.MIGRATIONS[0] + "PRAGMA user_version = 1;")
    await old.conn.execute("INSERT INTO kv (key, value) VALUES ('k', 'v')")
    await old.close()

    database = await Database.open(path)
    try:
        assert await database.migrate() == 2
        await add(AlertSetRepo(database))
        assert await AlertSetRepo(database).get(KEY) is not None
        async with database.conn.execute("SELECT value FROM kv") as cur:
            assert [row[0] for row in await cur.fetchall()] == ["v"]
    finally:
        await database.close()


# --- Held sets: more of an unknown tag than may be posted in a week ----------------------------


async def test_a_held_set_is_stored_closed(repo):
    """Today's set as one that is held (injected): nothing is left to do about it."""
    await add(repo, held=True, seen_at=START)

    stored = await repo.get(KEY)

    assert (stored.held, stored.ended_done) == (True, True)
    assert await repo.open() == []
    assert [s.key for s in await repo.sharing(START, END)] == [KEY]


async def test_a_posted_set_is_not_held(repo):
    await add(repo, seen_at=START)

    stored = await repo.get(KEY)

    assert (stored.held, stored.ended_done) == (False, False)
    assert await repo.held_since(START) == 0


async def test_posted_sets_are_found_by_tag_and_by_when_they_were_seen(repo):
    """Today's set under other keys and tags (injected)."""
    second = timedelta(seconds=1)
    for n, (tag, seen, held) in enumerate(
        [
            ("tau", START, False),
            ("tau", START + second, False),
            ("tau", START + 2 * second, True),
            ("other", START + second, False),
            (None, START + second, False),
        ]
    ):
        await add(repo, key=str(n), tag=tag, seen_at=seen, held=held)
    await add(repo, key="unseen", tag="tau")  # no time: it counts for nothing

    async def posted(tag, when):
        return [s.key for s in await repo.posted_after(tag, when)]

    assert await posted("tau", START - second) == ["0", "1"]
    assert await posted("tau", START) == ["1"]  # strictly after
    assert await posted("tau", START + second) == []
    assert await posted("other", START) == ["3"]
    assert await posted(None, START) == ["4"]  # the untagged ones
    assert await repo.held_since(START + 2 * second) == 1
    assert await repo.held_since(START + 3 * second) == 0
