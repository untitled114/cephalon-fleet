"""The hourly read of the wiki's page: the real page of 2026-11-30, with failures injected."""

import asyncio
import logging

import pytest

from amir.config.settings import RotationsSettings
from amir.net.http import FetchError, FetchResult
from amir.rotations import acrithis_reader
from amir.rotations.acrithis import Report, parse_report
from amir.rotations.acrithis_reader import AcrithisReader

from .conftest import HOUR, START, read

PAGE = read("2026-11-30/wiki_acrithis_current_offerings.html")
EDITED = "Mon, 30 Nov 2026 01:17:32 GMT"  # as the wiki's server said with it
ON = RotationsSettings(descendia=[], enabled=True, acrithis=True)
OK = FetchResult(200, PAGE, None, EDITED, False)
SAME = FetchResult(304, None, None, EDITED, True)
DOWN = FetchError("http", 503)
UNREADABLE = FetchResult(200, b"<html>Just a moment...</html>", None, "later", False)


class Fetcher:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[str, str | None, str | None]] = []

    async def fetch(self, url, *, etag=None, last_modified=None):
        self.asked.append((url, etag, last_modified))
        answer = self.answers.pop(0)
        if answer is None:
            await asyncio.Event().wait()
        if isinstance(answer, BaseException):
            raise answer
        return answer


class Enough(BaseException):
    """Ends a run() that would go on for ever."""


class Clock:
    def __init__(self) -> None:
        self.time = START + 2 * HOUR

    def now(self):
        return self.time


def reader(*answers, settings=ON, has_channel=True, **kwargs):
    r = AcrithisReader(Fetcher(*answers), settings, Clock(), has_channel=has_channel, **kwargs)
    return r


def real(hours=0) -> Report:
    """The real page, read that many hours after the first time."""
    return parse_report(PAGE, last_modified=EDITED, read=START + (2 + hours) * HOUR)


async def test_it_reads_the_page():
    r = reader(OK)
    assert r.report is None
    await r.poll_once()
    assert r.report == real()
    assert r._fetcher.asked == [(ON.acrithis_url, None, None)]


async def test_a_page_that_has_not_changed_is_not_sent_again(caplog):
    r = reader(OK, SAME, SAME)
    for hours in range(3):
        r._clock.time = START + (2 + hours) * HOUR
        await r.poll_once()
        assert r.report == real(hours)  # found unchanged counts as read
    assert caplog.records == []
    assert r._fetcher.asked[1:] == [(ON.acrithis_url, None, EDITED)] * 2


@pytest.mark.parametrize("fault", [DOWN, UNREADABLE, TimeoutError(), ValueError("a bug")])
async def test_a_failure_keeps_what_was_read_and_is_said_once(fault, caplog):
    r = reader(OK, fault, fault, OK, fault)
    with caplog.at_level(logging.INFO, "amir.rotations.acrithis_reader"):
        for hours in range(5):
            r._clock.time = START + (2 + hours) * HOUR
            await r.poll_once()
    assert r.report == real(3)  # the last good read, and when that was
    said = [rec.levelname for rec in caplog.records]
    assert said == ["WARNING", "INFO", "WARNING"]
    assert ON.acrithis_url not in caplog.text


async def test_a_page_that_could_not_be_read_is_asked_for_whole_again():
    r = reader(OK, UNREADABLE, OK)
    for _ in range(3):
        await r.poll_once()
    assert r._fetcher.asked[2] == (ON.acrithis_url, None, EDITED)


async def test_a_wiki_that_never_answers_is_given_up(monkeypatch):
    monkeypatch.setattr(acrithis_reader, "DEADLINE", 0.01)
    r = reader(None, OK)
    await r.poll_once()
    assert r.report is None
    await r.poll_once()
    assert r.report is not None


@pytest.mark.parametrize("minutes", [60, 15])
async def test_it_reads_once_an_hour_or_as_the_setting_says(minutes):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            raise Enough

    settings = ON.model_copy(update={"acrithis_poll_minutes": minutes})
    r = reader(OK, SAME, DOWN, settings=settings, sleep=sleep)
    with pytest.raises(Enough):
        await r.run()
    assert waits == [minutes * 60] * 3 and len(r._fetcher.asked) == 3


@pytest.mark.parametrize(
    ("settings", "has_channel"),
    [
        (RotationsSettings(descendia=[], enabled=True), True),
        (RotationsSettings(acrithis=True), True),
        (ON, False),
    ],
)
async def test_switched_off_it_reads_nothing(settings, has_channel):
    r = reader(settings=settings, has_channel=has_channel)
    assert r.enabled is False
    await r.run()
    assert r._fetcher.asked == []


async def test_a_read_counts_from_when_it_was_asked_for():
    """A slow answer may be older than the moment it arrives."""
    r = reader(OK)
    real_fetch = r._fetcher.fetch

    async def slow(*args, **kwargs):
        answer = await real_fetch(*args, **kwargs)
        r._clock.time += HOUR
        return answer

    r._fetcher.fetch = slow
    await r.poll_once()
    assert r.report == real()


async def test_a_page_without_a_last_modified_is_not_used():
    r = reader(FetchResult(200, PAGE, None, None, False))
    await r.poll_once()
    assert r.report is None


async def test_the_etag_is_sent_back_too():
    r = reader(FetchResult(200, PAGE, '"v1"', EDITED, False), SAME)
    await r.poll_once()
    await r.poll_once()
    assert r._fetcher.asked[1] == (ON.acrithis_url, '"v1"', EDITED)


async def test_the_page_moves_on_while_failing_and_is_read_as_it_is_then():
    """Injected: a first read, an hour of failures, then the page as corrected."""
    corrected = PAGE.replace(b"Shotgun Riven Mod", b"Orokin Reactor")
    later = FetchResult(200, corrected, None, "Mon, 30 Nov 2026 03:00:00 GMT", False)
    r = reader(OK, DOWN, later)
    for _ in range(3):
        await r.poll_once()
    assert r.report.items[-1] == "Orokin Reactor"
