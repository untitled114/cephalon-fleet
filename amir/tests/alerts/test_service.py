"""When alert sets are posted: polls built from the real alerts, a frozen clock, the real outbox
worker (drained after every poll, as in production) and a channel that only records. Nothing is
invented but failures."""

import asyncio
import contextlib
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from amir.alerts.cards import ShownSet, first_card
from amir.alerts.service import post_of
from amir.config.settings import AlertsSettings
from amir.publishing.gate import ChannelKey, PermissionDenied
from amir.storage.db import Database

from .conftest import (
    CALL_TITLE,
    DOWN,
    EVENT_TAGS,
    EVENTS,
    HISTORY,
    HOUR,
    LONG_END,
    LONG_SET,
    MINUTE,
    NYX,
    NYX_CALL,
    NYX_END,
    NYX_FIRST,
    NYX_RECALL,
    NYX_RETRY,
    NYX_SET,
    NYX_START,
    OFF,
    POLL,
    SECOND,
    SHORT_END,
    SHORT_SET,
    TITLE,
    TODAY,
    TOO_LATE,
    UNTAGGED,
    Rig,
    alerts_in,
    damage,
    poll_until,
)

WEEKEND_FIRST = "alert::1738339200:1738598400:first"  # untagged, ends 2025-02-03 16:00 UTC
GLYPH_FIRST = "alert::1736967600:1739646000:first"  # untagged, ends 2025-02-15 19:00 UTC
WEEKEND_END = datetime(2025, 2, 3, 16, 0, tzinfo=UTC)


async def live_through(r, feed, until, index):
    """Poll up to `until`: every five minutes near the last day's start, else hourly."""
    while r.clock.now() < until:
        await r.poll(feed, index)
        near = abs(r.clock.now() - (NYX_END - 24 * HOUR)) < 2 * HOUR
        r.clock.advance(300 if near else 3600)


# --- The first post --------------------------------------------------------------------------


async def test_a_set_posts_once_for_four_gifts(rig, index):
    r = rig(NYX_START + POLL)

    for _ in range(3):
        await r.poll(NYX, index)
        r.clock.advance(300)

    assert await r.keys() == [NYX_FIRST]
    row = await r.row(NYX_FIRST)
    assert (row.kind, row.channel, row.status) == ("alert", ChannelKey.NEWS, "sent")
    assert row.payload["role_ping_id"] is None and row.payload["text"] is None
    assert r.channel.titles() == [TITLE]
    description = (await r.card(NYX_FIRST)).description
    for part in ("Systems", "Neuroptics", "Chassis"):
        assert f"**Nyx {part} Blueprint**" in description
    assert "**Nyx Blueprint**" in description


async def test_today_is_two_sets(rig, index, texts):
    r = rig(datetime(2026, 11, 28, 12, 0, tzinfo=UTC))

    await r.poll(TODAY, index, texts)

    assert await r.keys() == [f"alert:{LONG_SET}:first", f"alert:{SHORT_SET}:first"]
    posts = [card.description for _, (card,) in r.channel.messages]
    assert "Exilus Warframe Adapter" in posts[0] and "Cinxia (Ceres)" in posts[0]
    assert "Forma" in posts[1] and "V Prime (Venus)" in posts[1]
    assert (await r.sets.get(LONG_SET)).first_message_id is None  # stored by the next poll

    await r.poll(TODAY, index, texts)
    assert (await r.sets.get(LONG_SET)).first_message_id == 1000
    assert (await r.sets.get(SHORT_SET)).first_message_id == 1001
    assert (await r.sets.get(LONG_SET)).alert_ids == (
        "6ae391d00626089aa60f1071",
        "6ae3922e1fd7fa768c07b109",
    )


async def test_untagged_posts_and_event_alerts_never_do(rig, index):
    r = rig(datetime(2025, 1, 10, 16, 3, tzinfo=UTC))
    end = datetime(2025, 2, 16, tzinfo=UTC)
    while r.clock.now() < end:
        await r.poll(UNTAGGED, index)
        r.clock.advance(7200)
    keys = await r.keys()
    assert [k for k in keys if k.endswith(":first")] == [
        "alert::1736524800:1736784000:first",
        GLYPH_FIRST,
        "alert::1737129600:1737388800:first",
        "alert::1737734400:1737993600:first",
        WEEKEND_FIRST,
    ]
    # The month-long glyph is the only one over 72 h, so the only one with a last call.
    assert [k for k in keys if not k.endswith(":first")] == ["alert::1736967600:1739646000:call"]


async def test_event_alerts_never_post_even_beside_gifts(rig, index):
    alerts = alerts_in(EVENTS)
    r = rig(min(a.activation for a in alerts))
    moments = {a.activation + timedelta(minutes=m) for a in alerts for m in (0, 30, 85)}
    for now in sorted(moments):
        r.at(now)
        await r.poll(tuple(a for a in alerts if a.activation <= now < a.expiry), index)

    events = [a for a in alerts if a.tag in EVENT_TAGS]
    assert {a.tag for a in events} == EVENT_TAGS
    posted = " ".join(await r.keys())
    assert posted.count(":first") == 2  # the February gifts and November's
    assert not any(tag in posted for tag in EVENT_TAGS)
    assert not any(a.id in s.alert_ids for s in await r.sets.open() for a in events)


async def test_a_set_that_has_not_started_waits(rig, index):
    r = rig(NYX_START - SECOND)

    await r.poll(NYX, index)
    assert await r.keys() == []

    r.clock.advance(1)
    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST]


async def test_disabled_does_nothing(rig, index):
    r = rig(NYX_START + POLL, settings=AlertsSettings())

    await r.poll(NYX, index)

    assert await r.keys() == [] and await r.sets.open() == []


async def test_no_readable_feed_at_the_start_posts_nothing(rig, index):
    r = rig(NYX_START + POLL)

    await r.poll(None, index)
    assert await r.keys() == []

    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST]


async def test_the_stored_set_needs_no_feed_to_show_its_gifts(rig, index, texts):
    r = rig(datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    await r.poll(TODAY, index, texts)

    stored = await r.sets.get(LONG_SET)

    shown = ShownSet.from_dict(stored.shown)
    assert (stored.tag, stored.activation, stored.expiry) == (
        shown.tag,
        shown.activation,
        shown.expiry,
    )
    assert first_card(shown) == await r.card(f"alert:{LONG_SET}:first")
    assert not stored.call_done and not stored.ended_done and stored.listed


# --- Starting late ---------------------------------------------------------------------------


async def test_a_late_start_posts_with_an_hour_left_and_marks_the_call_done(rig, index):
    r = rig(NYX_END - HOUR - SECOND)  # just over an hour left

    await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST]
    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).call_done is True
    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST]


async def test_a_late_start_with_an_hour_or_less_left_posts_nothing(rig, index):
    r = rig(NYX_END - HOUR)

    for _ in range(13):
        await r.poll(NYX, index)
        r.clock.advance(300)

    assert await r.keys() == [] and await r.sets.open() == []


@pytest.mark.parametrize("left", [24 * HOUR, 24 * HOUR + SECOND, 25 * HOUR - SECOND])
async def test_a_set_first_seen_about_a_day_before_its_end_posts_only_once(rig, index, left):
    """A call within the hour of the first post would only repeat it."""
    r = rig(NYX_END - left)

    await r.poll(NYX, index)
    assert (await r.sets.get(NYX_SET)).call_done is True
    for _ in range(30):
        r.clock.advance(3600)
        await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST]
    assert r.channel.titles() == [TITLE]


async def test_a_set_first_seen_an_hour_more_than_a_day_before_still_gets_its_call(rig, index):
    r = rig(NYX_END - 25 * HOUR)
    await r.poll(NYX, index)
    assert (await r.sets.get(NYX_SET)).call_done is False

    r.clock.advance(3600)
    await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]


async def test_without_a_late_minimum_a_set_first_seen_at_the_windows_start_posts_once(rig, index):
    settings = AlertsSettings(enabled=True, late_min_hours=0)
    r = rig(NYX_END - 24 * HOUR, settings=settings)

    for _ in range(3):
        await r.poll(NYX, index)
        r.clock.advance(300)

    assert r.channel.titles() == [TITLE]


# --- The last call ---------------------------------------------------------------------------


async def test_a_24_hour_gift_gets_no_last_call(rig, index):
    start = datetime(2025, 1, 31, 20, 0, tzinfo=UTC)
    gifts = tuple(a for a in alerts_in(HISTORY) if a.activation == start)
    assert len(gifts) == 2 and all(a.expiry - start == 24 * HOUR for a in gifts)
    r = rig(start + POLL)

    for _ in range(25 * 12):
        await r.poll(gifts, index)
        r.clock.advance(300)

    assert await r.keys() == ["alert:LotusGift:1738353600:1738440000:first"]


async def test_a_long_set_gets_one_last_call_a_day_before(rig, index):
    r = rig(NYX_START + POLL)

    await live_through(r, NYX, NYX_END + HOUR, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    called_at = (await r.row(NYX_CALL)).created_at
    assert NYX_END - 24 * HOUR <= called_at < NYX_END - 24 * HOUR + POLL
    assert r.channel.titles() == [TITLE, CALL_TITLE]
    row = await r.row(NYX_CALL)
    assert (row.kind, row.channel) == ("alert", ChannelKey.NEWS)
    assert row.payload["role_ping_id"] is None and row.payload["text"] is None
    description = r.channel.messages[1][1][0].description
    assert "Nyx Neuroptics Blueprint" in description
    assert f"<t:{int(NYX_END.timestamp())}:R>" in description


async def test_exactly_72_hours_is_not_over_72_hours(rig, index):
    r = rig(datetime(2026, 11, 27, 20, 5, tzinfo=UTC))
    while r.clock.now() < LONG_END + 2 * HOUR:
        await r.poll(TODAY, index)
        r.clock.advance(900)

    assert await r.keys() == [
        f"alert:{LONG_SET}:first",
        f"alert:{SHORT_SET}:first",
        f"alert:{LONG_SET}:call",
    ]


async def test_no_last_call_while_a_good_poll_lacks_the_set(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)

    await r.poll((), index)  # a good poll, and Nyx is not in it
    assert await r.keys() == [NYX_FIRST]
    assert (await r.sets.get(NYX_SET)).listed is False

    r.clock.advance(300)
    await r.poll(NYX, index)  # back: that poll was stale
    assert await r.keys() == [NYX_FIRST, NYX_CALL]


async def test_a_vanished_set_is_unlisted_by_a_feed_read_whole(rig, index):
    r = rig(datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    await r.poll(TODAY, index)
    r.clock.advance(300)

    await r.poll(tuple(a for a in alerts_in(TODAY) if a.expiry == LONG_END), index, whole=True)

    assert (await r.sets.get(LONG_SET)).listed is True
    assert (await r.sets.get(SHORT_SET)).listed is False


async def test_a_feed_read_in_part_unlists_nothing_and_loses_no_call(rig, index):
    """No entry could be read (the feed gave (), an injected fault): the failed first post is
    still retried in the last day, and the set is still live."""
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    r.at(NYX_END - 20 * HOUR)

    await r.poll((), index, whole=False)
    r.clock.advance(300)
    await r.poll((), index, whole=False)

    assert (await r.sets.get(NYX_SET)).listed is True
    assert await r.keys() == [NYX_FIRST, NYX_RETRY]
    assert r.channel.titles() == [TITLE]


async def test_a_set_whose_only_entry_could_not_be_read_keeps_its_last_call(rig, index):
    """Today's second set is read fine; the first one's entries are not (an injected fault)."""
    r = rig(LONG_END - 48 * HOUR)
    await r.poll(TODAY, index)
    posted = [f"alert:{LONG_SET}:first", f"alert:{SHORT_SET}:first"]
    assert await r.keys() == posted
    r.at(LONG_END - 24 * HOUR)
    other = tuple(a for a in alerts_in(TODAY) if a.expiry == SHORT_END)

    await r.poll(other, index, whole=False)

    assert (await r.sets.get(LONG_SET)).listed is True
    assert await r.keys() == [*posted, f"alert:{LONG_SET}:call"]


async def test_a_set_already_gone_stays_gone_on_a_partial_poll(rig, index):
    """The first set was seen to leave; a later list is read only in part (injected faults)."""
    r = rig(LONG_END - 48 * HOUR)
    await r.poll(TODAY, index)
    other = tuple(a for a in alerts_in(TODAY) if a.expiry == SHORT_END)
    await r.poll(other, index)
    r.at(LONG_END - 24 * HOUR)

    await r.poll(other, index, whole=False)

    assert (await r.sets.get(LONG_SET)).listed is False
    assert (await r.sets.get(SHORT_SET)).listed is True
    assert await r.keys() == [f"alert:{LONG_SET}:first", f"alert:{SHORT_SET}:first"]


async def test_a_set_met_on_a_partial_poll_stays_listed(rig, index):
    """Also through a later poll that could not read it (injected faults)."""
    r = rig(LONG_END - 48 * HOUR)
    long = tuple(a for a in alerts_in(TODAY) if a.expiry == LONG_END)

    await r.poll(long, index, whole=False)
    assert (await r.sets.get(LONG_SET)).listed is True
    r.clock.advance(300)
    await r.poll((), index, whole=False)

    assert (await r.sets.get(LONG_SET)).listed is True


async def test_a_database_that_fails_after_a_set_was_met_costs_it_no_post(rig, index, monkeypatch):
    """The list of open sets cannot be read on a partial poll (an injected fault): the new set is
    queued first."""
    r = rig(LONG_END - 48 * HOUR)

    async def fails():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.sets, "open", fails)
    with pytest.raises(sqlite3.OperationalError):
        await r.tick(TODAY, index, whole=False)

    assert await r.keys() == [f"alert:{LONG_SET}:first", f"alert:{SHORT_SET}:first"]


async def test_an_unreadable_feed_does_not_lose_the_last_call(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)

    await r.poll(None, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert "Nyx Chassis Blueprint" in (await r.card(NYX_CALL)).description


async def test_a_set_gone_from_the_feed_stays_gone_while_it_cannot_be_read(rig, index):
    """Known from the database, not memory: the process that saw it go is not the one asked."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 30 * HOUR)
    await r.poll((), index)

    r.at(NYX_END - 24 * HOUR)
    restarted = await r.restart()
    for _ in range(3):
        await restarted.poll(None, index)
        r.clock.advance(300)

    assert await r.keys() == [NYX_FIRST]


async def test_the_last_call_is_never_later_than_an_hour_before_the_end(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - HOUR + SECOND)

    await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST]


async def test_the_last_call_may_be_an_hour_before_the_end(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - HOUR)

    await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]


# --- One post, not two, in the last day ------------------------------------------------------


async def test_a_first_post_still_stuck_when_the_day_begins_stands_in_for_the_call(rig, index):
    """Discord is down over the last day's start: one post when it is back, not two."""
    r = rig(NYX_END - 25 * HOUR)
    r.channel.error = DOWN
    await poll_until(r, NYX, NYX_END - 23 * HOUR, index)
    r.channel.error = None
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE]
    assert NYX_CALL not in await r.keys()


async def test_a_retried_first_post_in_the_last_day_stands_in_for_the_call(rig, index):
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    r.at(NYX_END - 20 * HOUR)

    await r.poll(NYX, index)
    r.clock.advance(300)
    await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST, NYX_RETRY]
    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).call_done is True


async def test_a_first_post_that_failed_and_is_not_due_again_gets_no_call(rig, index):
    r = rig(NYX_END - 25 * HOUR, settings=AlertsSettings(enabled=True, requeue_hours=2))
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)  # just inside the window
    r.channel.error = None

    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST]
    assert (await r.sets.get(NYX_SET)).call_done is True

    await poll_until(r, NYX, NYX_END, index)
    assert r.channel.titles() == [TITLE]  # its retry, an hour later


async def test_killed_after_the_enqueue_and_back_in_the_last_day_posts_once(rig, index):
    r = rig(NYX_END - 25 * HOUR)
    await r.tick(NYX, index)  # killed before the outbox had its turn
    r.at(NYX_END - 23 * HOUR)

    r = await r.restart()  # the outbox sends it before the first poll ends
    assert r.channel.titles() == [TITLE]
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).call_done is True


@pytest.mark.parametrize("landed", [False, True])
async def test_killed_mid_send_and_back_in_the_last_day_posts_once(rig, index, landed):
    r = rig(NYX_END - 25 * HOUR)
    await r.tick(NYX, index)
    row = await r.row(NYX_FIRST)
    assert await r.outbox.mark_sending(row.id)
    if landed:  # Discord took it, and the process stopped before that was recorded
        await r.channel.send(ChannelKey.NEWS, cards=[await r.card(NYX_FIRST)])
    r.at(NYX_END - 23 * HOUR)

    r = await r.restart()
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE]


async def test_stopped_while_backing_off_and_back_in_the_last_day_posts_once(rig, index):
    r = rig(NYX_END - 25 * HOUR)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    assert (await r.row(NYX_FIRST)).attempts == 1
    r.channel.error = None
    r.at(NYX_END - 23 * HOUR)

    r = await r.restart()
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE]


async def test_a_first_post_sent_before_the_last_day_still_gets_its_call_after_a_restart(
    rig, index
):
    r = rig(NYX_END - 25 * HOUR)
    await r.poll(NYX, index)
    r.at(NYX_END - 23 * HOUR)

    r = await r.restart()
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE, CALL_TITLE]


@pytest.mark.parametrize(
    "back",
    [
        24 * HOUR - SECOND,
        24 * HOUR,
        24 * HOUR + MINUTE,
        24 * HOUR + 30 * MINUTE,
        25 * HOUR - SECOND,
    ],
)
async def test_a_first_post_that_lands_just_before_the_last_day_stands_in(rig, index, back):
    """Killed before the outbox had its turn, and back in the hour before the call is due: no
    call minutes after the post."""
    r = rig(NYX_START + POLL)
    await r.tick(NYX, index)
    r.at(NYX_END - back)

    r = await r.restart()
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).call_done is True


async def test_a_first_post_that_lands_exactly_an_hour_before_the_last_day_keeps_its_call(
    rig, index
):
    r = rig(NYX_START + POLL)
    await r.tick(NYX, index)
    r.at(NYX_END - 25 * HOUR)

    r = await r.restart()
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE, CALL_TITLE]


# --- A first post that failed ----------------------------------------------------------------


async def test_a_failed_post_is_queued_again_while_the_set_is_live(rig, index):
    """Discord refuses for two and a half hours, then recovers."""
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    start = r.clock.now()
    await poll_until(r, NYX, start + timedelta(hours=2, minutes=30), index)
    keys = await r.keys()
    assert keys == [NYX_FIRST, NYX_RETRY, f"alert:{NYX_SET}:retry2"]
    assert [(await r.row(k)).status for k in keys] == ["failed", "failed", "pending"]
    created = [(await r.row(k)).created_at for k in keys]
    assert all(b - a >= HOUR for a, b in zip(created, created[1:], strict=False))

    r.channel.error = None
    await poll_until(r, NYX, start + timedelta(hours=8), index)

    assert await r.keys() == keys
    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).first_message_id == 1000


async def test_a_failed_post_waits_its_time_and_shows_the_same_card(rig, index):
    start = NYX_START + POLL
    r = rig(start, settings=AlertsSettings(enabled=True, requeue_hours=2))
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None

    r.at(start + 2 * HOUR - SECOND)
    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST]

    r.clock.advance(1)
    await r.poll(None, index)  # the feed is down too: the stored text is enough
    assert await r.keys() == [NYX_FIRST, NYX_RETRY]
    assert await r.card(NYX_RETRY) == await r.card(NYX_FIRST)
    row = await r.row(NYX_RETRY)
    assert (row.kind, row.channel, row.payload["role_ping_id"]) == ("alert", ChannelKey.NEWS, None)
    assert r.channel.titles() == [TITLE]


async def test_a_refused_post_is_queued_at_most_once_an_hour(rig, index):
    """A missing permission, for a whole day: eight attempts an hour at most, never a flood."""
    r = rig(NYX_START + POLL)
    r.channel.error = PermissionDenied("403")

    await poll_until(r, NYX, NYX_START + POLL + 24 * HOUR, index)

    assert 20 <= len(await r.keys()) <= 24
    assert r.channel.attempts <= 24 * 8
    assert r.channel.messages == []


async def test_a_failed_post_of_a_set_gone_from_the_feed_is_left_alone(rig, index):
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    r.clock.advance(7200)

    await r.poll((), index)
    await r.poll(None, index)

    assert await r.keys() == [NYX_FIRST]


@pytest.mark.parametrize("feed", [NYX, (), None])
async def test_a_failed_row_of_an_ended_set_is_never_queued_again(rig, index, feed):
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    r.at(NYX_END)

    await r.poll(feed, index)

    assert await r.keys() == [NYX_FIRST]
    assert r.channel.messages == []


@pytest.mark.parametrize("feed", [NYX, None])
async def test_no_retry_with_an_hour_or_less_left(rig, index, feed):
    r = rig(NYX_END - 4 * HOUR)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    r.at(NYX_END - HOUR)

    while r.clock.now() < NYX_END + HOUR:
        await r.poll(feed, index)
        r.clock.advance(300)

    assert await r.keys() == [NYX_FIRST]
    assert r.channel.messages == []


async def test_a_retry_with_just_over_an_hour_left(rig, index):
    r = rig(NYX_END - 4 * HOUR)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    r.at(NYX_END - HOUR - SECOND)

    await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST, NYX_RETRY]
    assert r.channel.titles() == [TITLE]


async def call_failed(r, index):
    """Nyx's first post is out, and its last call has just failed, about 23 hours before the end."""
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_CALL)
    r.channel.error = None


async def test_two_hours_without_discord_as_the_last_day_begins_lose_no_call(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR - 5 * MINUTE)
    r.channel.all_raise(DOWN)
    await poll_until(r, NYX, NYX_END - 22 * HOUR, index)
    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    r.channel.all_raise(None)

    await r.poll(NYX, index)
    lookups = r.channel.lookups
    await poll_until(r, NYX, NYX_END + HOUR, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL, NYX_RECALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]
    assert r.channel.lookups == lookups  # it is out: nothing more to look for
    assert await r.card(NYX_RECALL) == await r.card(NYX_CALL)
    row = await r.row(NYX_RECALL)
    assert (row.kind, row.channel, row.payload["role_ping_id"]) == ("alert", ChannelKey.NEWS, None)
    assert row.created_at < NYX_END - 22 * HOUR + POLL


@pytest.mark.parametrize("hours,fewest,most", [(1, 18, 23), (5, 5, 5)])
async def test_a_refused_call_is_queued_again_in_its_time_until_its_window_closes(
    rig, index, hours, fewest, most
):
    """A missing permission, for the whole last day."""
    r = rig(NYX_START + POLL, settings=AlertsSettings(enabled=True, requeue_hours=hours))
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    r.channel.error = PermissionDenied("403")

    await poll_until(r, NYX, NYX_END + HOUR, index)

    calls = [key for key in await r.keys() if ":call" in key]
    assert await r.keys() == [NYX_FIRST, *calls]
    assert fewest <= len(calls) <= most
    created = [(await r.row(key)).created_at for key in calls]
    assert all(b - a >= hours * HOUR for a, b in zip(created, created[1:], strict=False))
    assert created[-1] <= NYX_END - HOUR
    assert {(await r.row(key)).status for key in calls} == {"failed"}
    assert r.channel.titles() == [TITLE]


async def test_a_failed_call_waits_its_time(rig, index):
    r = rig(NYX_START + POLL, settings=AlertsSettings(enabled=True, requeue_hours=2))
    await call_failed(r, index)

    r.at(NYX_END - 22 * HOUR - SECOND)
    await r.poll(NYX, index)
    assert NYX_RECALL not in await r.keys()

    r.clock.advance(1)
    await r.poll(None, index)  # the feed is down too: the stored text is enough
    assert r.channel.titles() == [TITLE, CALL_TITLE]


@pytest.mark.parametrize("left,again", [(HOUR, True), (HOUR - SECOND, False)])
async def test_a_failed_call_is_queued_again_up_to_an_hour_before_the_end(rig, index, left, again):
    r = rig(NYX_START + POLL)
    await call_failed(r, index)
    r.at(NYX_END - left)

    await r.poll(NYX, index)

    assert (NYX_RECALL in await r.keys()) is again
    assert (r.channel.titles() == [TITLE, CALL_TITLE]) is again


async def test_a_call_queued_again_is_dropped_under_an_hour_before_the_end(rig, index):
    r = rig(NYX_START + POLL)
    await call_failed(r, index)
    r.at(NYX_END - HOUR)
    await r.tick(NYX, index)
    r.clock.advance(1)

    r = await r.restart()

    assert (await r.row(NYX_RECALL)).last_error == TOO_LATE
    assert r.channel.titles() == [TITLE]


async def test_a_call_queued_again_may_still_go_out_an_hour_before_the_end(rig, index):
    r = rig(NYX_START + POLL)
    await call_failed(r, index)
    r.at(NYX_END - HOUR)
    await r.tick(NYX, index)

    r = await r.restart()

    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_a_failed_call_of_a_set_gone_from_the_feed_is_left_alone(rig, index):
    r = rig(NYX_START + POLL)
    await call_failed(r, index)

    await r.poll((), index)
    await r.poll(None, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]


async def test_a_call_that_was_previewed_is_never_queued_again(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    off = await r.restart(enabled=False)
    await off.poll(NYX, index)
    assert (await r.row(NYX_CALL)).status == "previewed"

    on = await off.restart(enabled=True)
    for _ in range(4):
        on.clock.advance(3600)
        await on.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert r.channel.titles() == [TITLE] and r.channel.lookups == 0


async def test_a_previewed_first_post_is_handled(rig, index):
    """Publishing off: previews only; nothing is queued again, then or once it is on."""
    r = rig(NYX_START + POLL, enabled=False)
    await r.poll(NYX, index)
    assert (await r.row(NYX_FIRST)).status == "previewed"

    on = await r.restart(enabled=True)
    for _ in range(4):
        r.clock.advance(3600)
        await on.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST]
    assert on.channel.messages == [] and await r.previews.count() == 1
    assert (await r.sets.get(NYX_SET)).first_message_id is None


async def test_a_set_that_is_only_previewed_has_its_call_previewed(rig, index):
    r = rig(NYX_START + POLL, enabled=False)

    await live_through(r, NYX, NYX_END + HOUR, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert {(await r.row(k)).status for k in await r.keys()} == {"previewed"}
    assert r.channel.messages == []


# --- Nothing goes out after the end, or just before it ---------------------------------------


@pytest.mark.parametrize("back", [10 * MINUTE, 59 * MINUTE, timedelta(0), -10 * MINUTE])
@pytest.mark.parametrize("left", [61 * MINUTE, 90 * MINUTE, 2 * HOUR, 5 * HOUR])
async def test_an_outage_until_a_set_is_all_but_over_sends_no_first_post(rig, index, left, back):
    r = rig(NYX_END - left)
    r.channel.error = DOWN
    await poll_until(r, NYX, NYX_END - back, index)
    r.channel.error = None
    await poll_until(r, None, NYX_END + 2 * HOUR, index)

    assert r.channel.messages == []
    keys = await r.keys()
    assert {(await r.row(k)).status for k in keys} == {"failed"}
    assert (await r.row(keys[-1])).last_error == TOO_LATE


@pytest.mark.parametrize("back", [10 * MINUTE, timedelta(0), -10 * MINUTE])
async def test_an_outage_until_a_set_is_all_but_over_sends_no_last_call(rig, index, back):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 90 * MINUTE)  # back late: the call is queued with Discord down
    r.channel.error = DOWN
    await poll_until(r, NYX, NYX_END - back, index)
    r.channel.error = None
    await poll_until(r, NYX, NYX_END + 2 * HOUR, index)

    assert r.channel.titles() == [TITLE]
    row = await r.row(NYX_CALL)
    assert (row.status, row.last_error) == ("failed", TOO_LATE)


async def test_an_outage_that_ends_in_time_sends_both(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 90 * MINUTE)
    r.channel.error = DOWN
    await poll_until(r, NYX, NYX_END - 75 * MINUTE, index)
    r.channel.error = None
    await poll_until(r, NYX, NYX_END, index)

    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_a_waiting_call_may_still_go_out_an_hour_before_the_end(rig, index):
    """The call's own limit, not the first post's: at one hour left it is still wanted."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - HOUR)
    await r.tick(NYX, index)

    r = await r.restart()
    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_a_waiting_call_is_dropped_under_an_hour_before_the_end(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - HOUR)
    await r.tick(NYX, index)
    r.clock.advance(1)

    r = await r.restart()
    assert r.channel.titles() == [TITLE]
    assert (await r.row(NYX_CALL)).last_error == TOO_LATE


@pytest.mark.parametrize("late", [timedelta(0), SECOND])
async def test_without_limits_a_post_is_still_dropped_at_the_end(rig, index, late):
    settings = AlertsSettings(enabled=True, late_min_hours=0, last_call_until_hours=0)
    r = rig(NYX_START + POLL, settings=settings)
    await r.poll(NYX, index)
    r.at(NYX_END - MINUTE)
    await r.tick(NYX, index)  # the call, a minute before the end
    assert (await r.row(NYX_CALL)).status == "pending"
    r.at(NYX_END + late)

    r = await r.restart()
    assert r.channel.titles() == [TITLE]
    assert (await r.row(NYX_CALL)).last_error == TOO_LATE


@pytest.mark.parametrize("feed", [NYX, (), None])
async def test_nothing_is_queued_for_a_set_that_has_ended(rig, index, feed):
    """Even with the last call allowed up to the very end."""
    settings = AlertsSettings(enabled=True, last_call_until_hours=0)
    r = rig(NYX_START + POLL, settings=settings)
    await r.poll(NYX, index)
    await r.poll(NYX, index)
    before = await r.sets.get(NYX_SET)
    r.at(NYX_END)

    await r.poll(feed, index)

    assert await r.keys() == [NYX_FIRST]
    assert await r.sets.get(NYX_SET) == replace(before, ended_done=True)


# --- Restarts --------------------------------------------------------------------------------


async def test_a_restart_never_repeats_a_post(tmp_path, make_clock, index):
    """Every poll is a new process on the same database file, for the whole life of a set."""
    clock = make_clock(NYX_START + POLL)
    path = tmp_path / "restarts.sqlite3"
    r = None
    while clock.now() < NYX_END + 2 * HOUR:
        db = await Database.open(path)
        await db.migrate()
        try:
            r = Rig(db, clock) if r is None else await r.restart(db=db)
            await r.poll(NYX, index)
            keys = await r.keys()
        finally:
            await db.close()
        clock.advance(7200)

    assert keys == [NYX_FIRST, NYX_CALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_pending_rows_of_ended_sets_are_settled_as_failed(rig, index):
    r = rig(WEEKEND_END - 3 * HOUR)
    await r.tick(UNTAGGED, index)  # the weekend's alert and the month-long one; then stopped
    r.at(WEEKEND_END + HOUR)
    await r.outbox.enqueue("news", "news:forum:1", ChannelKey.NEWS, {"cards": []})

    await r.service.startup()

    row = await r.row(WEEKEND_FIRST)
    assert (row.status, row.last_error) == ("failed", TOO_LATE)
    assert (await r.row(GLYPH_FIRST)).status == "pending"
    assert (await r.row("news:forum:1")).status == "pending"
    r.clock.advance(60)
    await r.service.startup()  # settling twice changes nothing
    assert (await r.row(WEEKEND_FIRST)).updated_at == row.updated_at

    await r.tick(UNTAGGED, index)
    assert await r.keys() == [GLYPH_FIRST, WEEKEND_FIRST, "news:forum:1"]


async def test_pending_rows_of_sets_about_to_end_are_settled_too(rig, index):
    r = rig(LONG_END - 2 * HOUR)
    await r.tick(TODAY, index)  # both sets, neither sent; then stopped
    r.at(LONG_END - HOUR)

    await r.service.startup()

    assert (await r.row(f"alert:{LONG_SET}:first")).last_error == TOO_LATE
    assert (await r.row(f"alert:{SHORT_SET}:first")).status == "pending"  # two hours left


async def test_a_post_interrupted_before_the_end_is_not_sent_after_it(rig, index):
    """Claimed, then the process stopped. Reconciliation finds no message and requeues it, so
    startup() comes after that and before the outbox drains."""
    r = rig(NYX_END - 2 * HOUR)
    await r.tick(NYX, index)
    assert await r.outbox.mark_sending((await r.row(NYX_FIRST)).id)
    r.at(NYX_END + HOUR)

    r = await r.restart()

    assert (await r.row(NYX_FIRST)).last_error == TOO_LATE
    assert r.channel.messages == []


async def test_a_settled_outcome_is_never_changed_at_startup(rig, index):
    r = rig(LONG_END - 2 * HOUR)
    await r.poll(TODAY, index)
    r.at(LONG_END + 2 * HOUR)

    await r.service.startup()

    assert {(await r.row(k)).status for k in await r.keys()} == {"sent"}


@pytest.mark.parametrize("left", [2 * HOUR, HOUR, -HOUR])
async def test_off_means_off_at_startup(rig, index, caplog, left):
    """Every pending alert post is settled, long before its set ends or after; nothing else is."""
    r = rig(NYX_END - 3 * HOUR)
    await r.tick(NYX, index)
    await r.outbox.enqueue("news", "news:forum:1", ChannelKey.NEWS, {"cards": []})
    r.at(NYX_END - left)

    with caplog.at_level(logging.WARNING, "amir.alerts.service"):
        await replace(r, settings=AlertsSettings()).service.startup()

    row = await r.row(NYX_FIRST)
    assert (row.status, row.last_error) == ("failed", OFF)
    assert row.updated_at == r.clock.now()
    assert (await r.row("news:forum:1")).status == "pending"
    assert [rec.getMessage() for rec in caplog.records if rec.name == "amir.alerts.service"] == [
        "alert posts not sent while alerts are switched off count=1"
    ]


async def test_startup_while_off_waits_for_no_lock_with_nothing_pending(rig, index, tmp_path):
    """Something else holds the database's write lock (an injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    off = replace(r, settings=AlertsSettings())
    with contextlib.closing(sqlite3.connect(tmp_path / "amir.sqlite3")) as other:
        other.execute("BEGIN IMMEDIATE")
        async with asyncio.timeout(2):
            await off.service.startup()

    assert (await r.row(NYX_FIRST)).status == "sent"


async def test_switched_off_nothing_goes_out_and_startup_is_quiet_with_nothing_pending(
    rig, index, caplog
):
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(NYX, index)  # backing off as he is stopped
    r.channel.error = None

    off = await r.restart(settings=AlertsSettings())
    caplog.clear()
    with caplog.at_level(logging.INFO, "amir.alerts.service"):
        off = await off.restart()
    for _ in range(3):
        off.clock.advance(3600)
        await off.poll(NYX, index)

    assert r.channel.messages == [] and await r.keys() == [NYX_FIRST]
    assert [rec for rec in caplog.records if rec.name == "amir.alerts.service"] == []


async def test_a_first_start_with_alerts_off_changes_nothing(rig):
    r = rig(NYX_START, settings=AlertsSettings())

    await r.service.startup()

    assert await r.keys() == [] and await r.sets.open() == []


async def test_switched_on_again_a_set_still_live_is_posted_once(rig, index):
    """Its post was settled as he was switched off, so it goes out like one that failed."""
    r = rig(NYX_START + POLL)
    await r.tick(NYX, index)
    off = await r.restart(settings=AlertsSettings())
    assert r.channel.messages == []
    off.clock.advance(24 * 3600)

    on = await off.restart(settings=AlertsSettings(enabled=True))
    for _ in range(3):
        await on.poll(NYX, index)
        on.clock.advance(3600)

    assert on.channel.titles() == [TITLE] and await on.keys() == [NYX_FIRST, NYX_RETRY]


async def test_startup_leaves_a_row_it_knows_no_set_for(rig):
    r = rig(NYX_END)
    await r.outbox.enqueue("alert", NYX_FIRST, ChannelKey.NEWS, {"cards": []})

    await r.service.startup()

    assert (await r.row(NYX_FIRST)).status == "pending"


async def test_the_message_id_is_stored_even_after_the_end_or_without_the_feed(rig, index):
    r = rig(NYX_END - 2 * HOUR)
    await r.poll(NYX, index)  # sent; the feed is unreadable until after the end
    r.at(NYX_END + POLL)

    await r.poll(None, index)

    assert (await r.sets.get(NYX_SET)).first_message_id == 1000


# --- Telling posts apart ---------------------------------------------------------------------


def split_nyx():
    """Nyx's four gifts as two sets that share a start: one of them ends a day later. No real
    feed has shown this (injected fault)."""
    one, *rest = alerts_in(NYX)
    return (replace(one, expiry=one.expiry + 24 * HOUR), *rest)


async def test_two_sets_that_share_a_start_are_told_apart_after_a_crash(rig, index):
    """No real feed has shown two sets sharing a start (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(split_nyx(), index)
    first, second = await r.keys()
    r.channel.messages.pop()  # the second one never reached the channel...
    async with r.db.transaction() as conn:  # ...and the process stopped during its send
        await conn.execute("UPDATE outbox SET status='sending' WHERE dedup_key = ?", (second,))

    await r.worker.reconcile_inflight()

    assert (await r.row(first)).status == "sent"
    assert (await r.row(second)).status == "pending"  # the first one's message is not taken for it
    await r.worker.drain_once()
    assert r.channel.titles() == [TITLE, "More from the Lotus"]


async def test_two_sets_that_share_an_end_are_told_apart(rig, index):
    """No real feed has shown two sets sharing an end (injected fault)."""
    one, *rest = alerts_in(NYX)
    r = rig(NYX_START + POLL)
    later = (replace(one, activation=one.activation + 24 * HOUR), *rest)
    await r.poll(later, index)
    r.at(NYX_START + 24 * HOUR)
    await r.poll(later, index)
    r.at(NYX_END - 24 * HOUR)
    await r.poll(later, index)

    cards = [card for _, (card,) in r.channel.messages]

    assert [c.title for c in cards] == [
        TITLE,
        "More from the Lotus",
        CALL_TITLE,
        "Last call for more from the Lotus",
    ]
    assert len({c.identity() for c in cards}) == 4


async def test_a_gift_and_an_untagged_alert_need_no_number(rig, index):
    """One of Nyx's gifts loses its tag. No real feed has shown a gift and an untagged alert
    sharing a run (injected fault)."""
    one, *rest = alerts_in(NYX)
    r = rig(NYX_START + POLL)

    await r.poll((replace(one, tag=None), *rest), index)

    assert set(r.channel.titles()) == {TITLE, "An alert worth your while"}


async def test_three_sets_that_share_a_start_get_three_numbers(rig, index):
    """No real feed has shown sets sharing a start (injected fault)."""
    a, b, c, d = alerts_in(NYX)
    alerts = (a, replace(b, expiry=b.expiry + HOUR), replace(c, expiry=c.expiry + 2 * HOUR), d)
    r = rig(NYX_START + POLL)

    await r.poll(alerts, index)

    assert r.channel.titles() == [TITLE, "More from the Lotus", "More from the Lotus (3)"]


async def test_sets_chained_by_a_start_and_an_end_still_differ(rig, index):
    """The second shares its start with the first and its end with the third. No real feed has
    shown sets sharing either (injected fault)."""
    a, b, c, _ = alerts_in(NYX)
    day = 24 * HOUR
    alerts = (a, replace(b, expiry=b.expiry + day))
    r = rig(NYX_START + POLL)
    await r.poll(alerts, index)
    r.at(NYX_START + day)
    alerts = (*alerts, replace(c, activation=c.activation + day, expiry=c.expiry + day))
    while r.clock.now() < NYX_END + day:
        await r.poll(alerts, index)
        r.clock.advance(7200)

    cards = [card for _, (card,) in r.channel.messages]

    assert len(cards) == 6  # three first posts, three last calls
    assert len({c.identity() for c in cards}) == 6


async def test_an_interrupted_call_is_not_taken_for_the_first_post(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    await r.tick(NYX, index)
    assert await r.outbox.mark_sending((await r.row(NYX_CALL)).id)

    await r.worker.reconcile_inflight()

    assert (await r.row(NYX_CALL)).status == "pending"


# --- Failures --------------------------------------------------------------------------------


async def test_one_failing_set_never_stops_the_others(rig, index, monkeypatch, caplog):
    r = rig(datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    real_enqueue = r.outbox.enqueue

    async def enqueue(kind, key, channel, payload):
        if LONG_SET in key:
            raise sqlite3.OperationalError("disk I/O error")
        return await real_enqueue(kind, key, channel, payload)

    monkeypatch.setattr(r.outbox, "enqueue", enqueue)
    with (
        caplog.at_level(logging.WARNING, "amir.alerts.service"),
        pytest.raises(sqlite3.OperationalError),  # the poll lists it
    ):
        await r.poll(TODAY, index)

    assert await r.keys() == [f"alert:{SHORT_SET}:first"]
    assert await r.sets.get(LONG_SET) is None  # nothing half done
    assert [rec.getMessage() for rec in caplog.records] == [
        f"alert set failed key={LONG_SET} error=OperationalError"
    ]

    monkeypatch.undo()
    await r.poll(TODAY, index)
    assert await r.keys() == [f"alert:{SHORT_SET}:first", f"alert:{LONG_SET}:first"]


DAMAGED = {
    "not json": "{",
    "not an object": "[]",
    "nothing in it": "{}",
    "no gifts": '{"tag": null, "nth": 0, "activation": "2026-11-16T19:00:00+00:00",'
    ' "expiry": "2026-11-30T19:00:00+00:00", "gifts": null}',
    "a gift that cannot be shown": '{"tag": null, "nth": 0,'
    ' "activation": "2026-11-16T19:00:00+00:00", "expiry": "2026-11-30T19:00:00+00:00",'
    ' "gifts": [{"place": 1, "mission": 2, "rewards": [3], "credits": "x"}]}',
    "times without a zone": '{"tag": null, "nth": 0, "activation": "2026-11-16T19:00:00",'
    ' "expiry": "2026-11-30T19:00:00", "gifts": []}',
}


@pytest.mark.parametrize("shown_json", DAMAGED.values(), ids=DAMAGED)
async def test_a_set_stored_with_text_he_cannot_read_never_stops_the_others(
    rig, index, caplog, shown_json
):
    """Both first posts failed; one set's text is damaged. The other is retried, the damaged one
    is logged once and skipped, and nothing raises."""
    r = rig(datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    r.channel.error = DOWN
    await r.poll(TODAY, index)
    await r.until_failed(f"alert:{LONG_SET}:first")
    r.channel.error = None
    await damage(r, LONG_SET, shown_json)

    with caplog.at_level(logging.WARNING, "amir.alerts.service"):
        for _ in range(4):
            await r.poll(TODAY, index)
            r.clock.advance(3600)
        await r.service.startup()

    assert f"alert:{SHORT_SET}:retry1" in await r.keys()
    assert f"alert:{LONG_SET}:retry1" not in await r.keys()
    (logged,) = [rec for rec in caplog.records if rec.name == "amir.alerts.service"]
    assert logged.levelno == logging.ERROR
    assert logged.getMessage().startswith(f"alert set skipped key={LONG_SET}: its stored text")

    r = await r.restart()
    r.at(LONG_END - 24 * HOUR)
    await r.poll(TODAY, index)
    await r.poll(None, index)
    assert f"alert:{LONG_SET}:call" not in await r.keys()


async def test_a_set_he_cannot_read_still_settles_at_its_end(rig, index):
    r = rig(NYX_END - 2 * HOUR)
    await r.tick(NYX, index)
    await damage(r, NYX_SET, "{")
    r.at(NYX_END - HOUR)

    r = await r.restart()
    assert (await r.row(NYX_FIRST)).last_error == TOO_LATE
    await r.poll(None, index)
    assert r.channel.messages == []


async def test_a_set_he_cannot_read_still_stores_its_message_id(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    await damage(r, NYX_SET, "{")

    await r.poll(NYX, index)

    assert (await r.sets.get(NYX_SET)).first_message_id == 1000


async def test_a_set_he_cannot_read_never_stops_a_new_one_that_shares_its_start(rig, index):
    """No real feed has shown two sets sharing a start (injected fault)."""
    r = rig(NYX_START + POLL)
    later, *rest = split_nyx()
    await r.poll(tuple(rest), index)
    await damage(r, NYX_SET, "{")

    await r.poll((later, *rest), index)

    assert len(r.channel.messages) == 2


async def test_a_failure_to_settle_never_stops_the_posts(rig, index, monkeypatch):
    r = rig(NYX_START + POLL)

    async def pending(kind):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.outbox, "pending", pending)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST]


async def test_a_call_that_cannot_be_queued_is_not_marked_done(rig, index, monkeypatch):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)

    async def enqueue(kind, key, channel, payload):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.outbox, "enqueue", enqueue)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(NYX, index)
    monkeypatch.undo()
    assert (await r.sets.get(NYX_SET)).call_done is False

    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST, NYX_CALL]


async def test_a_call_that_cannot_be_marked_done_is_not_queued_either(rig, index, monkeypatch):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)

    async def mark_call_done(key):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.sets, "mark_call_done", mark_call_done)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(NYX, index)
    monkeypatch.undo()
    assert await r.keys() == [NYX_FIRST]

    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST, NYX_CALL]


@pytest.mark.parametrize("set_key", [NYX_SET, LONG_SET, ":1738339200:1738598400"])
def test_a_retry_is_the_same_post_as_what_it_repeats(set_key):
    first, call = f"alert:{set_key}:first", f"alert:{set_key}:call"

    assert {post_of(first), post_of(f"alert:{set_key}:retry1")} == {first}
    assert {post_of(call), post_of(f"alert:{set_key}:callretry12")} == {call}
