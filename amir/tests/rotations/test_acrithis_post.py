"""Acrithis's field in the weekly post: the real week of 2026-11-30, the real page's report, and
faults injected around them (every other report here is, dates moved to another week included). The
outbox, the database and the service are real; Discord is faked."""

import logging
from dataclasses import replace

import pytest

from amir.config.settings import RotationsSettings
from amir.publishing.gate import PermissionDenied
from amir.rotations.acrithis import parse_report
from amir.rotations.cards import rotation_card, with_acrithis, with_teshin

from .conftest import (
    BEFORE_CIRCUIT,
    BEFORE_STEEL,
    CIRCUIT,
    DAY,
    DOWN,
    END,
    HOUR,
    KEY,
    MINUTE,
    OCT_CIRCUIT,
    OCT_START,
    OCT_STEEL,
    RETRY,
    SECOND,
    START,
    STEEL,
    WEEK,
    read,
)

REPORT = parse_report(
    read("2026-11-30/wiki_acrithis_current_offerings.html"),
    last_modified="Mon, 30 Nov 2026 01:17:32 GMT",
    read=START + 2 * HOUR,  # the rig reads it again before each poll
)
ON = RotationsSettings(descendia=[], enabled=True, acrithis=True)
NAME = "Acrithis (reported by players)"
VALUE = (
    "Exilus Warframe Adapter\nExilus Weapon Adapter\nForma\n10,000 Kuva\nShotgun Riven Mod\n\n"
    "From the [Warframe wiki](https://wiki.warframe.com/w/Acrithis/Current_Offerings)"
)
READY = REPORT.touched + HOUR


def edited_at(when, items=REPORT.items, **changes):
    """The report, its page edited at another moment."""
    return replace(REPORT, items=items, edited=when, touched=when, **changes)


CORRECTED = edited_at(REPORT.edited + 3 * HOUR, (*REPORT.items[:4], "Orokin Reactor"))


@pytest.fixture
def acri(rig):
    def make(when=START + 5 * MINUTE, **changes):
        return rig(when, **({"settings": ON} | changes))

    return make


def fields(card):
    return [field.name for field in card.fields]


def value(card):
    return next((field.value for field in card.fields if field.name == NAME), None)


def full(index, steel=STEEL, report=REPORT, circuit=CIRCUIT):
    card = rotation_card(circuit, steel, index)
    return with_acrithis(card, report.items, ON.acrithis_url)


# --- The card ----------------------------------------------------------------------------------


def test_the_field_comes_last_and_names_its_source(index):
    card = full(index)
    assert fields(card) == ["Circuit", "Steel Path Circuit", "Teshin's Steel Path reward", NAME]
    assert value(card) == VALUE
    assert card.identity() == rotation_card(CIRCUIT, STEEL, index).identity()


def test_whichever_part_comes_first_the_card_is_the_same(index):
    late = with_teshin(full(index, steel=None), STEEL)
    assert late == full(index)


def test_a_new_list_takes_the_old_ones_place(index):
    again = with_acrithis(full(index), CORRECTED.items, ON.acrithis_url)
    assert again == full(index, report=CORRECTED)


def test_a_players_words_are_made_safe(index):
    """Injected: markdown and a ping in place of a real item."""
    card = full(index, report=replace(REPORT, items=(*REPORT.items[:4], "**@everyone** [x](y)")))
    shown = value(card).split("\n\n")[0]
    assert "@everyone" not in shown and "**" not in shown.replace("\\*\\*", "")


# --- The post ----------------------------------------------------------------------------------


async def test_it_is_edited_in_when_the_report_has_settled(acri, caplog):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    assert r.channel.messages[0][1] == [rotation_card(CIRCUIT, STEEL, r.index)]
    await r.at(READY - SECOND).poll(CIRCUIT, STEEL)
    assert r.channel.edits == []
    with caplog.at_level(logging.INFO, "amir.rotations.service"):
        for minutes in (0, 5, 60):
            await r.at(READY + minutes * MINUTE).poll(CIRCUIT, STEEL)
    ((message_id, card),) = r.channel.edits
    assert message_id == 1000 and card == full(r.index)
    assert r.channel.edit_attempts == 1 and len(r.channel.messages) == 1
    assert await r.keys() == [KEY]
    assert f"rotations post edited key={WEEK}" in caplog.text


async def test_a_post_made_before_this_version_gets_it_too(acri):
    """The week was posted, with Teshin, by a version that knew no Acrithis."""
    r = acri(settings=RotationsSettings(descendia=[], enabled=True))
    await r.poll(CIRCUIT, STEEL)
    r = await r.at(READY).restart(settings=ON, report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    assert [card for _, card in r.channel.edits] == [full(r.index)]


async def test_an_old_teshin_edit_that_kept_no_card_is_not_lost(acri):
    """The week was edited by a version whose outbox row still holds the card without Teshin."""
    r = acri(when=START + HOUR + MINUTE, settings=RotationsSettings(descendia=[], enabled=True))
    await r.poll(CIRCUIT, None)
    row = await r.row(KEY)
    await r.poll(CIRCUIT, STEEL)
    await r.outbox.replace_payload(row.id, row.payload)
    assert (await r.stored()).complete is True

    r = await r.at(READY).restart(settings=ON, report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    assert r.channel.shown[1000] == [full(r.index)]


@pytest.mark.parametrize("steel", [None, OCT_STEEL])
async def test_an_old_teshin_edit_waits_for_teshin_to_be_known_again(acri, steel):
    """As above, but at first the community feed has no Teshin of this week: his field must not be
    lost to Acrithis's."""
    r = acri(when=START + HOUR + MINUTE, settings=RotationsSettings(descendia=[], enabled=True))
    await r.poll(CIRCUIT, None)
    row = await r.row(KEY)
    await r.poll(CIRCUIT, STEEL)
    await r.outbox.replace_payload(row.id, row.payload)

    r = await r.at(READY).restart(settings=ON, report=REPORT)
    await r.poll(CIRCUIT, steel)
    assert r.channel.shown[1000] == [rotation_card(CIRCUIT, STEEL, r.index)]
    await r.poll(CIRCUIT, STEEL)
    assert r.channel.shown[1000] == [full(r.index)]


async def test_the_settings_are_the_ones_used(acri):
    url = "https://wiki.warframe.com/w/Acrithis"
    changes = {
        "acrithis_settle_minutes": 5,
        "acrithis_url": url,
        "acrithis_known": ["Lashali Bloom"],
        "acrithis_min_known": 1,
    }
    items = ("Lashali Bloom", "One", "Two", "Three", "Four")
    r = acri(report=edited_at(REPORT.edited, items), settings=ON.model_copy(update=changes))
    await r.poll(CIRCUIT, STEEL)
    await r.at(REPORT.edited + 5 * MINUTE - SECOND).poll(CIRCUIT, STEEL)
    assert r.channel.edits == []
    await r.at(REPORT.edited + 5 * MINUTE).poll(CIRCUIT, STEEL)
    assert (
        value(r.channel.shown[1000][0]) == "\n".join(items) + f"\n\nFrom the [Warframe wiki]({url})"
    )
    strict = ON.model_copy(update=changes | {"acrithis_min_known": 2})
    other = await r.restart(settings=strict, report=edited_at(REPORT.edited, (*items[:4], "Five")))
    await other.poll(CIRCUIT, STEEL)
    assert len(r.channel.edits) == 1


async def test_last_weeks_retry_is_what_last_week_showed(acri):
    """Last week's post failed and its retry was the one that came out, with Acrithis."""
    last = edited_at(OCT_START - 5 * DAY, as_of=None)
    r = acri(when=BEFORE_CIRCUIT.activation + 5 * MINUTE, report=last)
    r.channel.error = DOWN
    await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    await r.until_failed("rotations:1792368000")
    r.channel.error = None
    await r.at(OCT_START - 4 * DAY).poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    r.report = edited_at(OCT_START + HOUR, as_of=None)
    for hours in (2, 24):
        await r.at(OCT_START + hours * HOUR).poll(OCT_CIRCUIT, OCT_STEEL)
    assert value(list(r.channel.shown.values())[-1][0]) is None


async def test_a_restart_never_edits_it_again(acri):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    await r.at(READY).poll(CIRCUIT, STEEL)
    r = await r.restart()
    await r.poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 1


@pytest.mark.parametrize(
    "settings", [RotationsSettings(descendia=[], enabled=True), RotationsSettings(descendia=[])]
)
async def test_switched_off_nothing_is_shown(acri, settings):
    r = acri(report=REPORT, settings=settings)
    for hours in (1, 5, 30):
        await r.at(READY + hours * HOUR).poll(CIRCUIT, STEEL)
    assert r.channel.edits == []
    assert all(value(card) is None for _, cards in r.channel.messages for card in cards)


async def test_no_report_leaves_the_post_as_it_is(acri):
    r = acri(report=None)
    for hours in range(0, 30, 6):
        await r.at(READY + hours * HOUR).poll(CIRCUIT, STEEL)
    assert r.channel.edits == [] and len(r.channel.messages) == 1


async def test_a_corrected_report_corrects_the_post_once(acri):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    await r.at(READY).poll(CIRCUIT, STEEL)
    r.report = CORRECTED
    await r.at(CORRECTED.edited + HOUR - SECOND).poll(CIRCUIT, STEEL)
    assert len(r.channel.edits) == 1
    for minutes in (0, 5, 10):
        await r.at(CORRECTED.edited + HOUR + minutes * MINUTE).poll(CIRCUIT, STEEL)
    assert [card for _, card in r.channel.edits] == [
        full(r.index),
        full(r.index, report=CORRECTED),
    ]


@pytest.mark.parametrize(
    "spoiled",
    [None, edited_at(REPORT.edited + HOUR, ("a", "b", "c", "d", "e"))],
)
async def test_what_is_shown_is_never_taken_away(acri, spoiled):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    await r.at(READY).poll(CIRCUIT, STEEL)
    r.report = spoiled
    await r.at(READY + DAY).poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 1 and r.channel.shown[1000] == [full(r.index)]


async def test_a_late_teshin_keeps_acrithis_and_the_reverse(acri):
    r = acri(report=REPORT)
    await r.at(START + HOUR + MINUTE).poll(CIRCUIT, None)
    await r.at(READY).poll(CIRCUIT, None)
    assert r.channel.shown[1000] == [full(r.index, steel=None)]
    await r.at(READY + HOUR).poll(CIRCUIT, STEEL)
    assert r.channel.shown[1000] == [full(r.index)]
    assert (await r.stored()).complete is True
    await r.at(READY + 2 * HOUR).poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 2

    r.report = CORRECTED
    await r.at(CORRECTED.edited + 5 * HOUR).poll(CIRCUIT, None)
    assert r.channel.shown[1000] == [full(r.index, report=CORRECTED)]


async def test_both_at_once_are_one_edit(acri):
    r = acri(report=REPORT)
    await r.at(START + HOUR + MINUTE).poll(CIRCUIT, None)
    await r.at(READY).poll(CIRCUIT, STEEL)
    assert [card for _, card in r.channel.edits] == [full(r.index)]
    assert (await r.stored()).complete is True


@pytest.mark.parametrize("circuit", [None, BEFORE_CIRCUIT])
async def test_it_needs_no_official_feed(acri, circuit):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    await r.at(READY).poll(circuit, None)
    assert r.channel.shown[1000] == [full(r.index)]


async def test_last_weeks_report_is_never_this_weeks(acri):
    """The page as edited last week, read in this one."""
    r = acri(report=edited_at(START - SECOND, as_of=None))
    for hours in (1, 24, 100):
        await r.at(START + hours * HOUR).poll(CIRCUIT, STEEL)
    assert r.channel.edits == []


async def test_an_edit_without_a_new_list_is_not_this_weeks(acri):
    """Injected: the page touched after the reset, its list still the one shown last week."""
    last = edited_at(OCT_START - 5 * DAY, as_of=None)
    r = acri(when=BEFORE_CIRCUIT.activation + 5 * MINUTE, report=last)
    await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    await r.at(OCT_START - DAY).poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    assert value(r.channel.shown[1000][0]) == VALUE
    r.report = edited_at(OCT_START + HOUR, as_of=None)
    for hours in (2, 24, 100):
        await r.at(OCT_START + hours * HOUR).poll(OCT_CIRCUIT, OCT_STEEL)
    assert value(r.channel.shown[1001][0]) is None
    r.report = edited_at(OCT_START + 101 * HOUR, CORRECTED.items, as_of=None)
    await r.at(OCT_START + 103 * HOUR).poll(OCT_CIRCUIT, OCT_STEEL)
    assert value(r.channel.shown[1001][0]) is not None
    assert value(r.channel.shown[1000][0]) == VALUE  # last week's post keeps its own


async def test_a_week_after_one_without_it_still_gets_it(acri):
    r = acri(when=BEFORE_CIRCUIT.activation + 5 * MINUTE, report=None)
    await r.poll(BEFORE_CIRCUIT, BEFORE_STEEL)
    r.report = edited_at(OCT_START + HOUR, as_of=None)
    await r.at(OCT_START + 2 * HOUR).poll(OCT_CIRCUIT, OCT_STEEL)
    await r.poll(OCT_CIRCUIT, OCT_STEEL)
    assert value(r.channel.shown[1000][0]) is None
    assert value(r.channel.shown[1001][0]) == VALUE


# --- Faults ------------------------------------------------------------------------------------


async def test_an_edit_that_fails_is_made_again(acri):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    r.channel.edit_error = DOWN
    await r.at(READY).poll(CIRCUIT, STEEL)
    r.channel.edit_error = None
    await r.at(READY + 5 * MINUTE).poll(CIRCUIT, STEEL)
    assert r.channel.shown[1000] == [full(r.index)] and r.channel.edit_attempts == 2


async def test_a_refused_edit_is_given_up(acri):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    r.channel.edit_error = PermissionDenied("403 Forbidden")
    for minutes in (0, 5, 10):
        await r.at(READY + minutes * MINUTE).poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 1


async def test_a_deleted_post_is_left_alone(acri):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    r.channel.shown.clear()
    for minutes in (0, 5, 10):
        await r.at(READY + minutes * MINUTE).poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 1 and len(r.channel.messages) == 1


async def test_an_edit_that_cannot_be_recorded_is_made_again(acri, monkeypatch):
    r = acri(report=REPORT)
    await r.poll(CIRCUIT, STEEL)
    real = r.outbox.replace_payload

    async def fails(*args):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(r.outbox, "replace_payload", fails)
    with pytest.raises(RuntimeError):
        await r.at(READY).poll(CIRCUIT, STEEL)
    monkeypatch.setattr(r.outbox, "replace_payload", real)
    await r.at(READY + 5 * MINUTE).poll(CIRCUIT, STEEL)
    await r.at(READY + 10 * MINUTE).poll(CIRCUIT, STEEL)
    assert r.channel.edit_attempts == 2 and r.channel.shown[1000] == [full(r.index)]


async def test_a_report_that_raises_costs_the_post_nothing(acri, monkeypatch):
    """Injected: the reader itself is broken."""
    r = acri()

    def broken():
        raise RuntimeError("no report")

    monkeypatch.setattr(r.service, "_acrithis", broken)
    await r.at(START + HOUR + MINUTE).poll(CIRCUIT, None)
    await r.at(READY).poll(CIRCUIT, STEEL)
    assert r.channel.shown[1000] == [rotation_card(CIRCUIT, STEEL, r.index)]


async def test_a_post_that_failed_shows_it_in_its_retry(acri):
    r = acri(report=REPORT)
    r.channel.error = DOWN
    await r.poll(CIRCUIT, STEEL)
    await r.until_failed(KEY)
    r.channel.error = None
    await r.at(READY + 2 * HOUR).poll(CIRCUIT, STEEL)
    await r.poll(CIRCUIT, STEEL)
    assert (await r.row(RETRY)).status == "sent"
    assert list(r.channel.shown.values()) == [[full(r.index)]]


async def test_with_publishing_off_the_edit_is_a_preview(acri):
    r = acri(report=REPORT, enabled=False)
    await r.poll(CIRCUIT, STEEL)
    for minutes in (0, 5, 10):
        await r.at(READY + minutes * MINUTE).poll(CIRCUIT, STEEL)
    assert r.channel.edits == [] and r.channel.messages == []
    assert await r.previews.count() == 2


async def test_nothing_is_edited_after_the_week(acri):
    r = acri(report=None)
    await r.poll(CIRCUIT, STEEL)
    r.report = REPORT
    await r.at(END).poll(None, None)
    assert r.channel.edits == []
