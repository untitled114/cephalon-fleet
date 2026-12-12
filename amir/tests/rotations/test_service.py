"""The weekly rotations post on real weeks of both feeds, with the real outbox worker. Nothing is
invented but failures, and real times moved where a test says no real feed showed that."""

import asyncio
import contextlib
import logging
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest

from amir.config.settings import RotationsSettings
from amir.publishing import followup
from amir.publishing.cards import Card
from amir.publishing.gate import (
    ChannelKey,
    ChannelUnavailable,
    PermissionDenied,
    PublishError,
    TransientPublishError,
)
from amir.rotations.cards import rotation_card
from amir.rotations.service import post_of

from .conftest import (
    BEFORE_CIRCUIT,
    BEFORE_KEY,
    BEFORE_START,
    BEFORE_STEEL,
    CIRCUIT,
    DAY,
    DOWN,
    END,
    HOUR,
    KEY,
    MINUTE,
    OCT_CIRCUIT,
    OCT_KEY,
    OCT_START,
    OCT_STEEL,
    OFF,
    RETRY,
    SECOND,
    START,
    STEEL,
    TITLE,
    TOO_LATE,
    WEEK,
    has_teshin,
)

SERVICE = "amir.rotations.service"
NOON = START + 2 * DAY + 12 * HOUR  # in the middle of the week
LATE = timedelta(hours=1)  # late_min_hours


def messages(caplog, level):
    """What the service logged at `level`."""
    return [
        rec.getMessage() for rec in caplog.records if rec.name == SERVICE and rec.levelno == level
    ]


async def rows_in(r, table):
    async with r.db.conn.execute(f"SELECT COUNT(*) FROM {table}") as cur:
        return (await cur.fetchone())[0]


async def nothing_written(r):
    return [await rows_in(r, t) for t in ("rotation_posts", "outbox", "previews")] == [0, 0, 0]


async def hangs(*args, **kwargs):
    """Discord never answers."""
    await asyncio.Event().wait()


# --- One post a week ---------------------------------------------------------------------------


async def test_one_post_per_week(rig):
    r = rig(START + 5 * MINUTE)
    while r.clock.now() < END + DAY:
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(3600)

    ((message_id, (card,)),) = r.channel.messages
    assert await r.keys() == [KEY]
    assert (card.title, card.timestamp) == (TITLE, START)
    assert card.description == (
        "The week's offerings, for your consideration."
        " They stand until <t:1796601600:F> (<t:1796601600:R>)."
    )
    assert [f.value for f in card.fields] == [
        "Excalibur, Trinity, Ember",
        "Torid, Dual Toxocyst, Dual Ichor, Miter, Atomos",
        "3x Forma for 75 Steel Essence\nNext week: Zaw Riven Mod",
    ]
    row = await r.row(KEY)
    assert (row.kind, row.channel, row.status) == ("rotations", ChannelKey.ROTATIONS, "sent")
    assert (await r.stored()).message_id == message_id == 1000
    assert r.channel.edit_attempts == r.channel.lookups == 0


async def test_each_real_week_gets_its_own_post(rig):
    """Two weeks in a row, as the feeds had them."""
    r = rig(BEFORE_START + MINUTE)
    for _ in range(3):
        await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
        r.clock.advance(300)
    r.at(OCT_START + MINUTE)
    for _ in range(3):
        await r.poll(OCT_CIRCUIT, OCT_STEEL)
        r.clock.advance(300)

    assert await r.keys() == [BEFORE_KEY, OCT_KEY]
    assert r.posts_out() == [(TITLE, BEFORE_START), (TITLE, OCT_START)]


async def test_a_feed_still_on_last_week_posts_nothing(rig):
    r = rig(OCT_START)
    for _ in range(4):
        await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
        r.clock.advance(300)
    assert await nothing_written(r)

    await r.poll(OCT_CIRCUIT, OCT_STEEL)
    assert r.posts_out() == [(TITLE, OCT_START)]


@pytest.mark.parametrize("early,posts", [(SECOND, 0), (timedelta(0), 1)])
async def test_a_week_that_has_not_begun_is_not_posted(rig, early, posts):
    r = rig(START - early)

    await r.poll(CIRCUIT, STEEL)

    assert len(r.channel.messages) == posts
    assert await nothing_written(r) is (posts == 0)


async def test_nothing_to_go_on_posts_nothing(rig):
    r = rig(NOON)
    for steel in (None, STEEL):
        await r.poll(None, steel)

    assert await nothing_written(r)


@pytest.mark.parametrize("names", [(), ("", " ")])
async def test_a_week_that_lists_nothing_is_not_posted(rig, names):
    """No real feed has shown one (injected fault); see test_unfamiliar for Teshin alone."""
    r = rig(NOON)
    with pytest.raises(Exception, match="lists nothing"):
        await r.poll(replace(CIRCUIT, normal=names, hard=names), None)
    assert await nothing_written(r)

    await r.poll(CIRCUIT, STEEL)
    assert len(r.channel.messages) == 1


async def test_no_ping_and_no_text(rig):
    r = rig(NOON)
    await r.tick(CIRCUIT, STEEL)

    payload = (await r.row(KEY)).payload
    assert payload["role_ping_id"] is None and payload["text"] is None
    assert payload["cards"] == [rotation_card(CIRCUIT, STEEL, r.index).to_dict()]


# --- Switched off ------------------------------------------------------------------------------


async def test_no_channel_queues_nothing_and_burns_no_week(rig):
    r = rig(START + MINUTE, has_channel=False)
    while r.clock.now() < NOON:
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(3600)
    assert await nothing_written(r)

    on = await r.restart(has_channel=True)
    await on.poll(CIRCUIT, STEEL)
    assert on.posts_out() == [(TITLE, START)]


async def test_switched_off_queues_nothing_and_burns_no_week(rig):
    r = rig(START + MINUTE, settings=RotationsSettings(descendia=[]))
    await r.poll(CIRCUIT, STEEL)
    assert await nothing_written(r)

    on = await r.restart(settings=RotationsSettings(descendia=[], enabled=True))
    await on.poll(CIRCUIT, STEEL)
    assert on.posts_out() == [(TITLE, START)]


@pytest.mark.parametrize(
    "changes", [{"has_channel": False}, {"settings": RotationsSettings(descendia=[])}]
)
async def test_a_post_made_before_is_left_alone_while_switched_off(rig, changes):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    off = await r.restart(**changes)
    for _ in range(3):
        await off.poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 0

    on = await off.restart(has_channel=True, settings=r.settings)
    await on.poll(CIRCUIT, STEEL)
    assert len(r.channel.edits) == 1 == len(r.channel.messages)


# --- First starts and restarts -----------------------------------------------------------------


async def test_a_first_start_in_the_middle_of_the_week_posts_once(rig):
    r = rig(NOON)
    await r.poll(CIRCUIT, STEEL)
    await r.poll(CIRCUIT, STEEL)

    assert r.posts_out() == [(TITLE, START)]


async def test_a_first_start_without_teshin_does_not_wait_past_the_hour(rig):
    r = rig(NOON)
    await r.poll(CIRCUIT, None)

    ((_, (card,)),) = r.channel.messages
    assert not has_teshin(card)


@pytest.mark.parametrize("left,posts", [(LATE + SECOND, 1), (LATE, 0), (SECOND, 0)])
async def test_a_first_start_in_the_last_hour_posts_nothing(rig, left, posts):
    r = rig(END - left)
    while r.clock.now() < END:
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(300)

    assert len(r.channel.messages) == posts
    assert await nothing_written(r) is (posts == 0)


async def test_the_last_hour_is_a_setting(rig):
    r = rig(
        END - 5 * HOUR, settings=RotationsSettings(descendia=[], enabled=True, late_min_hours=5)
    )
    await r.poll(CIRCUIT, STEEL)

    assert await nothing_written(r)


async def test_a_restart_never_repeats_the_week(rig):
    r = rig(START + 5 * MINUTE)
    while r.clock.now() < END:
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(7200)
        r = await r.restart()

    assert await r.keys() == [KEY]
    assert r.posts_out() == [(TITLE, START)]


async def test_a_restart_before_the_post_went_out_sends_it_once(rig):
    r = rig(START + MINUTE)
    await r.tick(CIRCUIT, STEEL)  # and the process stops before the outbox drains
    assert r.channel.messages == []

    r = await r.restart()
    await r.poll(CIRCUIT, STEEL)

    assert r.posts_out() == [(TITLE, START)]


async def test_a_post_that_landed_as_he_died_is_found_again(rig):
    r = rig(START + MINUTE)
    await r.tick(CIRCUIT, STEEL)
    row = await r.row(KEY)
    await r.outbox.mark_sending(row.id)
    await r.channel.send(ChannelKey.ROTATIONS, cards=[await r.card(KEY)])

    r = await r.restart()
    await r.poll(CIRCUIT, STEEL)

    assert r.posts_out() == [(TITLE, START)]
    assert (await r.stored()).message_id == 1000


async def test_last_weeks_post_is_never_taken_for_this_weeks(rig):
    """It is in the channel, and the same send was interrupted this week."""
    r = rig(BEFORE_START + MINUTE)
    await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    r.at(OCT_START + MINUTE)
    await r.tick(OCT_CIRCUIT, OCT_STEEL)
    await r.outbox.mark_sending((await r.row(OCT_KEY)).id)

    r = await r.restart()
    await r.poll(OCT_CIRCUIT, OCT_STEEL)

    assert r.posts_out() == [(TITLE, BEFORE_START), (TITLE, OCT_START)]
    assert (await r.stored("1792972800")).message_id == 1001


async def test_a_week_is_stored_with_its_post_or_not_at_all(rig, monkeypatch):
    r = rig(NOON)

    async def enqueue(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.outbox, "enqueue", enqueue)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(CIRCUIT, STEEL)
    monkeypatch.undo()
    assert await nothing_written(r)

    await r.poll(CIRCUIT, STEEL)
    assert len(r.channel.messages) == 1


# --- Waiting for Teshin ------------------------------------------------------------------------


async def test_waits_for_teshin_then_posts_without(rig):
    r = rig(START + SECOND)
    while r.clock.now() < START + HOUR:
        await r.poll(CIRCUIT, None)
        assert await nothing_written(r)
        r.clock.advance(300 if r.clock.now() < START + 55 * MINUTE else 299)
    assert r.clock.now() == START + HOUR

    await r.poll(CIRCUIT, None)

    ((_, (card,)),) = r.channel.messages
    assert card == rotation_card(CIRCUIT, None, r.index)
    assert (await r.stored()).complete is False


async def test_a_restart_while_waiting_waits_on(rig):
    r = rig(START + 30 * MINUTE)
    await r.poll(CIRCUIT, None)
    r.at(START + HOUR - SECOND)
    r = await r.restart()
    await r.poll(CIRCUIT, None)
    assert await nothing_written(r)

    r.at(START + HOUR)
    await r.poll(CIRCUIT, None)
    assert len(r.channel.messages) == 1


async def test_posts_as_soon_as_teshin_is_there(rig):
    r = rig(START + SECOND)
    await r.poll(CIRCUIT, None)
    r.clock.advance(300)

    await r.poll(CIRCUIT, STEEL)

    ((_, (card,)),) = r.channel.messages
    assert has_teshin(card)
    assert (await r.stored()).complete is True


@pytest.mark.parametrize("minutes", [0, 1, 10079])
async def test_the_wait_is_a_setting(rig, minutes):
    settings = RotationsSettings(descendia=[], enabled=True, wait_minutes=minutes, late_min_hours=0)
    r = rig(START, settings=settings)
    if minutes:
        r.at(START + minutes * MINUTE - SECOND)
        await r.poll(CIRCUIT, None)
        assert await nothing_written(r)
        r.at(START + minutes * MINUTE)

    await r.poll(CIRCUIT, None)

    assert len(r.channel.messages) == 1


async def test_teshin_of_another_week_is_not_here_yet(rig):
    """The community feed can lag: for a while it still has last week's Teshin."""
    r = rig(OCT_START + 5 * MINUTE)
    await r.poll(OCT_CIRCUIT, BEFORE_STEEL)
    assert await nothing_written(r)

    r.at(OCT_START + HOUR)
    await r.poll(OCT_CIRCUIT, BEFORE_STEEL)
    ((_, (card,)),) = r.channel.messages
    assert not has_teshin(card)
    for _ in range(3):
        r.clock.advance(300)
        await r.poll(OCT_CIRCUIT, BEFORE_STEEL)
    assert r.channel.edit_attempts == 0

    await r.poll(OCT_CIRCUIT, OCT_STEEL)
    ((_, card),) = r.channel.edits
    assert [f.value for f in card.fields][-1].startswith("Rifle Riven Mod for 75 Steel Essence")


@pytest.mark.parametrize("off", [-7 * DAY, -SECOND, SECOND, 7 * DAY])
async def test_only_teshins_own_week_counts(rig, off):
    """Today's Teshin with other times: no real feed showed these (injected fault)."""
    r = rig(START + 5 * MINUTE)
    await r.poll(CIRCUIT, replace(STEEL, activation=START + off))
    assert await nothing_written(r)

    r.at(START + HOUR)
    await r.poll(CIRCUIT, replace(STEEL, activation=START + off))
    r.clock.advance(300)
    await r.poll(CIRCUIT, replace(STEEL, activation=START + off))
    ((_, (card,)),) = r.channel.messages
    assert not has_teshin(card) and r.channel.edit_attempts == 0


async def test_a_reward_without_a_name_is_not_here_yet(rig):
    """No real feed has shown one (injected fault)."""
    r = rig(START + 5 * MINUTE)
    await r.poll(CIRCUIT, replace(STEEL, name=" "))
    assert await nothing_written(r)


# --- Teshin comes late -------------------------------------------------------------------------


async def test_a_late_teshin_is_edited_in(rig, caplog):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    r.clock.advance(300)

    with caplog.at_level(logging.INFO, SERVICE):
        for _ in range(4):
            await r.poll(CIRCUIT, STEEL)
            r.clock.advance(300)

    ((message_id, card),) = r.channel.edits
    assert message_id == 1000
    assert card == rotation_card(CIRCUIT, STEEL, r.index)
    assert r.channel.edit_attempts == 1
    assert len(r.channel.messages) == 1 and await r.keys() == [KEY]
    assert (await r.stored()).complete is True
    assert f"rotations post edited key={WEEK}" in messages(caplog, logging.INFO)

    r = await r.restart()
    await r.poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 1


async def test_a_post_that_had_teshin_is_never_edited(rig):
    r = rig(START + 5 * MINUTE)
    for steel in (STEEL, None, OCT_STEEL, STEEL, replace(STEEL, name="Zaw Riven Mod")):
        await r.poll(CIRCUIT, steel)
        r.clock.advance(300)

    assert r.channel.edit_attempts == 0 and len(r.channel.messages) == 1


@pytest.mark.parametrize("circuit", [None, BEFORE_CIRCUIT])
async def test_a_late_teshin_needs_no_official_feed(rig, circuit):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    r.clock.advance(300)

    await r.poll(circuit, STEEL)

    ((_, card),) = r.channel.edits
    assert card == rotation_card(CIRCUIT, STEEL, r.index)


async def test_a_late_teshin_waits_for_the_post_to_go_out(rig):
    r = rig(START + HOUR)
    r.channel.error = DOWN
    await r.poll(CIRCUIT, None)
    for _ in range(5):
        r.clock.advance(60)
        await r.poll(CIRCUIT, STEEL)
    assert (await r.row(KEY)).status == "pending" and r.channel.edit_attempts == 0
    assert (await r.stored()).complete is False

    r.channel.error = None
    r.clock.advance(1800)
    await r.worker.drain_once()
    await r.poll(CIRCUIT, STEEL)

    assert [i for i, _ in r.channel.edits] == [1000]
    assert len(r.channel.messages) == 1


@pytest.mark.parametrize("error", [DOWN, ConnectionResetError("reset"), TimeoutError()])
async def test_an_edit_that_fails_is_tried_again_once_a_tick(rig, caplog, error):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    r.channel.edit_error = error

    with caplog.at_level(logging.WARNING, SERVICE):
        for attempt in range(1, 30):
            r.clock.advance(3600)
            await r.poll(CIRCUIT, STEEL)
            assert r.channel.edit_attempts == attempt
    assert (await r.stored()).complete is False
    assert messages(caplog, logging.WARNING)[0] == (
        f"rotations post not edited key={WEEK} error={type(error).__name__};"
        " trying again on the next tick"
    )

    r.channel.edit_error = None
    r = await r.restart()
    for _ in range(3):
        await r.poll(CIRCUIT, STEEL)
    assert len(r.channel.edits) == 1


async def test_an_edit_that_never_answers_is_given_up_for_the_tick(rig, monkeypatch):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    real = r.channel.edit
    monkeypatch.setattr(r.channel, "edit", hangs)
    monkeypatch.setattr(followup, "DISCORD_DEADLINE", 0.01)
    async with asyncio.timeout(5):
        await r.poll(CIRCUIT, STEEL)
    assert (await r.stored()).complete is False

    monkeypatch.setattr(r.channel, "edit", real)
    await r.poll(CIRCUIT, STEEL)
    assert len(r.channel.edits) == 1


@pytest.mark.parametrize(
    "error", [PermissionDenied("403"), ChannelUnavailable("gone"), PublishError("400")]
)
async def test_an_edit_that_is_refused_is_given_up(rig, caplog, error):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    r.channel.edit_error = error

    with caplog.at_level(logging.ERROR, SERVICE):
        for _ in range(3):
            r.clock.advance(300)
            await r.poll(CIRCUIT, STEEL)

    assert r.channel.edit_attempts == 1
    assert (await r.stored()).complete is True
    assert messages(caplog, logging.ERROR) == [
        f"rotations post not edited key={WEEK} error={type(error).__name__}; giving up"
    ]


async def test_a_deleted_post_is_left_alone(rig, caplog):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    del r.channel.shown[1000]

    with caplog.at_level(logging.INFO, SERVICE):
        for _ in range(3):
            r.clock.advance(300)
            await r.poll(CIRCUIT, STEEL)

    assert r.channel.edit_attempts == 1 and len(r.channel.messages) == 1
    assert f"rotations post is gone key={WEEK}; left alone" in messages(caplog, logging.INFO)


@pytest.mark.parametrize("left,edits", [(SECOND, 1), (timedelta(0), 0)])
async def test_the_edit_is_given_up_at_the_weeks_end(rig, left, edits):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    r.at(END - left)

    for _ in range(3):
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(300)

    assert r.channel.edit_attempts == edits


async def test_a_failing_edit_stops_at_the_weeks_end(rig):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    r.channel.edit_error = DOWN
    r.at(END - 2 * HOUR)
    await r.poll_until(END + 2 * HOUR, CIRCUIT, STEEL)

    assert r.channel.edit_attempts == 24  # every five minutes of the last two hours


async def test_last_weeks_post_is_never_edited_with_this_weeks_teshin(rig):
    """Two real weeks; last week's Teshin never came."""
    r = rig(BEFORE_START + HOUR)
    await r.poll(BEFORE_CIRCUIT, None)
    r.at(OCT_START + MINUTE)
    for _ in range(3):
        await r.poll(OCT_CIRCUIT, OCT_STEEL)
        r.clock.advance(300)

    assert r.channel.edit_attempts == 0
    assert [has_teshin(card) for _, (card,) in r.channel.messages] == [False, True]


async def test_an_edit_that_cannot_be_recorded_is_made_again(rig, monkeypatch):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)

    async def mark_complete(week):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.posts, "mark_complete", mark_complete)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(CIRCUIT, STEEL)
    monkeypatch.undo()
    for _ in range(3):
        await r.poll(CIRCUIT, STEEL)

    assert [i for i, _ in r.channel.edits] == [1000, 1000]  # the same card twice: no harm
    assert len(r.channel.messages) == 1


# --- Publishing off ----------------------------------------------------------------------------


async def test_with_publishing_off_the_post_and_the_edit_are_previews(rig):
    r = rig(START + HOUR, enabled=False)
    await r.poll(CIRCUIT, None)
    for _ in range(3):
        r.clock.advance(300)
        await r.poll(CIRCUIT, STEEL)

    assert (await r.row(KEY)).status == "previewed"
    previews = await r.previews.recent(10)
    assert [(p["action"], p["channel"]) for p in previews] == [
        ("edit", "rotations"),
        ("send", "rotations"),
    ]
    ((message_id, card),) = await r.previewed_edits()
    assert (message_id, card) == (0, rotation_card(CIRCUIT, STEEL, r.index))
    assert r.channel.messages == [] and r.channel.edit_attempts == 0


async def test_a_previewed_week_is_not_posted_when_publishing_comes_on(rig):
    r = rig(START + HOUR, enabled=False)
    await r.poll(CIRCUIT, None)

    on = await r.restart(enabled=True)
    for _ in range(3):
        await on.poll(CIRCUIT, STEEL)
        on.clock.advance(3600)

    assert on.channel.messages == [] and on.channel.edit_attempts == 0
    assert await on.previewed_edits() == []


async def test_a_sent_post_is_only_edited_in_a_preview_while_publishing_is_off(rig):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)

    off = await r.restart(enabled=False)
    await off.poll(CIRCUIT, STEEL)

    assert [i for i, _ in await off.previewed_edits()] == [1000]
    assert r.channel.edit_attempts == 0


async def test_with_publishing_off_a_failed_post_waits(rig):
    """Nobody can look then, so nothing is queued again."""
    r = rig(START + HOUR)
    r.channel.error = DOWN
    await r.poll(CIRCUIT, STEEL)
    await r.until_failed(KEY)
    off = await r.restart(enabled=False)
    for _ in range(5):
        off.clock.advance(3600)
        await off.poll(CIRCUIT, STEEL)
    assert await r.keys() == [KEY] and r.channel.lookups == 0

    r.channel.error = None
    on = await off.restart(enabled=True)
    await on.poll(CIRCUIT, STEEL)
    assert await r.keys() == [KEY, RETRY] and r.posts_out() == [(TITLE, START)]


# --- A post that failed ------------------------------------------------------------------------


async def failed(r, steel=STEEL):
    """This week's post queued, and given up on by the outbox with Discord down."""
    r.channel.error = DOWN
    await r.poll(CIRCUIT, steel)
    await r.until_failed(KEY)
    return r


async def test_an_outage_over_the_weekly_change_loses_nothing(rig):
    r = rig(START + SECOND)
    r.channel.all_raise(DOWN)
    await r.poll_until(START + 5 * HOUR, CIRCUIT, STEEL)
    assert await r.keys() == [KEY]  # nobody could look, so nothing was queued again
    r.channel.all_raise(None)

    await r.poll_until(START + 8 * HOUR, CIRCUIT, STEEL)

    assert await r.keys() == [KEY, RETRY]
    assert r.posts_out() == [(TITLE, START)]
    stored = await r.stored()
    assert stored.message_id == 1000 and stored.complete is True


async def test_a_failed_post_is_queued_again_once_an_hour_until_it_is_out(rig, caplog):
    """The channel can be read, but not written to."""
    r = rig(START + SECOND)
    r.channel.error = PermissionDenied("403")
    with caplog.at_level(logging.INFO, SERVICE):
        await r.poll_until(START + 12 * HOUR, CIRCUIT, STEEL)

    keys = await r.keys()
    assert keys == [KEY, *(f"{KEY}:retry{n}" for n in range(1, len(keys)))]
    assert 10 <= len(keys) <= 12
    queued = [(await r.row(key)).created_at for key in keys]
    assert all(b - a >= HOUR for a, b in zip(queued, queued[1:], strict=False))
    assert f"rotations post queued key={RETRY}" in messages(caplog, logging.INFO)
    r.channel.error = None
    await r.poll_until(START + 16 * HOUR, CIRCUIT, STEEL)

    assert r.posts_out() == [(TITLE, START)]
    assert len(await r.keys()) <= len(keys) + 1


async def test_how_often_is_a_setting(rig):
    r = rig(START + SECOND, settings=RotationsSettings(descendia=[], enabled=True, requeue_hours=3))
    await failed(r)
    r.at(START + SECOND + 3 * HOUR - SECOND)
    await r.poll(CIRCUIT, STEEL)
    assert await r.keys() == [KEY] and r.channel.lookups == 0

    r.clock.advance(1)
    await r.poll(CIRCUIT, STEEL)
    assert await r.keys() == [KEY, RETRY]


async def test_a_failed_post_found_in_the_channel_is_not_posted_again(rig, caplog):
    """Every attempt failed, yet one had reached the channel."""
    r = rig(START + HOUR)
    r.channel.lands = 1
    await failed(r)
    r.channel.error = None
    tried = (await r.row(KEY)).updated_at

    with caplog.at_level(logging.INFO, SERVICE):
        await r.poll(CIRCUIT, STEEL)

    row = await r.row(KEY)
    assert (row.status, row.message_id, row.updated_at) == ("sent", 1000, tried)
    assert (await r.stored()).message_id == 1000  # stored with it, not on a later tick
    await r.poll_until(START + 6 * HOUR, CIRCUIT, STEEL)
    assert await r.keys() == [KEY] and len(r.channel.messages) == 1
    assert r.channel.lookups == 1
    assert f"rotations post found in the channel key={KEY} message_id=1000" in messages(
        caplog, logging.INFO
    )


async def test_a_found_post_and_its_id_are_stored_together(rig, monkeypatch):
    r = rig(START + HOUR)
    r.channel.lands = 1
    await failed(r)
    r.channel.error = None

    async def save_message(week, message_id):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.posts, "save_message", save_message)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(CIRCUIT, STEEL)
    monkeypatch.undo()
    assert (await r.row(KEY)).status == "failed"

    await r.poll(CIRCUIT, STEEL)
    assert (await r.row(KEY)).status == "sent" and len(r.channel.messages) == 1


async def test_a_found_post_still_gets_its_late_teshin(rig):
    r = rig(START + HOUR)
    r.channel.lands = 1
    await failed(r, steel=None)
    r.channel.error = None

    await r.poll(CIRCUIT, STEEL)

    ((message_id, card),) = r.channel.edits
    assert message_id == 1000 and has_teshin(card)
    assert len(r.channel.messages) == 1 and await r.keys() == [KEY]


@pytest.mark.parametrize("error", [DOWN, ConnectionResetError(), PermissionDenied("403")])
@pytest.mark.parametrize("landed", [False, True])
async def test_a_lookup_that_fails_waits_for_the_next_tick(rig, caplog, error, landed):
    r = rig(START + HOUR)
    r.channel.lands = int(landed)
    await failed(r)
    r.channel.error, r.channel.lookup_error = None, error

    with caplog.at_level(logging.WARNING, SERVICE):
        for lookups in range(1, 7):
            await r.poll(CIRCUIT, STEEL)
            assert r.channel.lookups == lookups
            r.clock.advance(300)
    assert await r.keys() == [KEY]
    assert messages(caplog, logging.WARNING)[0] == (
        f"rotations post not looked up key={KEY} error={type(error).__name__};"
        " trying again on the next tick"
    )

    r.channel.lookup_error = None
    for _ in range(3):
        await r.poll(CIRCUIT, STEEL)
    assert await r.keys() == ([KEY] if landed else [KEY, RETRY])
    assert r.posts_out() == [(TITLE, START)]


async def test_a_lookup_that_never_answers_ends_the_ticks_work(rig, monkeypatch):
    r = rig(START + HOUR)
    await failed(r, steel=None)
    r.channel.error = None
    monkeypatch.setattr(r.channel, "find_recent", hangs)
    monkeypatch.setattr(followup, "DISCORD_DEADLINE", 0.01)
    async with asyncio.timeout(5):
        await r.poll(CIRCUIT, STEEL)

    assert await r.keys() == [KEY] and r.channel.edit_attempts == 0


async def test_the_first_stall_is_the_ticks_last(rig):
    """Two weeks at once, both failed. No real weeks overlapped (injected fault)."""
    r = rig(BEFORE_START + HOUR)
    r.channel.error = DOWN
    await r.poll(replace(BEFORE_CIRCUIT, expiry=OCT_START + DAY), BEFORE_STEEL)
    await r.until_failed(BEFORE_KEY)
    r.at(OCT_START + HOUR)
    await r.tick(OCT_CIRCUIT, OCT_STEEL)
    await r.until_failed(OCT_KEY)
    keys = await r.keys()
    r.clock.advance(3600)
    r.channel.lookup_error = DOWN
    looked = r.channel.lookups

    for n in range(1, 4):
        await r.poll(OCT_CIRCUIT, OCT_STEEL)
        assert r.channel.lookups == looked + n

    r.channel.error = r.channel.lookup_error = None
    await r.poll(OCT_CIRCUIT, OCT_STEEL)
    assert len(await r.keys()) == len(keys) + 2


@pytest.mark.parametrize("others,limit,posts", [(199, 200, 1), (60, 61, 1), (60, 60, 2)])
async def test_the_channel_is_searched_as_far_back_as_the_setting_says(rig, others, limit, posts):
    """The other messages are this week's card with other times, which stand for any post in the
    channel (injected fault)."""
    r = rig(
        START + HOUR, settings=RotationsSettings(descendia=[], enabled=True, search_limit=limit)
    )
    r.channel.lands = 1
    await failed(r)
    r.channel.error = None
    card = await r.card(KEY)
    for n in range(others):
        other = replace(card, timestamp=card.timestamp - (n + 1) * HOUR)
        await r.channel.send(ChannelKey.ROTATIONS, cards=[other])

    await r.poll(CIRCUIT, STEEL)

    out = [c for _, (c,) in r.channel.messages if c.identity() == card.identity()]
    assert len(out) == posts


async def test_last_weeks_post_is_not_what_a_lookup_finds(rig):
    r = rig(BEFORE_START + MINUTE)
    await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    r.at(OCT_START + MINUTE)
    r.channel.error = DOWN
    await r.poll(OCT_CIRCUIT, OCT_STEEL)
    await r.until_failed(OCT_KEY)
    r.channel.error = None

    await r.poll(OCT_CIRCUIT, OCT_STEEL)

    assert await r.keys() == [BEFORE_KEY, OCT_KEY, f"{OCT_KEY}:retry1"]
    assert r.posts_out() == [(TITLE, BEFORE_START), (TITLE, OCT_START)]


async def test_a_retry_shows_what_has_come_since(rig):
    """Teshin came while the post was failing: the retry has him, so nothing is edited."""
    r = rig(START + HOUR)
    await failed(r, steel=None)
    r.channel.error = None

    for _ in range(3):
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(300)

    ((_, (card,)),) = r.channel.messages
    assert card == rotation_card(CIRCUIT, STEEL, r.index)
    assert r.channel.edit_attempts == 0 and (await r.stored()).complete is True


async def test_a_retry_without_teshin_is_edited_later(rig):
    r = rig(START + HOUR)
    await failed(r, steel=None)
    r.channel.error = None
    await r.poll(CIRCUIT, None)
    ((_, (card,)),) = r.channel.messages
    assert not has_teshin(card)

    await r.poll(CIRCUIT, STEEL)
    assert [(i, has_teshin(c)) for i, c in r.channel.edits] == [(1000, True)]


@pytest.mark.parametrize("circuit", [None, BEFORE_CIRCUIT])
async def test_a_retry_needs_no_feed(rig, circuit):
    r = rig(START + HOUR)
    await failed(r)
    r.channel.error = None

    await r.poll(circuit, None)

    ((_, (card,)),) = r.channel.messages
    assert card == rotation_card(CIRCUIT, STEEL, r.index)


async def test_a_retry_and_its_being_complete_are_stored_together(rig, monkeypatch):
    r = rig(START + HOUR)
    await failed(r, steel=None)
    r.channel.error = None

    async def mark_complete(week):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.posts, "mark_complete", mark_complete)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(CIRCUIT, STEEL)
    monkeypatch.undo()
    assert await r.keys() == [KEY] and (await r.stored()).complete is False

    await r.poll(CIRCUIT, STEEL)
    assert await r.keys() == [KEY, RETRY] and r.channel.edit_attempts == 0


async def test_nothing_is_looked_up_that_is_not_about_to_be_posted_again(rig):
    r = rig(START + HOUR)
    for _ in range(5):
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(3600)

    assert r.channel.lookups == 0


@pytest.mark.parametrize("left,again", [(LATE + SECOND, True), (LATE, False), (SECOND, False)])
async def test_a_failed_post_is_not_queued_again_in_the_weeks_last_hour(rig, left, again):
    r = rig(START + HOUR)
    await failed(r)
    r.channel.error = None
    r.at(END - left)

    await r.poll(CIRCUIT, STEEL)

    assert (RETRY in await r.keys()) is again
    assert r.channel.lookups == int(again)


async def test_a_failed_post_is_never_queued_again_after_its_week(rig):
    r = rig(START + HOUR)
    await failed(r)
    r.channel.error = None
    r.at(END)

    for _ in range(5):
        await r.poll(CIRCUIT, STEEL)
        r.clock.advance(3600)

    assert await r.keys() == [KEY] and r.channel.messages == []


# --- A post that would come too late -----------------------------------------------------------


async def still_pending(rig, queued):
    """This week's post queued at `queued`, then down with the outbox still trying."""
    r = rig(queued)
    r.channel.error = DOWN
    await r.poll(CIRCUIT, STEEL)
    assert (await r.row(KEY)).status == "pending"
    return r


@pytest.mark.parametrize("left,sent", [(LATE + SECOND, True), (LATE, False), (-DAY, False)])
async def test_a_post_still_pending_is_dropped_at_startup_if_its_week_is_all_but_over(
    rig, left, sent, caplog
):
    r = await still_pending(rig, END - 2 * HOUR)
    r.channel.error = None
    r.at(END - left)

    with caplog.at_level(logging.WARNING, SERVICE):
        r = await r.restart()

    row = await r.row(KEY)
    assert (row.status, row.last_error) == (
        ("sent", row.last_error) if sent else ("failed", TOO_LATE)
    )
    assert len(r.channel.messages) == int(sent)
    assert messages(caplog, logging.WARNING) == (
        [] if sent else ["rotations posts too late to send count=1"]
    )


@pytest.mark.parametrize("left,status", [(LATE + SECOND, "pending"), (LATE, "failed")])
async def test_a_post_still_pending_is_dropped_by_a_tick_too(rig, left, status):
    r = await still_pending(rig, END - 2 * HOUR)
    r.at(END - left)

    await r.tick(None, None)

    assert (await r.row(KEY)).status == status


async def test_a_post_dropped_as_too_late_is_not_posted_again(rig):
    r = await still_pending(rig, END - 70 * MINUTE)
    r.channel.error = None
    r.at(END - LATE)
    r = await r.restart()
    await r.poll_until(END + 2 * HOUR, CIRCUIT, STEEL)

    assert r.channel.messages == [] and await r.keys() == [KEY]


async def test_last_weeks_pending_post_never_goes_out_beside_this_weeks(rig):
    """Discord was down from before the change of two real weeks to after it."""
    r = rig(OCT_START - 80 * MINUTE)
    r.channel.all_raise(DOWN)
    await r.poll_until(OCT_START + HOUR, BEFORE_CIRCUIT, BEFORE_STEEL)
    r.channel.all_raise(None)

    await r.poll_until(OCT_START + 4 * HOUR, OCT_CIRCUIT, OCT_STEEL)

    assert r.posts_out() == [(TITLE, OCT_START)]


@pytest.mark.parametrize(
    "settings,has_channel",
    [
        (RotationsSettings(descendia=[]), True),
        (RotationsSettings(descendia=[], enabled=True), False),
        (RotationsSettings(descendia=[]), False),
    ],
)
@pytest.mark.parametrize("left", [3 * DAY, LATE, -DAY])
async def test_off_means_off_at_startup(rig, caplog, settings, has_channel, left):
    """Every pending rotations post is settled, long before its week ends or after."""
    r = await still_pending(rig, START + DAY)
    r.channel.error = None
    await r.outbox.enqueue("alert", "alert:a:1:2:first", ChannelKey.NEWS, {"cards": []})
    r.at(END - left)

    with caplog.at_level(logging.WARNING, SERVICE):
        await replace(r, settings=settings, has_channel=has_channel).service.startup()

    row = await r.row(KEY)
    assert (row.status, row.last_error) == ("failed", OFF)
    assert (await r.row("alert:a:1:2:first")).status == "pending"
    assert messages(caplog, logging.WARNING) == [
        "rotations posts not sent while rotations are switched off or have no channel count=1"
    ]


async def test_startup_while_off_waits_for_no_lock_with_nothing_pending(rig, tmp_path):
    """Something else holds the database's write lock (an injected fault)."""
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, STEEL)
    off = replace(r, settings=RotationsSettings(descendia=[]))
    with contextlib.closing(sqlite3.connect(tmp_path / "amir.sqlite3")) as other:
        other.execute("BEGIN IMMEDIATE")
        async with asyncio.timeout(2):
            await off.service.startup()

    assert (await r.row(KEY)).status == "sent"


async def test_switched_off_nothing_goes_out_and_startup_is_quiet_with_nothing_pending(rig, caplog):
    r = await still_pending(rig, START + HOUR)
    r.channel.error = None

    off = await r.restart(settings=RotationsSettings(descendia=[]))
    caplog.clear()
    with caplog.at_level(logging.INFO, SERVICE):
        off = await off.restart()
    for _ in range(3):
        off.clock.advance(3600)
        await off.poll(CIRCUIT, STEEL)

    assert r.channel.messages == [] and await r.keys() == [KEY]
    assert messages(caplog, logging.WARNING) == []


async def test_switched_on_again_a_week_that_lasts_is_posted_once(rig):
    """Its post was settled as he was switched off, so it goes out like one that failed."""
    r = rig(START + HOUR)
    await r.tick(CIRCUIT, STEEL)
    off = await r.restart(has_channel=False)
    assert r.channel.messages == []
    off.clock.advance(24 * 3600)

    on = await off.restart(has_channel=True)
    for _ in range(3):
        await on.poll(CIRCUIT, STEEL)
        on.clock.advance(3600)

    assert on.posts_out() == [(TITLE, START)] and await on.keys() == [KEY, RETRY]


async def test_startup_touches_nothing_else(rig):
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, STEEL)
    await r.outbox.enqueue("alert", "alert:a:1:2:first", ChannelKey.NEWS, {"cards": []})
    r.at(END + DAY)

    await r.service.startup()

    assert (await r.row(KEY)).status == "sent"
    assert (await r.row("alert:a:1:2:first")).status == "pending"


async def test_a_pending_post_whose_week_is_not_stored_is_left_alone(rig):
    """A damaged database (injected fault)."""
    r = await still_pending(rig, END - 2 * HOUR)
    async with r.db.transaction() as conn:
        await conn.execute("DELETE FROM rotation_posts")
    r.at(END)

    await r.service.startup()

    assert (await r.row(KEY)).status == "pending"


async def test_startup_on_an_empty_database_does_nothing(rig):
    r = rig(START)
    await r.service.startup()

    assert await nothing_written(r)


async def test_another_week_whose_key_begins_alike_is_no_concern(rig):
    """Its rows are told apart by the whole key (no real week has such a number)."""
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, STEEL)
    other = {"cards": [Card(title="x").to_dict()], "text": None, "role_ping_id": None}
    await r.outbox.enqueue("rotations", f"{KEY}0", ChannelKey.ROTATIONS, other)
    await r.outbox.mark_failed((await r.row(f"{KEY}0")).id, "x")

    for _ in range(3):
        r.clock.advance(3600)
        await r.poll(CIRCUIT, STEEL)

    assert await r.keys() == [KEY, f"{KEY}0"] and r.channel.lookups == 0


def test_a_stall_is_a_transient_failure():
    assert followup.may_pass(TransientPublishError("x")) and followup.may_pass(TimeoutError())
    assert not followup.may_pass(PermissionDenied("403"))


def test_a_retry_is_the_same_post_as_what_it_repeats():
    assert {post_of(KEY), post_of(RETRY), post_of(f"{KEY}:retry12")} == {KEY}
