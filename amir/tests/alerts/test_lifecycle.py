"""What becomes of a set after its first post: marked as over at its end, shown in full when it
grows, and looked for in the channel before anything is posted again. Real alerts and the real
outbox worker, as in test_service; nothing is invented but failures."""

import asyncio
import gzip
import json
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from amir import persona
from amir.config.settings import AlertsSettings
from amir.publishing import followup
from amir.publishing.cards import Card
from amir.publishing.gate import (
    ChannelKey,
    ChannelUnavailable,
    PermissionDenied,
    PublishError,
    TransientPublishError,
)
from amir.worldstate.official import parse_alerts

from .conftest import (
    CALL_ENDED_TITLE,
    CALL_TITLE,
    CAPTURED,
    DOWN,
    ENDED_TITLE,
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
    POLL,
    SECOND,
    SHORT_END,
    SHORT_SET,
    TITLE,
    TODAY,
    TOO_LATE,
    UNTAGGED,
    alerts_in,
    damage,
    poll_until,
)

SERVICE = "amir.alerts.service"
NOON = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)  # both of today's sets are live
GLYPH_START = datetime(2025, 1, 15, 19, 0, tzinfo=UTC)  # untagged, a month long
GLYPH_END = datetime(2025, 2, 15, 19, 0, tzinfo=UTC)


def nyx(n):
    """The first `n` of Nyx's four gifts."""
    return alerts_in(NYX)[:n]


def parsed(entries):
    alerts, skipped = parse_alerts(json.dumps({"Alerts": entries}).encode())
    assert skipped == ()
    return alerts


async def previewed_edits(r):
    """(message id, card) of every edit recorded as a preview, newest first."""
    return [
        (row["payload"]["message_id"], Card.from_dict(card))
        for row in await r.previews.recent(50)
        if row["action"] == "edit"
        for card in row["payload"]["cards"]
    ]


def messages(caplog, level):
    """What the service logged at `level`."""
    return [
        rec.getMessage() for rec in caplog.records if rec.name == SERVICE and rec.levelno == level
    ]


# --- The end of a set ------------------------------------------------------------------------


async def test_a_set_is_edited_ended_without_the_feed(rig, index, texts):
    r = rig(NOON)
    await r.poll(TODAY, index, texts)
    r.at(LONG_END)

    await r.poll(None, index)

    ((message_id, card),) = r.channel.edits
    assert message_id == 1000
    assert card.title == ENDED_TITLE
    assert card.description == (
        "The time for these ran out on <t:1796065200:F> (<t:1796065200:R>)."
        " I do hope you got to them.\n"
        "\n"
        "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)\n"
        "**2x Exilus Weapon Adapter**: Excavation, Valefor (Europa)\n"
        "\n"
        "10,000 credits came with each."
    )
    assert (await r.sets.get(LONG_SET)).ended_done is True
    assert [s.key for s in await r.sets.open()] == [SHORT_SET]
    assert r.channel.titles_now() == [ENDED_TITLE, TITLE]


async def test_nothing_is_edited_a_second_before_the_end(rig, index):
    r = rig(NOON)
    await r.poll(TODAY, index)
    r.at(LONG_END - SECOND)

    await r.poll(TODAY, index)

    assert r.channel.edits == [] and (await r.sets.get(LONG_SET)).ended_done is False


async def test_the_edit_happens_once(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END)

    for feed in (NYX, (), None):
        await r.poll(feed, index)
        r.clock.advance(300)
    r = await r.restart()
    await r.poll(None, index)

    assert [(message_id, card.title) for message_id, card in r.channel.edits] == [
        (1000, ENDED_TITLE)
    ]
    assert r.channel.edit_attempts == 1
    assert await r.keys() == [NYX_FIRST]


async def test_a_deleted_message_is_left_alone(rig, index, caplog):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    del r.channel.shown[1000]
    r.at(NYX_END)

    with caplog.at_level(logging.INFO, SERVICE):
        for _ in range(3):
            await r.poll(NYX, index)
            r.clock.advance(300)

    assert r.channel.edit_attempts == 1
    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).ended_done is True
    assert f"alert post is gone key={NYX_SET}; left alone" in messages(caplog, logging.INFO)


async def test_a_set_that_vanishes_early_is_left_with_its_post_and_edited_at_its_end(rig, index):
    """No real feed has shown a set vanish early (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_START + 48 * HOUR)
    while r.clock.now() < NYX_END:
        await r.poll((), index)
        assert r.channel.edits == []
        r.clock.advance(3600)

    await r.poll((), index)

    assert await r.keys() == [NYX_FIRST]  # no last call
    assert [card.title for _, card in r.channel.edits] == [ENDED_TITLE]


@pytest.mark.parametrize("days", [3, 30])
async def test_a_set_that_ended_while_he_was_off_is_edited_when_he_is_back(rig, index, days):
    """However late: giving up is only for an edit that fails."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END + days * 24 * HOUR)

    r = await r.restart()
    await r.poll((), index)

    assert [card.title for _, card in r.channel.edits] == [ENDED_TITLE]


async def test_nothing_is_edited_while_alerts_are_switched_off(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END)

    off = await r.restart(settings=AlertsSettings())
    await off.poll(NYX, index)
    assert r.channel.edits == []

    on = await off.restart(settings=r.settings)
    await on.poll(None, index)
    assert [card.title for _, card in r.channel.edits] == [ENDED_TITLE]


async def test_todays_real_end(rig, index, texts):
    """What the feed really did on 2026-11-30: four gifts, then two, then none."""
    r = rig(NOON)
    await r.poll(TODAY, index, texts)
    recorded = json.loads((CAPTURED / "official_alerts_ends_today.json").read_bytes())["copies"]
    seen = []
    for copy in recorded:
        feed = parsed(copy["Alerts"])
        r.at(datetime.fromtimestamp(copy["Time"], UTC))
        await r.poll(feed, index)
        seen.append((len(feed), [message_id for message_id, _ in r.channel.edits]))

    assert seen == [(4, []), (2, [1000]), (2, [1000]), (0, [1000, 1001])]
    assert [card.title for _, card in r.channel.edits] == [ENDED_TITLE, ENDED_TITLE]
    assert "V Prime (Venus)" in r.channel.edits[1][1].description
    assert await r.sets.open() == []


# --- An end that cannot be shown at once -----------------------------------------------------


@pytest.mark.parametrize("error", [DOWN, ConnectionResetError("reset"), TimeoutError()])
async def test_an_edit_that_fails_is_tried_again_once_a_tick_however_late(
    rig, index, caplog, error
):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END)
    r.channel.edit_error = error

    with caplog.at_level(logging.WARNING, SERVICE):
        for attempt in range(1, 60):
            await r.poll(None, index)
            assert r.channel.edit_attempts == attempt
            r.clock.advance(3600)
    assert (await r.sets.get(NYX_SET)).ended_done is False
    assert messages(caplog, logging.WARNING)[0] == (
        f"alert post not edited key={NYX_SET} error={type(error).__name__};"
        " trying again on the next tick"
    )
    r.channel.edit_error = None
    r = await r.restart()
    await r.poll(None, index)
    await r.poll(None, index)

    assert [card.title for _, card in r.channel.edits] == [ENDED_TITLE]
    assert r.channel.titles() == [TITLE]


async def hangs(*args, **kwargs):
    """Discord never answers."""
    await asyncio.Event().wait()


@pytest.mark.parametrize("stall", ["refuses for now", "never answers"])
async def test_an_edit_that_fails_never_keeps_another_set_waiting_long(
    rig, index, monkeypatch, stall
):
    """One wait a tick; then the set that stalled comes after the others."""
    r = rig(NOON)
    await r.poll(TODAY, index)
    r.at(SHORT_END)
    real_edit = r.channel.edit

    async def edit(channel, message_id, *, cards):
        if message_id == 1000 and stall == "never answers":
            await hangs()
        if message_id == 1000:
            raise TransientPublishError("503")
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    monkeypatch.setattr(followup, "DISCORD_DEADLINE", 0.01)
    async with asyncio.timeout(5):
        await r.poll(None, index)
        assert r.channel.edits == []
        await r.poll(None, index)

    assert [message_id for message_id, _ in r.channel.edits] == [1001]
    assert [s.key for s in await r.sets.open()] == [LONG_SET]


async def three_ended(r, index):
    """Three real sets posted (messages 1000 to 1002) and all ended while he was off: the
    month-long glyph and two weekends of January 2025."""
    for start in GLYPH_START, GLYPH_START + 48 * HOUR, GLYPH_START + 216 * HOUR:
        r.at(start + POLL)
        await r.poll(UNTAGGED, index)
        r.channel.edit_error = DOWN
    r.channel.edit_error = None
    assert [i for i, _ in r.channel.messages] == [1000, 1001, 1002]
    r.at(GLYPH_END + HOUR)
    return await r.restart()


PATIENT = AlertsSettings(enabled=True, edit_give_up_days=60)


@pytest.mark.parametrize("deadline", [0.01, None])
async def test_three_stuck_sets_cost_one_wait_a_tick(rig, index, monkeypatch, deadline):
    r = await three_ended(rig(GLYPH_START, settings=PATIENT), index)
    tried = []

    async def edit(channel, message_id, *, cards):
        tried.append(message_id)
        if deadline is None:
            raise DOWN
        await hangs()

    monkeypatch.setattr(r.channel, "edit", edit)
    if deadline is not None:
        monkeypatch.setattr(followup, "DISCORD_DEADLINE", deadline)
    async with asyncio.timeout(5):
        for ticks in range(1, 7):
            await r.poll(None, index)
            assert len(tried) == ticks

    # Each in its turn, so a set that recovers never waits behind one that does not.
    assert sorted(tried[:3]) == [1000, 1001, 1002] and tried[3:] == tried[:3]


async def test_the_wait_is_for_one_tick_only(rig, index):
    r = await three_ended(rig(GLYPH_START, settings=PATIENT), index)
    r.channel.edit_error = DOWN
    await r.poll(None, index)
    assert r.channel.edits == []
    r.channel.edit_error = None

    await r.poll(None, index)

    assert sorted(i for i, _ in r.channel.edits) == [1000, 1001, 1002]
    assert await r.sets.open() == []


@pytest.mark.parametrize("error,edits", [(DOWN, []), (PermissionDenied("403"), [1000])])
async def test_a_search_that_stalls_ends_the_ticks_edits_too(rig, index, error, edits):
    """A refusal is an answer, and costs no wait."""
    r = rig(NOON)
    r.channel.error = DOWN
    await r.poll(alerts_in(TODAY)[:2], index)
    await r.until_failed(f"alert:{LONG_SET}:first")
    r.channel.error = None
    r.at(NOON + 2 * HOUR)
    r.channel.lookup_error = DOWN
    await r.poll(TODAY, index)  # the second set is posted meanwhile
    assert r.channel.titles() == [TITLE]
    r.channel.lookup_error = error
    r.at(SHORT_END)
    r = await r.restart()

    await r.poll(None, index)

    assert r.channel.lookups == 2
    assert [i for i, _ in r.channel.edits] == edits


async def test_a_stalled_tick_still_queues_and_stores(rig, index):
    """Its first set cannot be edited. No real feed has shown a set growing (injected fault)."""
    adapter = alerts_in(TODAY)[0]
    r = rig(LONG_END - 70 * HOUR)
    await r.tick((adapter,), index)
    await r.worker.drain_once()
    r.channel.edit_error = DOWN
    r.at(LONG_END - 24 * HOUR)

    await r.tick(TODAY, index)

    assert r.channel.edit_attempts == 1
    long = await r.sets.get(LONG_SET)
    assert (long.first_message_id, long.edit_due, long.call_done) == (1000, True, True)
    assert await r.keys() == [
        f"alert:{LONG_SET}:first",
        f"alert:{SHORT_SET}:first",
        f"alert:{LONG_SET}:call",
    ]


async def test_a_growth_waits_too_once_a_tick_has_stalled(rig, index):
    """The first set's end stalls as the second one grows. No real feed has shown a set growing
    (injected fault)."""
    a, b, c, d = alerts_in(TODAY)
    r = rig(NOON)
    await r.poll((a, b, c), index)
    r.at(LONG_END)
    r.channel.edit_error = DOWN

    await r.poll((c, d), index)
    assert r.channel.edit_attempts == 1
    assert (await r.sets.get(SHORT_SET)).edit_due is True
    r.channel.edit_error = None
    await r.poll((c, d), index)

    assert [(i, card.title) for i, card in r.channel.edits] == [(1001, TITLE), (1000, ENDED_TITLE)]


async def test_late_posts_are_settled_before_anything_that_may_take_long(rig, index, monkeypatch):
    """The second set's post has exactly an hour left as the first one's end is edited."""
    r = rig(NOON)
    await r.poll(alerts_in(TODAY)[:2], index)
    r.at(SHORT_END - 2 * HOUR)
    await r.tick(TODAY, index)
    short_first = f"alert:{SHORT_SET}:first"
    real_edit, seen = r.channel.edit, []

    async def edit(channel, message_id, *, cards):
        seen.append((await r.row(short_first)).last_error)
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    r.at(LONG_END)

    await r.tick(None, index)

    assert seen == [TOO_LATE]


@pytest.mark.parametrize("failed_before", [False, True])
async def test_a_slow_edit_lets_no_post_out_late(rig, index, monkeypatch, failed_before):
    """Today's first set has grown, and editing it takes two minutes: the second set, which had
    just over an hour left when the tick began, has less when its turn comes. No real feed has
    shown a set growing (injected fault)."""
    adapter = alerts_in(TODAY)[0]
    short_first = f"alert:{SHORT_SET}:first"
    r = rig(NOON)
    await r.poll((adapter,), index)
    if failed_before:
        r.at(SHORT_END - 4 * HOUR)
        r.channel.error = DOWN
        await r.poll((adapter, *alerts_in(TODAY)[2:]), index)
        await r.until_failed(short_first)
        r.channel.error = None
    real_edit = r.channel.edit

    async def edit(channel, message_id, *, cards):
        r.clock.advance(120)
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    r.at(SHORT_END - HOUR - MINUTE)

    await r.poll(TODAY, index)

    assert [message_id for message_id, _ in r.channel.edits] == [1000]
    assert [key for key in await r.keys() if SHORT_SET in key] == [short_first]
    row = await r.row(short_first)
    assert row.status == "failed" and (row.last_error == TOO_LATE) is not failed_before
    assert r.channel.titles() == [TITLE]


@pytest.mark.parametrize("days", [7, 2])
async def test_an_edit_that_keeps_failing_is_given_up_days_after_the_end(rig, index, caplog, days):
    r = rig(NYX_START + POLL, settings=AlertsSettings(enabled=True, edit_give_up_days=days))
    await r.poll(NYX, index)
    r.at(NYX_END)
    r.channel.edit_error = DOWN

    with caplog.at_level(logging.INFO, SERVICE):
        for hours in range(0, days * 24, 12):
            r.at(NYX_END + hours * HOUR)
            await r.poll(None, index)
        r.at(NYX_END + days * 24 * HOUR - SECOND)
        await r.poll(None, index)
        assert (await r.sets.get(NYX_SET)).ended_done is False
        attempts = r.channel.edit_attempts
        r.clock.advance(1)
        for _ in range(3):
            await r.poll(None, index)
            r.clock.advance(3600)

    assert await r.sets.open() == [] and r.channel.edit_attempts == attempts + 1
    assert messages(caplog, logging.ERROR) == [
        f"alert post not marked as over key={NYX_SET}: giving up {days} days after its end"
    ]
    assert r.channel.titles_now() == [TITLE]


async def test_a_search_that_keeps_failing_at_the_end_is_given_up_too(rig, index, caplog):
    r = rig(NYX_END - 2 * HOUR)
    r.channel.error = DOWN
    await poll_until(r, NYX, NYX_END, index)
    r.channel.lookup_error = DOWN
    with caplog.at_level(logging.INFO, SERVICE):
        r.at(NYX_END + 7 * 24 * HOUR - SECOND)
        await r.poll(None, index)
        assert len(await r.sets.open()) == 1
        r.clock.advance(1)
        for _ in range(3):
            await r.poll(None, index)

    assert await r.sets.open() == [] and r.channel.lookups == 2
    assert messages(caplog, logging.ERROR) == [
        f"alert post not marked as over key={NYX_SET}: giving up 7 days after its end"
    ]


async def test_no_set_is_given_up_without_its_own_try(rig, index):
    """Off for a month; then Discord is down. The sets a stalled tick did not get to stay open."""
    r = await three_ended(rig(GLYPH_START), index)
    r.at(GLYPH_END + 30 * 24 * HOUR)
    r.channel.edit_error = DOWN

    for left in (2, 1, 0):
        await r.poll(None, index)
        assert len(await r.sets.open()) == left


@pytest.mark.parametrize(
    "error", [PermissionDenied("403"), ChannelUnavailable("gone"), PublishError("400")]
)
async def test_an_edit_that_is_refused_is_given_up(rig, index, caplog, error):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END)
    r.channel.edit_error = error

    with caplog.at_level(logging.WARNING, SERVICE):
        for _ in range(3):
            await r.poll(None, index)

    assert r.channel.edit_attempts == 1
    assert (await r.sets.get(NYX_SET)).ended_done is True
    assert messages(caplog, logging.ERROR) == [
        f"alert post not edited key={NYX_SET} error={type(error).__name__}; giving up"
    ]


async def test_an_edit_that_could_not_be_recorded_is_made_again(rig, index, monkeypatch):
    """The post is edited, then the database fails: the same edit again, and no other post."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END)

    async def mark_ended(key):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.sets, "mark_ended", mark_ended)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(None, index)
    monkeypatch.undo()
    for _ in range(3):
        await r.poll(None, index)

    assert [card.title for _, card in r.channel.edits] == [ENDED_TITLE, ENDED_TITLE]
    assert r.channel.titles() == [TITLE]


async def test_a_set_whose_post_never_went_out_just_closes(rig, index):
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.at(NYX_END)

    await r.poll(None, index)

    assert r.channel.edit_attempts == 0
    assert await r.sets.open() == []


async def test_a_set_whose_post_is_still_waiting_settles_it_and_closes(rig, index):
    r = rig(NYX_END - 2 * HOUR)
    await r.tick(NYX, index)  # queued; the outbox never has its turn
    r.at(NYX_END)

    await r.tick(None, index)

    assert (await r.row(NYX_FIRST)).last_error == TOO_LATE
    assert await r.sets.open() == []
    assert r.channel.messages == [] and r.channel.edit_attempts == 0


async def test_a_post_being_sent_as_its_set_ends_is_edited_once_it_is_known(rig, index):
    """Interrupted mid-send; what became of it is only known after a restart."""
    r = rig(NYX_START + POLL)
    await r.tick(NYX, index)
    assert await r.outbox.mark_sending((await r.row(NYX_FIRST)).id)
    await r.channel.send((await r.row(NYX_FIRST)).channel, cards=[await r.card(NYX_FIRST)])
    r.at(NYX_END)

    await r.poll(None, index)
    assert r.channel.edits == [] and (await r.sets.get(NYX_SET)).ended_done is False

    r = await r.restart()
    await r.poll(None, index)
    assert [(i, card.title) for i, card in r.channel.edits] == [(1000, ENDED_TITLE)]
    assert r.channel.titles() == [TITLE]


async def test_a_post_that_landed_in_its_last_hour_is_found_at_the_end(rig, index):
    """Every attempt was refused, yet one reached the channel, too late for a retry."""
    r = rig(NYX_END - 2 * HOUR)
    r.channel.error, r.channel.lands = DOWN, 1
    await poll_until(r, NYX, NYX_END, index)
    assert r.channel.lookups == 0
    r.channel.error = None
    r.channel.lookup_error = DOWN
    for _ in range(3):
        await r.poll(None, index)  # it cannot look yet
    assert (await r.sets.get(NYX_SET)).ended_done is False
    r.channel.lookup_error = None

    await r.poll(None, index)

    assert [(i, card.title) for i, card in r.channel.edits] == [(1000, ENDED_TITLE)]
    stored = await r.sets.get(NYX_SET)
    assert (stored.first_message_id, stored.ended_done) == (1000, True)
    assert r.channel.titles() == [TITLE]


async def test_a_lookup_that_is_refused_at_the_end_is_given_up(rig, index):
    r = rig(NYX_END - 2 * HOUR)
    r.channel.error = DOWN
    await poll_until(r, NYX, NYX_END, index)
    r.channel.lookup_error = PermissionDenied("403")

    for _ in range(3):
        await r.poll(None, index)

    assert r.channel.lookups == 1
    assert await r.sets.open() == [] and r.channel.edit_attempts == 0


async def test_a_message_without_an_id_cannot_be_edited(rig, index):
    """No real send has answered without an id (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.tick(NYX, index)
    await r.outbox.mark_sent((await r.row(NYX_FIRST)).id, None)
    r.at(NYX_END)

    await r.poll(None, index)

    assert r.channel.edits == [] and await r.sets.open() == []


# --- Publishing off --------------------------------------------------------------------------


async def test_with_publishing_off_the_end_is_only_a_preview(rig, index):
    r = rig(NYX_START + POLL, enabled=False)
    await r.poll(NYX, index)
    r.at(NYX_END)

    for _ in range(3):
        await r.poll(None, index)

    stored = await r.sets.get(NYX_SET)
    assert stored.ended_done is True and stored.first_message_id is None
    ((message_id, card),) = await previewed_edits(r)
    assert (message_id, card.title) == (0, ENDED_TITLE)
    assert r.channel.messages == [] and r.channel.edit_attempts == 0


async def test_a_posted_set_that_ends_with_publishing_off_is_only_previewed(rig, index):
    """And turning publishing on again replays nothing."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END)
    off = await r.restart(enabled=False)
    await off.poll(None, index)
    ((message_id, card),) = await previewed_edits(off)
    assert (message_id, card.title) == (1000, ENDED_TITLE)

    on = await off.restart(enabled=True)
    await on.poll(None, index)

    assert r.channel.edit_attempts == 0 and r.channel.titles_now() == [TITLE]


async def test_a_previewed_set_that_ends_with_publishing_on_has_nothing_to_edit(rig, index):
    r = rig(NYX_START + POLL, enabled=False)
    await r.poll(NYX, index)
    r.at(NYX_END)

    on = await r.restart(enabled=True)
    await on.poll(None, index)

    assert on.channel.edit_attempts == 0 and await on.sets.open() == []
    assert await previewed_edits(on) == []


async def test_a_failed_set_that_ends_with_publishing_off_just_closes(rig, index):
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.at(NYX_END)

    off = await r.restart(enabled=False)
    await off.poll(None, index)

    assert await off.sets.open() == []
    assert await previewed_edits(off) == []


# --- The last call of a set that has ended ---------------------------------------------------


async def called(r, index):
    """Nyx's four gifts, posted (message 1000) and called (1001), just before their end."""
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    await r.poll(NYX, index)
    assert r.channel.titles() == ([TITLE, CALL_TITLE] if r.enabled else [])
    r.at(NYX_END)
    return r


async def test_the_last_call_is_marked_as_over_too(rig, index):
    r = await called(rig(NYX_START + POLL), index)

    await r.poll(None, index)

    assert [message_id for message_id, _ in r.channel.edits] == [1000, 1001]
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]
    card = r.channel.edits[1][1]
    assert card.description == (
        "The time for these ran out on <t:1734670740:F> (<t:1734670740:R>).\n"
        "\n"
        "**Nyx Systems Blueprint**: Survival, Elara\n"
        "**Nyx Neuroptics Blueprint**: Sabotage, Stribog\n"
        "**Nyx Blueprint**: Extermination, M Prime\n"
        "**Nyx Chassis Blueprint**: Interception, Xini\n"
        "\n"
        "10,000 credits came with each."
    )
    stored = await r.sets.get(NYX_SET)
    assert (stored.call_message_id, stored.ended_done) == (1001, True)


async def test_the_last_call_is_marked_once_and_nothing_new_is_posted(rig, index):
    r = await called(rig(NYX_START + POLL), index)
    for feed in (NYX, (), None):
        await r.poll(feed, index)
        r.clock.advance(300)
    r = await r.restart()

    await r.poll(None, index)

    assert r.channel.edit_attempts == 2
    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_the_last_call_is_not_touched_before_the_end(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    await r.poll(NYX, index)
    r.at(NYX_END - SECOND)

    await r.poll(NYX, index)

    assert r.channel.edits == []
    assert (await r.sets.get(NYX_SET)).call_message_id == 1001


@pytest.mark.parametrize("error", [DOWN, ConnectionResetError("reset"), TimeoutError()])
async def test_a_call_that_cannot_be_marked_is_tried_again_and_the_first_post_is_not(
    rig, index, monkeypatch, error
):
    r = await called(rig(NYX_START + POLL), index)
    real_edit, tried = r.channel.edit, []

    async def edit(channel, message_id, *, cards):
        tried.append(message_id)
        if message_id == 1001 and len(tried) < 4:
            raise error
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    await r.poll(None, index)
    assert (tried, (await r.sets.get(NYX_SET)).ended_done) == ([1000, 1001], False)
    r = await r.restart()
    for _ in range(4):
        await r.poll(None, index)

    assert tried == [1000, 1001, 1001, 1001]
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]
    assert (await r.sets.get(NYX_SET)).ended_done is True


async def test_a_first_post_that_stalls_ends_the_ticks_work_for_the_call_too(rig, index):
    r = await called(rig(NYX_START + POLL), index)
    r.channel.edit_error = DOWN
    await r.poll(None, index)
    assert r.channel.edit_attempts == 1
    r.channel.edit_error = None

    await r.poll(None, index)

    assert [message_id for message_id, _ in r.channel.edits] == [1000, 1001]
    assert await r.sets.open() == []


async def test_a_call_that_stalls_keeps_no_other_set_waiting_long(rig, index, monkeypatch):
    """Today's first set has a call (its first post was seen days before), the second has none."""
    r = rig(NOON)
    await r.poll(TODAY, index)
    r.at(LONG_END - 24 * HOUR)
    await r.poll(TODAY, index)
    assert r.channel.titles() == [TITLE, TITLE, CALL_TITLE]
    r.at(SHORT_END)
    real_edit = r.channel.edit

    async def edit(channel, message_id, *, cards):
        if message_id == 1002:
            raise TransientPublishError("503")
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    await r.poll(None, index)
    await r.poll(None, index)

    assert [message_id for message_id, _ in r.channel.edits] == [1000, 1001]
    assert [s.key for s in await r.sets.open()] == [LONG_SET]


async def test_a_call_that_is_gone_is_left_alone(rig, index, caplog):
    r = await called(rig(NYX_START + POLL), index)
    del r.channel.shown[1001]

    with caplog.at_level(logging.INFO, SERVICE):
        for _ in range(3):
            await r.poll(None, index)

    assert r.channel.edit_attempts == 2 and r.channel.titles() == [TITLE, CALL_TITLE]
    assert (await r.sets.get(NYX_SET)).ended_done is True
    assert f"alert post is gone key={NYX_SET}; left alone" in messages(caplog, logging.INFO)


@pytest.mark.parametrize(
    "error", [PermissionDenied("403"), ChannelUnavailable("gone"), PublishError("400")]
)
async def test_a_refused_edit_of_the_call_is_given_up(rig, index, caplog, monkeypatch, error):
    r = await called(rig(NYX_START + POLL), index)
    real_edit, tried = r.channel.edit, []

    async def edit(channel, message_id, *, cards):
        tried.append(message_id)
        if message_id == 1001:
            raise error
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    with caplog.at_level(logging.WARNING, SERVICE):
        for _ in range(3):
            await r.poll(None, index)

    assert tried == [1000, 1001] and await r.sets.open() == []
    assert messages(caplog, logging.ERROR) == [
        f"alert post not edited key={NYX_SET} error={type(error).__name__}; giving up"
    ]


async def test_a_call_whose_edit_keeps_failing_is_given_up_too(rig, index, caplog, monkeypatch):
    r = await called(rig(NYX_START + POLL), index)
    real_edit, tried = r.channel.edit, []

    async def edit(channel, message_id, *, cards):
        tried.append(message_id)
        if message_id == 1001:
            raise DOWN
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    with caplog.at_level(logging.INFO, SERVICE):
        await r.poll(None, index)
        r.at(NYX_END + 7 * 24 * HOUR - SECOND)
        await r.poll(None, index)
        assert len(await r.sets.open()) == 1
        r.clock.advance(1)
        for _ in range(3):
            await r.poll(None, index)

    assert tried == [1000, 1001, 1001, 1001] and await r.sets.open() == []
    assert messages(caplog, logging.ERROR) == [
        f"alert post not marked as over key={NYX_SET}: giving up 7 days after its end"
    ]


async def test_a_first_post_that_is_given_up_does_not_cost_the_call_its_own_try(
    rig, index, monkeypatch
):
    r = await called(rig(NYX_START + POLL), index)
    r.at(NYX_END + 7 * 24 * HOUR)
    real_edit = r.channel.edit

    async def edit(channel, message_id, *, cards):
        if message_id == 1000:
            raise DOWN
        return await real_edit(channel, message_id, cards=cards)

    monkeypatch.setattr(r.channel, "edit", edit)
    await r.poll(None, index)
    assert r.channel.edits == [] and len(await r.sets.open()) == 1

    await r.poll(None, index)

    assert r.channel.titles_now() == [TITLE, CALL_ENDED_TITLE]
    assert await r.sets.open() == []


async def test_a_damaged_set_that_was_called_closes_without_an_edit(rig, index):
    r = await called(rig(NYX_START + POLL), index)
    await damage(r, NYX_SET, "{")

    await r.poll(None, index)

    assert r.channel.edit_attempts == 0 and await r.sets.open() == []


async def test_with_publishing_off_the_end_of_a_call_is_only_a_preview(rig, index):
    r = await called(rig(NYX_START + POLL, enabled=False), index)

    for _ in range(3):
        await r.poll(None, index)

    assert [(i, card.title) for i, card in reversed(await previewed_edits(r))] == [
        (0, ENDED_TITLE),
        (0, CALL_ENDED_TITLE),
    ]
    assert r.channel.messages == [] and r.channel.edit_attempts == 0


async def test_a_posted_call_that_ends_with_publishing_off_is_only_previewed(rig, index):
    """And turning publishing on again replays nothing."""
    r = await called(rig(NYX_START + POLL), index)
    off = await r.restart(enabled=False)
    await off.poll(None, index)
    assert [(i, card.title) for i, card in reversed(await previewed_edits(off))] == [
        (1000, ENDED_TITLE),
        (1001, CALL_ENDED_TITLE),
    ]

    on = await off.restart(enabled=True)
    await on.poll(None, index)

    assert r.channel.edit_attempts == 0 and r.channel.titles_now() == [TITLE, CALL_TITLE]


async def test_a_previewed_call_that_ends_with_publishing_on_has_nothing_to_edit(rig, index):
    r = await called(rig(NYX_START + POLL, enabled=False), index)

    on = await r.restart(enabled=True)
    await on.poll(None, index)

    assert on.channel.edit_attempts == 0 and await on.sets.open() == []


async def test_a_call_posted_after_a_previewed_first_post_is_marked_alone(rig, index):
    r = rig(NYX_START + POLL, enabled=False)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    on = await r.restart(enabled=True)
    await on.poll(NYX, index)
    on.at(NYX_END)

    await on.poll(None, index)

    assert on.channel.titles_now() == [CALL_ENDED_TITLE]
    assert await on.sets.open() == []


async def failed_call(r, index, *, lands):
    """Nyx's first post, and a last call that failed (landing all the same if `lands`)."""
    await r.poll(NYX, index)
    r.at(NYX_END - 2 * HOUR)
    r.channel.error, r.channel.lands = DOWN, int(lands)
    await r.poll(NYX, index)
    await r.until_failed(NYX_CALL)
    r.channel.error = None
    r.at(NYX_END)


async def test_a_call_that_landed_in_its_last_hour_is_found_at_the_end(rig, index):
    """By the card it was sent as."""
    r = rig(NYX_START + POLL)
    await failed_call(r, index, lands=True)

    for _ in range(3):
        await r.poll(None, index)

    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]
    assert r.channel.lookups == 1 and r.channel.edit_attempts == 2
    stored, row = await r.sets.get(NYX_SET), await r.row(NYX_CALL)
    assert (stored.first_message_id, stored.call_message_id) == (1000, 1001)
    assert (row.status, row.message_id) == ("sent", 1001)


@pytest.mark.parametrize("error", [None, PermissionDenied("403")])
async def test_a_call_that_never_went_out_just_closes(rig, index, error):
    r = rig(NYX_START + POLL)
    await failed_call(r, index, lands=False)
    r.channel.lookup_error = error

    for _ in range(3):
        await r.poll(None, index)

    assert r.channel.titles_now() == [ENDED_TITLE]
    assert r.channel.lookups == 1 and await r.sets.open() == []
    assert await r.keys() == [NYX_FIRST, NYX_CALL]


async def test_a_search_for_the_call_that_fails_at_the_end_is_made_again(rig, index):
    r = rig(NYX_START + POLL)
    await failed_call(r, index, lands=True)
    r.channel.lookup_error = DOWN
    await r.poll(None, index)
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_TITLE]
    r.channel.lookup_error = None

    await r.poll(None, index)

    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]
    assert r.channel.edit_attempts == 2 and await r.sets.open() == []


async def test_a_call_lost_and_then_posted_is_the_one_that_is_marked(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_CALL)
    r.channel.error = None
    await r.poll(NYX, index)
    assert await r.keys() == [NYX_FIRST, NYX_CALL, NYX_RECALL]
    r.at(NYX_END)

    await r.poll(None, index)

    assert [(i, card.title) for i, card in r.channel.edits] == [
        (1000, ENDED_TITLE),
        (1001, CALL_ENDED_TITLE),
    ]


async def test_a_call_being_sent_as_its_set_ends_is_marked_once_it_is_known(rig, index):
    """Killed as the call went out: the first post does not wait, and the call is found after the
    restart by the card it was sent as."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    await r.tick(NYX, index)
    row = await r.row(NYX_CALL)
    assert await r.outbox.mark_sending(row.id)
    await r.channel.send(ChannelKey.NEWS, cards=[await r.card(NYX_CALL)])
    r.at(NYX_END)
    await r.poll(None, index)
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_TITLE]
    assert len(await r.sets.open()) == 1

    r = await r.restart()
    await r.poll(None, index)

    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]
    assert r.channel.edit_attempts == 2 and await r.sets.open() == []
    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_a_call_still_waiting_as_its_set_ends_is_settled_and_the_set_closes(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    await r.tick(NYX, index)  # stopped before the outbox had its turn
    r.at(NYX_END)

    await r.tick(None, index)

    assert ((await r.row(NYX_CALL)).status, (await r.row(NYX_CALL)).last_error) == (
        "failed",
        TOO_LATE,
    )
    assert r.channel.titles_now() == [ENDED_TITLE] and await r.sets.open() == []


async def test_a_call_marked_as_over_shows_what_the_set_grew_to(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    r.at(NYX_END - 24 * HOUR)
    await r.poll(nyx(3), index)
    r.at(NYX_END - 12 * HOUR)
    await r.poll(NYX, index)
    assert "Nyx Chassis" not in r.channel.shown[1001][0].description
    r.at(NYX_END)

    await r.poll(None, index)

    assert "Nyx Chassis Blueprint" in r.channel.shown[1001][0].description
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]


async def test_marking_that_could_not_be_recorded_is_made_again(rig, index, monkeypatch):
    """The first post is edited, then the database fails: the same edit again, then the call's."""
    r = await called(rig(NYX_START + POLL), index)

    async def mark_first_over(key):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.sets, "mark_first_over", mark_first_over)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(None, index)
    monkeypatch.undo()

    await r.poll(None, index)

    assert [message_id for message_id, _ in r.channel.edits] == [1000, 1000, 1001]
    assert await r.sets.open() == []


# --- A set that grows ------------------------------------------------------------------------
# These polls hold back some of a real set's alerts, or list them again and again.


async def test_a_set_that_gains_a_gift_edits_the_first_post(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    assert "Xini" not in r.channel.messages[0][1][0].description
    r.clock.advance(300)

    await r.poll(NYX, index)
    for _ in range(3):  # an unchanged set never edits again
        r.clock.advance(300)
        await r.poll(NYX, index)
    r = await r.restart()
    await r.poll(NYX, index)

    ((message_id, card),) = r.channel.edits
    assert message_id == 1000
    posted = r.channel.messages[0][1][0]
    assert card.identity() == posted.identity() and card.color == posted.color
    assert card.description == (
        "The Lotus has left gifts for you. They keep until"
        " <t:1734670740:F> (<t:1734670740:R>).\n"
        "\n"
        "**Nyx Systems Blueprint**: Survival, Elara\n"
        "**Nyx Neuroptics Blueprint**: Sabotage, Stribog\n"
        "**Nyx Blueprint**: Extermination, M Prime\n"
        "**Nyx Chassis Blueprint**: Interception, Xini\n"
        "\n"
        "10,000 credits come with each."
    )
    stored = await r.sets.get(NYX_SET)
    assert stored.alert_ids == tuple(a.id for a in alerts_in(NYX))
    assert stored.edit_due is False
    assert await r.keys() == [NYX_FIRST]


async def test_one_gift_that_becomes_two_is_shown_as_several(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(1), index)
    assert "has left a gift for you" in r.channel.messages[0][1][0].description

    await r.poll(nyx(2), index)

    ((_, card),) = r.channel.edits
    assert "has left gifts for you" in card.description
    assert card.identity() == r.channel.messages[0][1][0].identity()


async def test_a_grown_set_is_shown_in_full_by_its_call_and_at_its_end(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    await r.poll(None, index)
    r.at(NYX_END)
    await r.poll(None, index)

    assert r.channel.titles() == [TITLE, CALL_TITLE]
    assert "Xini" in r.channel.messages[1][1][0].description
    assert "Xini" in r.channel.edits[-1][1].description


async def test_a_set_that_grows_before_its_post_is_out_is_stored_at_once(rig, index):
    """The post goes out with the list it was queued with, and is then put right. No real feed
    has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.tick(nyx(3), index)
    await r.tick(NYX, index)  # the outbox has still not had its turn

    stored = await r.sets.get(NYX_SET)
    assert len(stored.alert_ids) == len(stored.shown["gifts"]) == 4
    assert r.channel.edit_attempts == 0

    await r.worker.drain_once()
    r = await r.restart()
    for _ in range(3):
        await r.poll(None, index)  # the feed is down: what is stored is enough

    ((message_id, card),) = r.channel.edits
    assert message_id == 1000 and "Xini" in card.description
    assert r.channel.titles() == [TITLE]


async def test_a_set_that_grows_while_its_post_is_being_sent_is_edited_after(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.tick(nyx(3), index)
    row = await r.row(NYX_FIRST)
    assert await r.outbox.mark_sending(row.id)

    await r.tick(NYX, index)
    assert len((await r.sets.get(NYX_SET)).alert_ids) == 4
    assert r.channel.edit_attempts == 0

    sent = await r.channel.send(row.channel, cards=[await r.card(NYX_FIRST)])
    await r.outbox.mark_sent(row.id, sent.message_id)
    await r.poll(NYX, index)
    await r.poll(NYX, index)
    assert [i for i, _ in r.channel.edits] == [1000]


async def test_a_retry_shows_a_grown_set_in_full_and_needs_no_edit(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    r.channel.error = DOWN
    await r.poll(nyx(3), index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None

    for _ in range(4):
        await r.poll(NYX, index)
        r.clock.advance(300)

    assert await r.keys() == [NYX_FIRST, NYX_RETRY]
    assert "Xini" in r.channel.messages[0][1][0].description
    assert r.channel.edit_attempts == 0
    assert (await r.sets.get(NYX_SET)).edit_due is False


async def test_a_grown_set_whose_failed_post_had_landed_is_edited(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(nyx(3), index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None

    for _ in range(4):
        await r.poll(NYX, index)
        r.clock.advance(300)

    assert await r.keys() == [NYX_FIRST]
    ((message_id, card),) = r.channel.edits
    assert message_id == 1000 and "Xini" in card.description


async def test_a_growth_edit_that_fails_is_made_later_without_the_feed(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    r.channel.edit_error = DOWN
    await r.poll(NYX, index)
    assert r.channel.edit_attempts == 1 and (await r.sets.get(NYX_SET)).edit_due is True
    await r.poll(None, index)
    assert r.channel.edit_attempts == 2
    r.channel.edit_error = None

    r = await r.restart()
    for _ in range(3):
        await r.poll(None, index)

    ((_, card),) = r.channel.edits
    assert card.title == TITLE and "Xini" in card.description
    assert (await r.sets.get(NYX_SET)).edit_due is False


async def test_a_stuck_growth_edit_does_not_hold_up_the_failed_last_call(rig, index):
    """The growth edit stalls on every tick, and so ends the tick's Discord work; the call is
    looked for, and queued again, before it. No real feed has shown a set growing (injected
    fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    r.at(NYX_END - 24 * HOUR)
    r.channel.error = DOWN
    await r.poll(nyx(3), index)
    await r.until_failed(NYX_CALL)
    r.channel.error, r.channel.edit_error = None, DOWN

    for _ in range(3):
        await r.poll(NYX, index)
        r.clock.advance(300)

    assert r.channel.edit_attempts >= 1 and (await r.sets.get(NYX_SET)).edit_due is True
    assert await r.keys() == [NYX_FIRST, NYX_CALL, NYX_RECALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]
    assert r.channel.lookups == 1
    r.channel.edit_error = None
    await r.poll(NYX, index)

    ((message_id, card),) = r.channel.edits
    assert message_id == 1000 and "Xini" in card.description


async def test_a_growth_edit_still_owed_at_the_end_is_the_ended_edit(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    r.channel.edit_error = DOWN
    await r.poll(NYX, index)
    r.channel.edit_error = None
    r.at(NYX_END)

    for _ in range(3):
        await r.poll(None, index)

    ((_, card),) = r.channel.edits
    assert card.title == ENDED_TITLE and "Xini" in card.description


async def test_a_growth_edit_still_owed_is_made_for_a_set_gone_from_the_feed(rig, index):
    """No real feed has shown a set growing, or vanish early (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    r.channel.edit_error = DOWN
    await r.poll(NYX, index)
    r.channel.edit_error = None

    await r.poll((), index)

    assert [card.title for _, card in r.channel.edits] == [TITLE]


async def test_a_deleted_post_is_left_alone_when_its_set_grows(rig, index, caplog):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    del r.channel.shown[1000]

    with caplog.at_level(logging.INFO, SERVICE):
        for _ in range(3):
            await r.poll(NYX, index)

    assert r.channel.edit_attempts == 1 and r.channel.titles() == [TITLE]
    stored = await r.sets.get(NYX_SET)
    assert len(stored.alert_ids) == 4 and stored.edit_due is False
    assert f"alert post is gone key={NYX_SET}; left alone" in messages(caplog, logging.INFO)


async def test_a_set_that_loses_a_gift_keeps_its_post(rig, index):
    """A poll that lists fewer (an entry that could not be read, say) changes nothing, and
    neither does the entry's return. No real feed has shown a set shrink (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    for feed in (nyx(3), NYX, nyx(1), NYX):
        r.clock.advance(300)
        await r.poll(feed, index)

    assert r.channel.edit_attempts == 0
    assert len((await r.sets.get(NYX_SET)).alert_ids) == 4


async def test_a_set_that_swaps_a_gift_shows_what_the_feed_lists(rig, index):
    """No real feed has shown a set change (injected fault)."""
    a, b, c, d = alerts_in(NYX)
    r = rig(NYX_START + POLL)
    await r.poll((a, b), index)

    await r.poll((a, c), index)

    ((_, card),) = r.channel.edits
    assert "Nyx Systems Blueprint" in card.description
    assert "Nyx Blueprint" in card.description and "Neuroptics" not in card.description
    assert (await r.sets.get(NYX_SET)).alert_ids == (a.id, c.id)


async def test_a_growth_keeps_the_names_known_before(rig, index, texts):
    """The community feed is down when the set grows: no known place loses its planet. No real
    feed has shown a set growing (injected fault)."""
    r = rig(NOON)
    adapter, weapon = alerts_in(TODAY)[:2]
    await r.poll((adapter,), index, texts)

    await r.poll((weapon, adapter), index, None)  # the community feed is down

    ((_, card),) = r.channel.edits
    new, known = card.description.split("\n")[2:4]
    assert "Excavation" in new and "(Europa)" not in new
    assert known == "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)"
    stored = await r.sets.get(LONG_SET)
    assert stored.alert_ids == (weapon.id, adapter.id)
    assert stored.shown["gifts"][1]["place"] == "Cinxia (Ceres)"


async def test_a_growth_takes_the_better_names_known_now(rig, index, texts):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NOON)
    adapter, weapon = alerts_in(TODAY)[:2]
    await r.poll((adapter,), index, None)  # the community feed is down

    await r.poll((adapter, weapon), index, texts)

    ((_, card),) = r.channel.edits
    assert "Cinxia (Ceres)" in card.description and "Valefor (Europa)" in card.description


async def test_a_grown_set_keeps_its_number(rig, index):
    """Two sets that share a start; the second one grows. No real feed has shown either
    (injected fault)."""
    a, b, c, d = alerts_in(NYX)
    later = [replace(x, expiry=x.expiry + 24 * HOUR) for x in (c, d)]
    r = rig(NYX_START + POLL)
    await r.poll((a, b, later[0]), index)
    assert r.channel.titles() == [TITLE, "More from the Lotus"]

    await r.poll((a, b, *later), index)

    ((message_id, card),) = r.channel.edits
    assert (message_id, card.title) == (1001, "More from the Lotus")


async def test_with_publishing_off_a_growth_is_only_a_preview(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL, enabled=False)
    await r.poll(nyx(3), index)
    for _ in range(3):
        await r.poll(NYX, index)

    ((message_id, card),) = await previewed_edits(r)
    assert (message_id, card.title) == (0, TITLE) and "Xini" in card.description
    assert r.channel.edit_attempts == 0
    assert (await r.sets.get(NYX_SET)).edit_due is False


async def test_a_posted_set_that_grows_with_publishing_off_is_only_previewed(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    off = await r.restart(enabled=False)
    await off.poll(NYX, index)
    assert [i for i, _ in await previewed_edits(off)] == [1000]

    on = await off.restart(enabled=True)
    await on.poll(NYX, index)
    assert r.channel.edit_attempts == 0


async def test_a_previewed_set_that_grows_with_publishing_on_has_nothing_to_edit(rig, index):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL, enabled=False)
    await r.poll(nyx(3), index)
    on = await r.restart(enabled=True)

    await on.poll(NYX, index)

    assert on.channel.edit_attempts == 0
    assert await previewed_edits(on) == []
    assert (await on.sets.get(NYX_SET)).edit_due is False


async def test_a_growth_that_cannot_be_stored_is_neither_shown_nor_lost(rig, index, monkeypatch):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)

    async def grow(key, *, shown, alert_ids):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.sets, "grow", grow)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(NYX, index)
    monkeypatch.undo()
    assert r.channel.edit_attempts == 0

    await r.poll(NYX, index)
    assert len(r.channel.edits) == 1


# --- Damaged rows ----------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["{", "5", "{}", "[]", '["only one"]', "null"])
async def test_damaged_ids_are_logged_once_and_stop_nothing_else(rig, index, caplog, value):
    r = rig(NOON)
    await r.poll(TODAY, index)
    await damage(r, LONG_SET, value, "alert_ids")

    with caplog.at_level(logging.WARNING, SERVICE):
        for _ in range(3):
            await r.poll(TODAY, index)
        r.at(LONG_END - 24 * HOUR)
        await r.poll(TODAY, index)
        r.at(LONG_END)
        await r.poll(None, index)

    (logged,) = messages(caplog, logging.ERROR)
    assert logged.startswith(f"alert set skipped key={LONG_SET}: its stored")
    assert f"alert:{LONG_SET}:call" in await r.keys()
    assert [(i, card.title) for i, card in r.channel.edits] == [
        (1000, ENDED_TITLE),
        (1002, CALL_ENDED_TITLE),
    ]


async def test_a_damaged_set_that_grows_is_skipped(rig, index, caplog):
    """No real feed has shown a set growing (injected fault)."""
    r = rig(NYX_START + POLL)
    await r.poll(nyx(3), index)
    await damage(r, NYX_SET, "{")

    with caplog.at_level(logging.WARNING, SERVICE):
        for _ in range(3):
            await r.poll(NYX, index)

    assert len(messages(caplog, logging.ERROR)) == 1 == len(caplog.records)
    assert r.channel.edit_attempts == 0
    assert (await r.sets.get(NYX_SET)).shown_json == "{"


@pytest.mark.parametrize("ids", ["{", None])
async def test_a_damaged_set_closes_at_its_end_and_never_stops_another(rig, index, caplog, ids):
    r = rig(NOON)
    await r.poll(TODAY, index)
    await r.poll(TODAY, index)
    await damage(r, LONG_SET, '{"tag": null}')
    if ids is not None:
        await damage(r, LONG_SET, ids, "alert_ids")
    r.at(SHORT_END)

    with caplog.at_level(logging.WARNING, SERVICE):
        for _ in range(3):
            await r.poll(None, index)

    assert [message_id for message_id, _ in r.channel.edits] == [1001]
    assert await r.sets.open() == []
    assert len(messages(caplog, logging.ERROR)) == 1


async def test_a_damaged_set_whose_post_failed_closes_without_a_look(rig, index):
    r = rig(NYX_END - 2 * HOUR)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.lookup_error = DOWN
    await damage(r, NYX_SET, "{")
    r.at(NYX_END)

    await r.poll(None, index)

    assert await r.sets.open() == [] and r.channel.lookups == 0


# --- Looking in the channel before posting again ---------------------------------------------


async def test_a_failed_post_found_in_the_channel_is_not_posted_again(rig, index, caplog):
    """Every attempt failed, yet one had reached the channel."""
    r = rig(NYX_START + POLL)
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    failed = await r.row(NYX_FIRST)
    r.channel.error = None

    with caplog.at_level(logging.INFO, SERVICE):
        await r.poll(NYX, index)

    row = await r.row(NYX_FIRST)
    assert (row.status, row.message_id) == ("sent", 1000)
    assert row.updated_at == failed.updated_at  # it landed by its last attempt, not now
    assert (await r.sets.get(NYX_SET)).first_message_id == 1000
    assert f"alert post found in the channel key={NYX_FIRST}" in " ".join(
        messages(caplog, logging.INFO)
    )

    await poll_until(r, NYX, NYX_END - 23 * HOUR, index)
    r.at(NYX_END)
    await r.poll(None, index)
    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]


@pytest.mark.parametrize(
    "others,limit,posts", [(60, 200, 1), (199, 200, 1), (60, 61, 1), (60, 60, 2)]
)
async def test_a_landed_post_is_found_behind_other_messages(rig, index, others, limit, posts):
    """As far back as the setting says; the other messages are Nyx's card with other times, which
    stand for any post in the channel (injected fault)."""
    r = rig(NYX_START + POLL, settings=AlertsSettings(enabled=True, search_limit=limit))
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    card = await r.card(NYX_FIRST)
    for n in range(others):
        other = replace(card, timestamp=card.timestamp - (n + 1) * HOUR)
        await r.channel.send(ChannelKey.NEWS, cards=[other])

    await r.poll(NYX, index)

    out = [c for _, (c,) in r.channel.messages if c.identity() == card.identity()]
    assert len(out) == posts
    assert (await r.row(NYX_FIRST)).status == ("sent" if posts == 1 else "failed")


@pytest.mark.parametrize("error", [DOWN, ConnectionResetError(), PermissionDenied("403")])
@pytest.mark.parametrize("landed", [False, True])
async def test_a_lookup_that_fails_waits_for_the_next_tick(rig, index, caplog, error, landed):
    r = rig(NYX_START + POLL)
    r.channel.error, r.channel.lands = DOWN, int(landed)
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error, r.channel.lookup_error = None, error

    with caplog.at_level(logging.WARNING, SERVICE):
        for lookups in range(1, 7):
            await r.poll(NYX, index)
            assert r.channel.lookups == lookups
            r.clock.advance(300)
    assert await r.keys() == [NYX_FIRST]
    assert messages(caplog, logging.WARNING)[0] == (
        f"alert post not looked up key={NYX_FIRST} error={type(error).__name__};"
        " trying again on the next tick"
    )

    r.channel.lookup_error = None
    for _ in range(3):
        await r.poll(NYX, index)
    assert await r.keys() == ([NYX_FIRST] if landed else [NYX_FIRST, NYX_RETRY])
    assert r.channel.titles() == [TITLE]


async def test_a_lookup_that_never_answers_never_keeps_another_set_waiting_long(
    rig, index, monkeypatch
):
    r = rig(NOON)
    r.channel.error = DOWN
    await r.poll(TODAY, index)
    await r.until_failed(f"alert:{SHORT_SET}:first")
    r.channel.error = None
    real = r.channel.find_recent

    async def find_recent(channel, identities, limit=50):
        if any("2026-11-16" in stamp for _, _, stamp in identities):
            await hangs()
        return await real(channel, identities, limit)

    monkeypatch.setattr(r.channel, "find_recent", find_recent)
    monkeypatch.setattr(followup, "DISCORD_DEADLINE", 0.01)
    async with asyncio.timeout(5):
        await r.poll(TODAY, index)
        assert r.channel.lookups == 0  # the second set's search did not even start
        await r.poll(TODAY, index)

    assert f"alert:{SHORT_SET}:retry1" in await r.keys()
    assert f"alert:{LONG_SET}:retry1" not in await r.keys()


async def test_nothing_is_looked_up_that_is_not_about_to_be_posted_again(rig, index):
    r = rig(NYX_START + POLL)
    for _ in range(3):
        await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    for _ in range(3):
        await r.poll(NYX, index)
    r.at(NYX_END)
    await r.poll(NYX, index)

    assert r.channel.lookups == 0


async def test_a_failed_post_is_only_looked_up_when_its_retry_is_due(rig, index):
    start = NYX_START + POLL
    r = rig(start, settings=AlertsSettings(enabled=True, requeue_hours=3))
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)

    r.at(start + 3 * HOUR - SECOND)
    await r.poll(NYX, index)
    assert r.channel.lookups == 0

    r.clock.advance(1)
    await r.poll(NYX, index)
    assert r.channel.lookups == 1 and NYX_RETRY in await r.keys()


async def test_it_looks_for_the_post_it_sent_whatever_it_would_be_called_now(
    rig, index, monkeypatch
):
    """A release between the two that words the title anew."""
    r = rig(NYX_START + POLL)
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    monkeypatch.setattr(persona, "alert_title", lambda tag, nth: "Worded anew")

    for _ in range(3):
        await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST]
    assert r.channel.titles() == [TITLE]


async def test_a_post_found_before_the_last_day_still_gets_its_call(rig, index):
    """It landed four hours before the last day; Discord then refused everything until an hour
    into it. What went out is only known afterwards, and people saw it, so the call is due."""
    r = rig(NYX_END - 28 * HOUR)
    r.channel.all_raise(DOWN)
    r.channel.lands = 1
    await poll_until(r, NYX, NYX_END - 23 * HOUR, index)
    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).call_done is False  # not decided while nobody can look
    r.channel.all_raise(None)

    await poll_until(r, NYX, NYX_END + HOUR, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]


async def test_the_call_waits_for_a_look_even_if_no_retry_is_due(rig, index):
    """A retry is due only hours later, so the call's own time brings the look."""
    r = rig(NYX_END - 28 * HOUR, settings=AlertsSettings(enabled=True, requeue_hours=12))
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    r.at(NYX_END - 24 * HOUR)

    await r.poll(NYX, index)

    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_a_post_not_found_as_the_last_day_begins_stands_in_for_the_call(rig, index):
    r = rig(NYX_END - 28 * HOUR)
    r.channel.all_raise(DOWN)
    await poll_until(r, NYX, NYX_END - 23 * HOUR, index)
    assert (await r.sets.get(NYX_SET)).call_done is False
    r.channel.all_raise(None)

    await poll_until(r, NYX, NYX_END + HOUR, index)

    assert await r.keys() == [NYX_FIRST, NYX_RETRY]
    assert r.channel.titles() == [TITLE]
    assert (await r.sets.get(NYX_SET)).call_done is True


async def test_a_failed_call_found_in_the_channel_is_not_posted_again(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_CALL)
    r.channel.error = None

    await poll_until(r, NYX, NYX_END + HOUR, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    row = await r.row(NYX_CALL)
    assert (row.status, row.message_id) == ("sent", 1001)
    assert (await r.sets.get(NYX_SET)).first_message_id == 1000
    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_a_call_that_cannot_be_looked_up_waits(rig, index):
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_CALL)
    r.channel.error, r.channel.lookup_error = None, DOWN
    for _ in range(4):
        await r.poll(NYX, index)
        r.clock.advance(3600)
    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    r.channel.lookup_error = None

    await r.poll(NYX, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_a_call_lost_twice_is_looked_for_each_time(rig, index):
    """Its first queueing fails altogether; the second fails too, but lands."""
    r = rig(NYX_START + POLL)
    await r.poll(NYX, index)
    r.at(NYX_END - 24 * HOUR)
    r.channel.error = DOWN
    await r.poll(NYX, index)
    await r.until_failed(NYX_CALL)
    r.channel.lands = 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_RECALL)
    r.channel.error = None

    await poll_until(r, NYX, NYX_END + HOUR, index)

    assert await r.keys() == [NYX_FIRST, NYX_CALL, NYX_RECALL]
    assert r.channel.titles() == [TITLE, CALL_TITLE]


async def test_with_publishing_off_nobody_can_look_so_nothing_is_queued_again(rig, index):
    """Or a post that had landed would be out twice if publishing came back at that moment."""
    r = rig(NYX_START + POLL)
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None
    off = await r.restart(enabled=False)
    await off.tick(NYX, index)  # killed before the outbox had its turn
    assert await off.keys() == [NYX_FIRST]

    on = await off.restart(enabled=True)
    await poll_until(on, NYX, on.clock.now() + 2 * HOUR, index)

    assert r.channel.titles() == [TITLE]
    assert (await on.row(NYX_FIRST)).status == "sent"


async def test_a_found_post_that_cannot_be_stored_is_found_again(rig, index, monkeypatch):
    """The row and the set's message id are stored together or not at all."""
    r = rig(NYX_START + POLL)
    r.channel.error, r.channel.lands = DOWN, 1
    await r.poll(NYX, index)
    await r.until_failed(NYX_FIRST)
    r.channel.error = None

    async def save_first_message(key, message_id):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.sets, "save_first_message", save_first_message)
    with pytest.raises(sqlite3.OperationalError):
        await r.poll(NYX, index)
    monkeypatch.undo()
    assert (await r.row(NYX_FIRST)).status == "failed"

    await r.poll(NYX, index)
    assert (await r.row(NYX_FIRST)).status == "sent"
    assert r.channel.titles() == [TITLE]


# --- The whole life of a set -----------------------------------------------------------------


@pytest.mark.parametrize("hours", [0.5, 2.5])
@pytest.mark.parametrize("outage", ["error", "lookup_error", "edit_error", "everything"])
async def test_one_post_one_call_and_one_end_whatever_fails(rig, index, outage, hours):
    """Each kind of failure, around everything that is due."""
    r = rig(NYX_START)
    moments = (NYX_START, NYX_END - 24 * HOUR, NYX_END)
    while (now := r.clock.now()) < NYX_END + 6 * HOUR:
        near = min(abs(now - moment) for moment in moments)
        error = DOWN if near <= hours * HOUR else None
        if outage == "everything":
            r.channel.all_raise(error)
        else:
            setattr(r.channel, outage, error)
        await r.poll(NYX if now < NYX_END else (), index)
        r.clock.advance(300 if near < 4 * HOUR else 1800)

    assert r.channel.titles() == [TITLE, CALL_TITLE]
    assert r.channel.titles_now() == [ENDED_TITLE, CALL_ENDED_TITLE]
    assert [message_id for message_id, _ in r.channel.edits] == [1000, 1001]


# --- Names: never a code where a name goes --------------------------


async def test_a_set_the_community_feed_has_not_listed_yet_waits_for_it(rig, index, texts):
    """The community feed is up but does not list the long set's alerts yet, as for a minute or
    two after any new alert, and the item list does not know their rewards: the long set waits,
    the short set (named) is posted. Once the community feed lists them, the long set is too."""
    r = rig(NOON)
    adapter, weapon = alerts_in(TODAY)[:2]
    early = {k: v for k, v in texts.items() if k not in (adapter.id, weapon.id)}
    await r.poll(TODAY, index, early)
    assert await r.keys() == [f"alert:{SHORT_SET}:first"]
    assert await r.sets.get(LONG_SET) is None

    r.clock.advance(120)
    await r.poll(TODAY, index, texts)
    assert await r.keys() == [f"alert:{SHORT_SET}:first", f"alert:{LONG_SET}:first"]
    long_card = r.channel.messages[1][1][0].description
    assert "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)" in long_card


async def test_a_gift_the_community_feed_cannot_name_yet_is_added_once_named(rig, index, texts):
    r = rig(NOON)
    adapter, weapon = alerts_in(TODAY)[:2]
    await r.poll((adapter,), index, texts)
    early = {k: v for k, v in texts.items() if k != weapon.id}
    await r.poll((adapter, weapon), index, early)
    assert r.channel.edits == []  # the weapon adapter waits for its name
    assert (await r.sets.get(LONG_SET)).alert_ids == (adapter.id,)

    await r.poll((adapter, weapon), index, texts)
    ((_, card),) = r.channel.edits
    assert "Exilus Weapon Adapter" in card.description


async def test_a_set_never_named_in_time_is_not_posted_and_says_so_once(rig, index, texts, caplog):
    r = rig(SHORT_END - 2 * HOUR)
    capture = alerts_in(TODAY)[3]  # the short set's weapon adapter: no list names it
    early = {k: v for k, v in texts.items() if k != capture.id}
    with caplog.at_level(logging.INFO, logger=SERVICE):
        await r.poll(TODAY, index, early)
        r.clock.advance(1.5 * 3600)  # into its last hour
        await r.poll(TODAY, index, early)
        await r.poll(TODAY, index, texts)  # named, but too late to post
    assert f"alert:{SHORT_SET}:first" not in await r.keys()
    assert sum("never named" in m for m in caplog.messages) == 1
    assert sum("waits for names" in m and SHORT_SET in m for m in caplog.messages) == 1


async def test_a_gift_of_taus_named_by_the_official_export(rig, index, texts):
    """A real Tau resource on a real Tau node, in today's long set (injected in the place of its
    reward and node): the community feed is up but names neither, so the set waits; once the
    export's names (the real English export of 2026-12-11) fill the gaps, it posts."""
    from amir.baro.names import ItemNameIndex
    from amir.worldstate.export import parse_export_names
    from amir.worldstate.wfcd import parse_item_names

    export_dir = Path(__file__).parents[1] / "fixtures" / "captured" / "2026-12-11" / "export"
    export = {}
    for name in ("ExportResources", "ExportRegions"):
        export |= parse_export_names(
            gzip.decompress((export_dir / f"{name}_en.json.gz").read_bytes())
        )
    lashali = "/Lotus/Types/Gameplay/TauPerita/Resources/TauPeritaResourceUncommon"
    adapter, weapon = alerts_in(TODAY)[:2]
    tau = replace(
        adapter, node="TauNode156", rewards=(replace(adapter.rewards[0], item_type=lashali),)
    )
    seen = {k: v for k, v in texts.items() if k not in (adapter.id, weapon.id)}
    r = rig(NOON)
    await r.poll((tau, weapon), index, seen)
    assert await r.keys() == []

    names = parse_item_names((CAPTURED / "items_alert_names.json").read_bytes())
    await r.poll((tau, weapon), ItemNameIndex(names, export), seen | {weapon.id: texts[weapon.id]})
    assert await r.keys() == [f"alert:{LONG_SET}:first"]
    assert "**Distilled Lashali**: Interception, Basalt" in r.channel.messages[0][1][0].description


async def test_the_caliban_gifts_are_named_as_the_game_names_them(rig, index):
    """2026-12-11: the Lotus's Caliban set. The community feed only split the codes into words
    ("Sentient Systems Component": Caliban is Sentient inside the game), which is no name, so the
    set waits; the official export names the parts and its recipes the blueprint."""
    from amir.baro.names import ItemNameIndex
    from amir.worldstate.export import parse_export_names, parse_export_recipes, with_blueprints
    from amir.worldstate.wfcd import parse_alert_texts, parse_item_names

    day = Path(__file__).parents[1] / "fixtures" / "captured" / "2026-12-11"
    alerts = parse_alerts((day / "official_worldstate_caliban.json").read_bytes()).alerts
    texts = parse_alert_texts((day / "wfcd_pc_caliban.json").read_bytes())

    def unpack(name: str) -> bytes:
        return gzip.decompress((day / "export" / f"{name}_en.json.gz").read_bytes())

    export = parse_export_names(unpack("ExportWarframes")) | parse_export_names(
        unpack("ExportResources")
    )
    export = with_blueprints(export, parse_export_recipes(unpack("ExportRecipes")))
    community = parse_item_names(
        (CAPTURED.parent / "2026-10-24" / "wfcd_items_names.json").read_bytes()
    )
    start = min(a.activation for a in alerts)

    r = rig(start + MINUTE)
    await r.poll(alerts, ItemNameIndex(community), texts)
    assert await r.keys() == []  # "Sentient ... Component" is the code, not a name

    await r.poll(alerts, ItemNameIndex(community, export), texts)
    ((_, (card,)),) = r.channel.messages
    for line in (
        "**Caliban Systems**: Defense, Cambria (Earth)",
        "**Caliban Chassis**: Extermination, E Prime (Earth)",
        "**Caliban Neuroptics**: Interception, Gaia (Earth)",
        "**Caliban Blueprint**: Sabotage, Cervantes (Earth)",
    ):
        assert line in card.description
    assert "Sentient" not in card.description


# --- Mission types no list names: never a wait ----------------------


def convoy(alert, texts):
    """Today's adapter alert on Tau's new mission, MT_CONVOY_DEFENSE (injected), with the community
    feed's text for it as it showed that code on 2026-12-11: "Convoy_defense", no name."""
    from amir.worldstate.wfcd import AlertText

    moved = replace(alert, mission_type="MT_CONVOY_DEFENSE")
    said = texts[alert.id]
    return moved, {alert.id: AlertText(said.place, "Convoy_defense", said.rewards)}


async def test_a_mission_type_nobody_names_posts_without_it_and_says_so_once(rig, index, texts):
    from amir.alerts import names

    names.set_mission_names({})
    adapter = alerts_in(TODAY)[0]
    moved, said = convoy(adapter, texts)
    told: list[str] = []

    async def dm(text: str) -> bool:
        told.append(text)
        return True

    r = rig(NOON)
    r.service._notify = dm
    await r.poll((moved,), index, said)
    await r.poll((moved,), index, said)
    ((_, (card,)),) = r.channel.messages
    assert "**Exilus Warframe Adapter**: Cinxia (Ceres)" in card.description  # no mission, no wait
    assert "Convoy" not in card.description
    (dm_text,) = told
    assert "MT_CONVOY_DEFENSE" in dm_text


async def test_a_mission_type_from_the_patch_notes_is_named(rig, index, texts):
    from amir.alerts import names

    names.set_mission_names({"MT_CONVOY_DEFENSE": "Convoy"})  # Update 45's notes: Basalt (Convoy)
    try:
        moved, said = convoy(alerts_in(TODAY)[0], texts)
        r = rig(NOON)
        await r.poll((moved,), index, said)
        ((_, (card,)),) = r.channel.messages
        assert "**Exilus Warframe Adapter**: Convoy, Cinxia (Ceres)" in card.description
    finally:
        names.set_mission_names({})


def test_the_example_names_convoy():
    import tomllib

    from amir.config.settings import WorldStateSettings

    example = Path(__file__).resolve().parents[2] / "config" / "amir.example.toml"
    ws = WorldStateSettings.model_validate(tomllib.loads(example.read_text())["worldstate"])
    assert ws.mission_names == {"MT_CONVOY_DEFENSE": "Convoy"} == WorldStateSettings().mission_names
