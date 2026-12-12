"""Acrithis's weekly offers: reading the wiki's page, and when its report is believed. The page is
the real one of 2026-11-30; every other page and report is a copy of it with one thing changed
(injected), names no feed has shown included."""

import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from amir.config.settings import RotationsSettings
from amir.rotations.acrithis import MAX_PAGE_BYTES, Report, ReportParseError, offers, parse_report

from .conftest import DAY, END, HOUR, MINUTE, SECOND, START, read

PAGE = "2026-11-30/wiki_acrithis_current_offerings.html"
ITEMS = (
    "Exilus Warframe Adapter",
    "Exilus Weapon Adapter",
    "Forma",
    "10,000 Kuva",
    "Shotgun Riven Mod",
)
EDITED = datetime(2026, 11, 30, 1, 17, tzinfo=UTC)
TOUCHED = "Mon, 30 Nov 2026 01:17:32 GMT"  # the server's Last-Modified with it
SETTINGS = RotationsSettings(descendia=[])
SETTLE = timedelta(minutes=SETTINGS.acrithis_settle_minutes)


def page() -> bytes:
    return read(PAGE)


def changed(old: str, new: str) -> bytes:
    raw = page().decode()
    assert old in raw
    return raw.replace(old, new).encode()


def parse(raw: bytes, touched: str | None = TOUCHED, read: datetime = EDITED + DAY) -> Report:
    return parse_report(raw, last_modified=touched, read=read)


def believed(report: Report, now: datetime = EDITED + DAY, **more) -> tuple[str, ...] | None:
    """Whether a report that was read again at `now` is believed then."""
    options = {
        "start": START,
        "now": now,
        "settle": SETTLE,
        "known": SETTINGS.acrithis_known,
        "min_known": SETTINGS.acrithis_min_known,
        "previous": None,
    }
    return offers(replace(report, read=more.pop("read", now)), **(options | more))


def test_the_real_page():
    assert parse(page()) == Report(
        items=ITEMS,
        edited=EDITED,
        touched=datetime(2026, 11, 30, 1, 17, 32, tzinfo=UTC),
        as_of=date(2026, 11, 30),
        read=EDITED + DAY,
    )


def test_a_stamp_that_is_not_a_plain_date_is_none():
    report = parse(changed("(as of November 30, 2026)", "(as of {{CURRENTDAY}})"))
    assert report.as_of is None and report.items == ITEMS


def test_links_and_escapes_in_the_list_are_read_as_text():
    linked = '<a href="/w/Forma" title="Forma">Forma</a>'
    report = parse(changed(" Forma,", f" {linked},"))
    assert report.items == ITEMS
    assert parse(changed("Shotgun Riven", "Shotgun&#160;&amp; Riven")).items[-1] == (
        "Shotgun & Riven Mod"
    )


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff\xfe not html",
        changed("Currently reported", "Once reported"),
        changed("last edited on 30 November 2026", "last edited on 31 November 2026"),
        changed("last edited on", "first seen on"),
        changed("at 01:17", "at 25:99"),
        # The list moved to another line, or gone.
        changed(" Exilus Warframe Adapter,", "\nExilus Warframe Adapter,"),
        changed(", ".join(ITEMS), ""),
        page() + b" " * MAX_PAGE_BYTES,
    ],
)
def test_a_page_that_cannot_be_read_is_an_error(raw):
    with pytest.raises(ReportParseError):
        parse(raw)


@pytest.mark.parametrize("touched", [None, "", "yesterday"])
def test_a_page_whose_server_does_not_say_when_it_changed_is_an_error(touched):
    with pytest.raises(ReportParseError):
        parse(page(), touched)


@pytest.mark.parametrize(
    "junk",
    [
        b"Currently reported (as of ",
        b"<",
        b"last edited on 1 May 2026, at ",
        b"Currently reported (as of x):",
        b"<a ",
    ],
)
def test_a_hostile_page_costs_no_time(junk):
    raw = junk * (MAX_PAGE_BYTES // len(junk))
    started = time.perf_counter()
    for body in (raw, (page() + raw)[:MAX_PAGE_BYTES]):
        try:
            parse(body)
        except ReportParseError:
            pass
    assert time.perf_counter() - started < 5.0  # an unbounded pattern takes minutes


def test_when_it_was_edited_is_the_pages_own_line_not_a_players():
    early = "last edited on 30 November 2026, at 00:00"
    report = parse(changed("This page holds", f"This page was {early}. It holds"))
    assert report.edited == EDITED


def test_the_real_report_is_believed_once_it_has_settled():
    report = parse(page())
    settled = report.touched + SETTLE
    assert believed(report, settled - SECOND) is None
    assert believed(report, settled) == ITEMS
    assert believed(report, END - SECOND) == ITEMS


def test_how_long_it_settles_is_a_setting():
    report = parse(page())
    assert believed(report, report.touched + 5 * MINUTE, settle=5 * MINUTE) == ITEMS


def test_it_has_settled_only_if_it_was_read_again_after_that():
    """Read a minute after the edit and never again: it may have been corrected since."""
    report = parse(page())
    soon = EDITED + MINUTE
    assert believed(report, EDITED + 3 * DAY, read=soon) is None
    assert believed(report, EDITED + 3 * DAY, read=report.touched + SETTLE) == ITEMS


def test_a_page_edited_after_its_server_says_settles_from_the_edit():
    report = replace(parse(page()), edited=EDITED + 5 * HOUR)
    assert believed(report, EDITED + 5 * HOUR + SETTLE - SECOND) is None
    assert believed(report, EDITED + 5 * HOUR + SETTLE) == ITEMS


def test_a_page_touched_later_settles_later():
    report = replace(parse(page()), touched=EDITED + 5 * HOUR)
    assert believed(report, EDITED + 5 * HOUR + SETTLE - SECOND) is None
    assert believed(report, EDITED + 5 * HOUR + SETTLE) == ITEMS


@pytest.mark.parametrize(
    ("edited", "shown"),
    [(START - SECOND, False), (START, True), (START + HOUR, True), (START - 6 * DAY, False)],
)
def test_only_an_edit_made_in_the_week_counts(edited, shown):
    report = replace(parse(page()), edited=edited)
    assert (believed(report, START + 2 * DAY) is not None) is shown


@pytest.mark.parametrize(
    ("as_of", "shown"),
    [
        (date(2026, 11, 29), False),
        (date(2026, 11, 23), False),
        (date(2026, 11, 30), True),
        (date(2026, 12, 1), True),
        (date(2026, 12, 2), True),  # a reporter a little ahead
        (date(2026, 12, 3), False),
        (None, True),
    ],
)
def test_a_plain_date_must_be_this_weeks(as_of, shown):
    report = replace(parse(page()), as_of=as_of)
    assert (believed(report, EDITED + DAY) is not None) is shown


@pytest.mark.parametrize(
    "stamp",
    ["November 23 2026", "11/23/2026", "Nov. 30, 2026", "November 30th, 2026", "week 48"],
)
def test_a_date_that_cannot_be_read_is_not_taken_for_this_weeks(stamp):
    with pytest.raises(ReportParseError):
        parse(changed("(as of November 30, 2026)", f"(as of {stamp})"))


def test_no_date_past_the_weeks_end():
    report = replace(parse(page()), as_of=END.date())
    assert believed(report, END - HOUR) is None
    assert believed(replace(report, as_of=(END - DAY).date()), END - HOUR) == ITEMS


@pytest.mark.parametrize(
    "stamp", ["23 November 2026", "2026-11-23", "Nov 23, 2026", "23 Nov 2026", "November 23, 2026"]
)
def test_a_date_written_another_way_is_a_date(stamp):
    report = parse(changed("(as of November 30, 2026)", f"(as of {stamp})"))
    assert report.as_of == date(2026, 11, 23)
    assert believed(report) is None


def test_last_weeks_list_is_not_this_weeks():
    report = parse(page())
    assert believed(report, previous=frozenset(reversed(ITEMS))) is None
    # Written another way, it is still last week's.
    other = ("exilus warframe adapter", *ITEMS[1:3], "10000 Kuva", "Shotgun Riven Mod")
    assert believed(report, previous=frozenset(other)) is None
    for kuva in ("Kuva", "Kuva (10000)", "10,000x Kuva", "x10000 Kuva"):
        assert believed(report, previous=frozenset((*ITEMS[:3], kuva, ITEMS[4]))) is None
    assert believed(report, previous=frozenset(ITEMS[:4])) == ITEMS
    assert believed(report, previous=frozenset()) == ITEMS


@pytest.mark.parametrize(
    ("items", "shown"),
    [
        (ITEMS, True),
        (ITEMS[:4], False),
        ((*ITEMS, "Orokin Reactor"), False),
        ((*ITEMS, ITEMS[0]), False),
        ((*ITEMS[:4], ITEMS[0]), False),
        ((*ITEMS[:4], ITEMS[0].upper()), False),
        ((*ITEMS[:4], ""), False),
        ((*ITEMS[:4], "?"), False),
        # One item nobody knows yet is still shown; two are not.
        ((*ITEMS[:4], "Lashali Bloom"), True),
        ((*ITEMS[:3], "Lashali Bloom", "Fornax Adapter"), False),
        # An amount never makes an item unknown, whatever it becomes.
        ((*ITEMS[:3], "Lashali Bloom", "50,000 Kuva"), True),
        ((*ITEMS[:3], "Lashali Bloom", "3x Forma Blueprint"), False),
        ((*ITEMS[:4], "Tau " + "x" * 36), True),
        ((*ITEMS[:4], "Tau " + "x" * 37), False),
        # One item five times over, or made to look like more.
        (("Forma", "2 Forma", "3 Forma", "4 Forma", "5 Forma"), False),
        ((*ITEMS[:4], "Forma"), False),
        ((*ITEMS[:4], "x3 Forma"), False),
        ((*ITEMS[:4], "Forma x3"), False),
        ((*ITEMS[:4], "Forma (3)"), False),
        ((*ITEMS[:4], "3x Forma"), False),
        # Letters and digits that only look plain.
        ((*ITEMS[:4], "\u0663\u0663 Umbra"), False),
        ((*ITEMS[:4], "\ufb01sh Riven"), False),
        ((*ITEMS[:4], "# Orokin Reactor"), False),
        ((*ITEMS[:4], "-# Orokin Reactor"), False),
        ((*ITEMS[:4], "\u3164"), False),
        ((*ITEMS[:4], "Z\u0334\u0335algo"), False),
        ((*ITEMS[:4], ".... Kuva"), False),
        ((*ITEMS[:4], "\u202eMod"), False),
        ((*ITEMS[:4], "Tau's Lantern (Sealed)"), True),
        ((*ITEMS[:4], "Caf\u00e9 Riven"), True),
    ],
)
def test_five_different_items_at_least_four_of_them_known(items, shown):
    report = replace(parse(page()), items=items)
    assert believed(report) == (items if shown else None)


def test_the_known_items_and_how_many_are_settings():
    report = replace(parse(page()), items=(*ITEMS[:4], "Lashali Bloom"))
    assert believed(report, min_known=5) is None
    assert believed(report, known=[*SETTINGS.acrithis_known, "lashali bloom"], min_known=5)


def test_the_shipped_list_holds_each_known_offer_once():
    names = SETTINGS.acrithis_known
    assert len(names) == len({name.casefold() for name in names}) == 13
    assert {"Kuva", "Forma", "Orokin Reactor", "Companion Weapon Riven Mod"} <= set(names)


def test_invisible_characters_never_hide_a_comma():
    report = parse(changed(" Forma, ", " Forma,\u200b Umbra, "))
    assert len(report.items) == 6 and believed(report) is None
