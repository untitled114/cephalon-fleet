"""When Axiom's jobs run, what a failing one does to its loop, and what he remembers sending. The
moments are a real evening's (an hour before its first tip-off, and that tip-off on ESPN's
scoreboard) and the hour a morning post goes out.
"""

import datetime as dt
import logging

import psycopg2
import pytest
import time_machine

from axiom_core import clock, db, http, jobs
from tests.axiom.machinery.conftest import body, capture, moment
from tests.axiom.replay import decode

EVENING = capture("pregame_an_hour_before_the_seven_oclock_tips")
NOW = moment(EVENING)
FIRST_TIP = min(
    dt.datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(clock.EASTERN)
    for event in body(EVENING, http.ESPN_SCOREBOARD_URL)["events"]
)
BRIEF = moment(capture("brief_post_already_sent"))  # when the morning brief goes out


class _Bot:
    """Ready at once; closes after `rounds` checks of is_closed()."""

    def __init__(self, rounds: int):
        self.rounds = rounds

    async def wait_until_ready(self):
        pass

    def is_closed(self) -> bool:
        self.rounds -= 1
        return self.rounds < 0


@pytest.fixture
def slept(monkeypatch):
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(jobs.asyncio, "sleep", sleep)
    return waits


def test_the_next_run_is_later_today_or_tomorrow():
    later_today = (FIRST_TIP - NOW).total_seconds()
    assert clock.seconds_until(NOW, FIRST_TIP.hour, FIRST_TIP.minute) == later_today
    tomorrow = (NOW + dt.timedelta(days=1) - FIRST_TIP).total_seconds()
    assert clock.seconds_until(FIRST_TIP, NOW.hour, NOW.minute) == tomorrow
    a_day = dt.timedelta(days=1).total_seconds()
    assert clock.seconds_until(NOW, NOW.hour, NOW.minute) == a_day  # at the hour: tomorrow's


@pytest.mark.parametrize(
    ("now", "hours"),
    [
        ("2026-10-31T20:00", 12),  # the clocks go back at 02:00: an hour longer
        ("2027-03-13T20:00", 10),  # and forward: an hour shorter
        ("2026-11-01T06:30", 0.5),  # after the change, an ordinary wait
        ("2027-03-14T06:30", 0.5),
        ("2026-10-30T20:00", 11),  # an ordinary night
    ],
)
def test_the_next_run_is_on_time_when_the_clocks_change(now, hours):
    at = dt.datetime.fromisoformat(now).replace(tzinfo=clock.EASTERN)
    assert clock.seconds_until(at, 7) == hours * 3600
    assert clock.seconds_until(at.astimezone(dt.timezone.utc), 7) == hours * 3600


def test_the_hour_that_comes_twice_is_still_before_the_morning():
    second = dt.datetime(2026, 11, 1, 1, 30, tzinfo=clock.EASTERN, fold=1)
    assert clock.seconds_until(second, 7) == 5.5 * 3600
    first = second.replace(fold=0)
    assert clock.seconds_until(first, 7) == 6.5 * 3600


def test_a_time_that_comes_twice_runs_the_first_time_only():
    first = dt.datetime(2026, 11, 1, 1, 30, tzinfo=clock.EASTERN)
    assert clock.seconds_until(first, 1, 45) == 15 * 60
    second = first.replace(fold=1)
    assert clock.seconds_until(second, 1, 45) == (24 * 60 + 15) * 60
    assert clock.seconds_until(second, 1, 15) == (24 * 60 - 15) * 60


async def test_a_job_still_due_after_it_ran_never_loops_without_a_wait(slept):
    """Failure injection: what it sent could not be remembered, so it reads as due again."""
    ran = []

    async def job():
        ran.append(True)

    await jobs.daily(_Bot(rounds=4), "brief", 7, 0, job, jobs.Memory(), due_now=lambda: True)

    assert len(ran) == 4 and slept == [jobs.RETRY_AFTER_FAILURE] * 4


async def test_every_waits_then_runs_until_the_bot_closes(slept):
    ran = []

    async def job():
        ran.append(True)

    await jobs.every(_Bot(rounds=4), 30, job, jobs.Memory(), first_delay=90)

    assert slept == [90, 30, 30] and len(ran) == 2


async def test_every_stops_when_the_bot_closes_while_it_waits(slept):
    ran = []

    async def job():
        ran.append(True)

    await jobs.every(_Bot(rounds=1), 30, job, jobs.Memory())

    assert slept == [0, 30] and ran == []


async def test_a_failing_job_is_logged_and_its_loop_goes_on(slept, caplog):
    async def job():  # failure injection: the database goes away
        error = psycopg2.OperationalError("server closed the connection unexpectedly")
        raise db.QueryError("axiom", error)

    with caplog.at_level(logging.ERROR):
        await jobs.every(_Bot(rounds=4), 30, job, jobs.Memory())

    assert caplog.text.count("failed") == 2


async def test_daily_sleeps_until_its_hour_and_backs_off_after_a_failure(monkeypatch):
    slept = []

    async def job():  # failure injection: the database goes away
        raise db.QueryError("axiom", psycopg2.OperationalError("connection refused"))

    with time_machine.travel(NOW, tick=False) as at:

        async def sleep(seconds):
            slept.append(seconds)
            at.shift(seconds)

        monkeypatch.setattr(jobs.asyncio, "sleep", sleep)
        await jobs.daily(
            _Bot(rounds=2), "Morning brief", BRIEF.hour, BRIEF.minute, job, jobs.Memory()
        )

    next_brief = dt.datetime.combine(NOW.date() + dt.timedelta(days=1), BRIEF.timetz())
    assert slept == [(next_brief - NOW).total_seconds(), jobs.RETRY_AFTER_FAILURE]


@pytest.mark.parametrize("early", [0.25, 40, 2 * 3600])
@pytest.mark.parametrize("hour", [BRIEF.hour, 0])
async def test_a_sleep_that_ends_early_is_slept_out(monkeypatch, early, hour):
    """Failure injection: the wall clock is behind the one the sleep was timed by, or was set
    back while it slept. The job still runs once each day, at its time."""
    ran, waits = [], []

    async def job():
        ran.append(clock.eastern_now())

    with time_machine.travel(NOW, tick=False) as at:

        async def sleep(seconds):
            waits.append(seconds)
            at.shift(seconds - (early if len(waits) % 2 else 0))

        monkeypatch.setattr(jobs.asyncio, "sleep", sleep)
        await jobs.daily(_Bot(rounds=6), "Morning brief", hour, 0, job, jobs.Memory())

    first = dt.datetime.combine(NOW.date() + dt.timedelta(days=1), dt.time(hour), clock.EASTERN)
    assert ran == [first, first + dt.timedelta(days=1)]
    assert waits[1::2] == [pytest.approx(early)] * 2


async def test_daily_runs_at_once_when_a_catch_up_is_due(slept):
    ran = []

    async def job():
        ran.append(True)

    await jobs.daily(
        _Bot(rounds=1),
        "Morning brief",
        BRIEF.hour,
        BRIEF.minute,
        job,
        jobs.Memory(),
        due_now=lambda: not ran,
    )

    assert slept == [] and ran == [True]


async def test_daily_stops_when_the_bot_closes_while_it_waits(monkeypatch):
    bot, ran = _Bot(rounds=1), []

    async def job():
        ran.append(True)

    async def close_during_sleep(seconds):
        bot.rounds = 0

    monkeypatch.setattr(jobs.asyncio, "sleep", close_during_sleep)
    await jobs.daily(bot, "Morning brief", BRIEF.hour, BRIEF.minute, job, jobs.Memory())

    assert ran == []


def test_memory_forgets_the_days_posts_when_the_eastern_date_changes():
    read = next(q for q in EVENING["queries"] if "FROM axiom_posts" in q["query"])
    run_date, post_type = decode(read["params"])  # a pre-game post's key, and its day
    midnight = dt.datetime.combine(NOW.date() + dt.timedelta(days=1), dt.time(), clock.EASTERN)
    memory = jobs.Memory()

    with time_machine.travel(NOW, tick=False):
        memory.new_day()
        memory.pregame.add(post_type)
        memory.briefs.add(run_date)
    with time_machine.travel(midnight - dt.timedelta(microseconds=1), tick=False):
        memory.new_day()
        assert memory.pregame == {post_type} and memory.briefs == {run_date}
    with time_machine.travel(midnight, tick=False):
        memory.new_day()

    assert memory.day == midnight.date().isoformat()
    assert not memory.pregame and not memory.briefs
