"""The systemd unit check, on the recorded `systemctl show` output with failure injection."""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from atlas.checks.units import SYSTEMCTL_TIMEOUT, Restarts, UnitsCheck, parse_show
from atlas.findings import Kind, Urgency
from atlas.runner import CheckFailed

from .helpers import watched_unit
from .recorded import FIXTURES, pace, watch

SHOW = FIXTURES / "systemctl_show"
NY = ZoneInfo("America/New_York")
UTC = timezone.utc
# The two moments the units were recorded at: flaky's NRestarts is 0 at the first, and rose at
# the second (about thirteen minutes later, the recordings in "later/").
_TAKEN = json.loads((SHOW / "taken_at.json").read_text())
FIRST = datetime.fromisoformat(_TAKEN["first"])
LATER = datetime.fromisoformat(_TAKEN["later"])
T0 = FIRST
_RULE = watch()["unit_restarts"]
RESTARTS = Restarts(_RULE["count"], timedelta(minutes=_RULE["within_min"]))
WATCHED = [watched_unit(entry["name"]) for entry in watch()["units"]]
BY_NAME = {unit.name: unit for unit in WATCHED}
SERVICE = BY_NAME["nginx"]  # a production unit that is active in both recordings
NON_PRODUCTION = BY_NAME["cron"]
INACTIVE_ON_PURPOSE = BY_NAME["stopped"]
TIMER = BY_NAME["runs.timer"]  # the recording of a timer has no NRestarts line
LOOPING = BY_NAME["flaky"]


def real_run(overrides=None, calls=None, moment=""):
    """A `run` that answers with the recording of each unit (`moment` "later" reads the second
    recording), optionally altered. The overrides are read at each call."""
    overrides = {} if overrides is None else overrides

    def run(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        unit = argv[2]
        text = (SHOW / moment / f"{unit}.txt").read_text()
        for key, value in overrides.get(unit, {}).items():
            text = "\n".join(
                f"{key}={value}" if line.startswith(f"{key}=") else line
                for line in text.splitlines()
            )
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")

    return run


def by_key(observations):
    return {o.key: o for o in observations}


async def test_the_recorded_units_are_clean_except_the_one_restarting_and_the_stopped_one_is_ok():
    check = UnitsCheck(WATCHED, RESTARTS, run=real_run(), clock=lambda: FIRST, **pace("units"))
    seen = by_key(await check.run())
    assert {key for key, o in seen.items() if not o.ok} == {f"unit:{LOOPING.name}"}
    assert seen[f"unit:{INACTIVE_ON_PURPOSE.name}"].ok
    assert check.name == "units"
    assert check.interval == pace("units")["interval"]
    assert check.confirm == pace("units")["confirm"]


async def test_it_asks_systemctl_for_exactly_the_fields_it_reads():
    calls = []
    await UnitsCheck([SERVICE], RESTARTS, run=real_run(calls=calls), **pace("units")).run()
    argv, kwargs = calls[0]
    assert argv[:3] == ["systemctl", "show", SERVICE.name]
    for prop in (
        "Id",
        "LoadState",
        "ActiveState",
        "SubState",
        "Result",
        "NRestarts",
        "ActiveEnterTimestamp",
        "ExecMainStatus",
        "UnitFileState",
    ):
        assert ["-p", prop] == argv[argv.index(prop) - 1 : argv.index(prop) + 1]
    assert kwargs["capture_output"] and kwargs["text"]


async def test_a_failed_unit_is_down_critical():
    run = real_run({"nginx": {"ActiveState": "failed", "SubState": "failed"}})
    seen = by_key(await UnitsCheck(WATCHED, RESTARTS, run=run, **pace("units")).run())
    bad = seen["unit:nginx"]
    assert not bad.ok
    assert (bad.kind, bad.urgency, bad.owner) == (Kind.DOWN, Urgency.CRITICAL, SERVICE.owner)
    assert bad.affects == "production"
    assert bad.first_check == "journalctl -u nginx -n 50"
    for fact in ("failed", "NRestarts=0", "Result=success"):
        assert fact in bad.evidence
    assert seen["unit:docker"].ok


async def test_a_non_production_unit_down_is_a_warning():
    run = real_run({"cron": {"ActiveState": "inactive", "SubState": "dead"}})
    bad = by_key(await UnitsCheck(WATCHED, RESTARTS, run=run, **pace("units")).run())["unit:cron"]
    assert bad.urgency == Urgency.WARNING
    assert bad.affects != "production"


async def test_an_expected_active_unit_that_is_inactive_is_down():
    run = real_run({"docker": {"ActiveState": "inactive", "SubState": "dead"}})
    assert not by_key(await UnitsCheck(WATCHED, RESTARTS, run=run, **pace("units")).run())[
        "unit:docker"
    ].ok


async def test_a_unit_expected_inactive_that_has_failed_is_still_down():
    run = real_run({"stopped": {"ActiveState": "failed", "SubState": "failed"}})
    assert not by_key(await UnitsCheck(WATCHED, RESTARTS, run=run, **pace("units")).run())[
        "unit:stopped"
    ].ok


async def test_a_unit_systemctl_cannot_show_is_down_for_a_production_unit():
    run = real_run({"nginx": {"LoadState": "not-found", "ActiveState": "inactive"}})
    bad = by_key(await UnitsCheck(WATCHED, RESTARTS, run=run, **pace("units")).run())["unit:nginx"]
    assert not bad.ok
    assert bad.urgency == Urgency.CRITICAL
    assert "not-found" in bad.evidence


async def test_a_nonzero_exit_is_a_check_failure():
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    with pytest.raises(CheckFailed):
        await UnitsCheck(WATCHED, RESTARTS, run=run, **pace("units")).run()


async def test_default_run_is_subprocess_run():
    assert UnitsCheck([], RESTARTS, **pace("units")).run_command is subprocess.run


def test_parse_show_reads_the_recorded_key_value_format():
    text = (SHOW / "nginx.txt").read_text()
    state = parse_show(text)
    stamp = next(ln for ln in text.splitlines() if ln.startswith("ActiveEnterTimestamp="))
    assert state["ActiveEnterTimestamp"] == stamp.split("=", 1)[1]
    assert state["ActiveState"] == "active" and state["Id"] == "nginx.service"
    assert len(state) == len(text.splitlines())


def test_parse_show_splits_on_the_first_equals_and_skips_lines_without_one():
    assert parse_show("ExecStart=a=b\nnot a pair\nEmpty=\n") == {"ExecStart": "a=b", "Empty": ""}


async def test_a_hung_systemctl_is_a_check_failure_naming_systemctl():
    calls = []

    def run(argv, **kwargs):
        calls.append(kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(CheckFailed) as caught:
        await UnitsCheck(WATCHED, RESTARTS, run=run, **pace("units")).run()
    assert "systemctl" in str(caught.value)
    assert calls[0]["timeout"] == SYSTEMCTL_TIMEOUT == 20


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


# ---- the recorded crash loop: flaky.service's NRestarts rose from 0 to its later value --------


async def test_the_recorded_crash_loop_is_down_when_both_readings_are_inside_the_window():
    """The two recordings of flaky, read one half window apart (moved clock): the counter's rise
    is its recorded rise and the unit is down. flaky is activating (SubState auto-restart) at
    both recorded readings, never active, so its title is "is activating", not "restarting
    repeatedly" (that title is for a loop that reads active; see the nginx tests)."""
    clock = Clock(FIRST)
    check = UnitsCheck([LOOPING], RESTARTS, run=real_run(), clock=clock, **pace("units"))
    first = by_key(await check.run())[f"unit:{LOOPING.name}"]
    assert not first.ok and "rose by" not in first.evidence
    clock.now = FIRST + RESTARTS.within / 2
    check.run_command = real_run(moment="later")
    later = by_key(await check.run())[f"unit:{LOOPING.name}"]
    rise = int(parse_show((SHOW / "later" / "flaky.txt").read_text())["NRestarts"])
    assert not later.ok
    assert (later.kind, later.urgency, later.owner) == (Kind.DOWN, Urgency.WARNING, LOOPING.owner)
    assert f"NRestarts rose by {rise} within {RESTARTS.within}" in later.evidence
    assert f"NRestarts={rise}" in later.evidence
    assert later.fingerprint == "restarting repeatedly"
    assert later.title == f"unit {LOOPING.name} is activating"


async def test_readings_further_apart_than_the_window_do_not_count_the_old_one():
    """At the recorded times the two readings are further apart than the window: the first has
    aged out, so no rise is seen (the counter is judged from the later reading alone)."""
    assert RESTARTS.within < LATER - FIRST
    clock = Clock(FIRST)
    check = UnitsCheck([LOOPING], RESTARTS, run=real_run(), clock=clock, **pace("units"))
    await check.run()
    clock.now = LATER
    check.run_command = real_run(moment="later")
    seen = by_key(await check.run())[f"unit:{LOOPING.name}"]
    assert "rose by" not in seen.evidence
    assert seen.fingerprint != "restarting repeatedly"


async def restarting(step, counts=None, unit="nginx"):
    """The recording read once per `step`, its NRestarts failure-injected to each count (the
    unit's ActiveState stays the recorded "active" throughout); the unit's last observation."""
    clock = Clock(T0)
    injected = {unit: {"NRestarts": "0"}}
    check = UnitsCheck(WATCHED, RESTARTS, run=real_run(injected), clock=clock, **pace("units"))
    for n in counts or range(RESTARTS.count + 1):
        injected[unit]["NRestarts"] = str(n)
        seen = by_key(await check.run())
        clock.now += step
    return seen[f"unit:{unit}"], check


async def test_a_unit_restarting_repeatedly_is_down_though_each_reading_sees_it_active():
    """A crash loop: systemd's NRestarts rising by the watch list's count within its window."""
    step = RESTARTS.within / (RESTARTS.count + 1)  # the count's restarts inside the window
    bad, _ = await restarting(step)
    assert "ActiveState=active" in bad.evidence
    assert not bad.ok
    assert (bad.kind, bad.urgency, bad.owner) == (Kind.DOWN, Urgency.CRITICAL, SERVICE.owner)
    assert bad.title == "unit nginx is restarting repeatedly"
    assert f"NRestarts rose by {RESTARTS.count} within {RESTARTS.within}" in bad.evidence


async def test_restarts_spread_wider_than_the_window_are_not_repeated():
    step = RESTARTS.within / (RESTARTS.count - 1)  # the oldest restart ages out of the window
    seen, _ = await restarting(step)
    assert seen.ok and seen.title == "unit nginx is active"


async def test_a_counter_that_falls_back_is_a_new_baseline():
    """A manual restart resets NRestarts to 0: the counts before it are not restarts now."""
    step = RESTARTS.within / (RESTARTS.count + 3)
    counts = [RESTARTS.count] * 2 + [0] + list(range(1, RESTARTS.count))
    seen, _ = await restarting(step, counts)
    assert seen.ok


async def test_a_loop_that_starts_after_the_counter_fell_back_is_still_caught():
    """The count before the reset is higher than any count after it: only a new baseline at the
    fall lets the loop after it show."""
    step = RESTARTS.within / (RESTARTS.count + 3)
    counts = [RESTARTS.count * 2, 0] + list(range(1, RESTARTS.count + 1))
    seen, _ = await restarting(step, counts)
    assert not seen.ok and seen.title == "unit nginx is restarting repeatedly"


async def test_a_unit_with_no_restart_counter_is_judged_on_its_state_alone():
    """The recorded timer has no NRestarts line."""
    assert "NRestarts" not in parse_show((SHOW / "runs.timer.txt").read_text())
    clock = Clock(T0)
    check = UnitsCheck([TIMER], RESTARTS, run=real_run(), clock=clock, **pace("units"))
    for _ in range(RESTARTS.count + 1):
        seen = by_key(await check.run())
        clock.now += RESTARTS.within / (RESTARTS.count + 1)
    assert seen[f"unit:{TIMER.name}"].ok


def test_a_restart_window_shorter_than_the_confirm_window_is_refused():
    """Restarts held in a window shorter than the units check's confirm window could never be
    confirmed."""
    within = pace("units")["confirm"].within
    short = Restarts(RESTARTS.count, within - timedelta(seconds=1))
    with pytest.raises(ValueError, match="restart"):
        UnitsCheck(WATCHED, short, **pace("units"))
    UnitsCheck(WATCHED, Restarts(RESTARTS.count, within), **pace("units"))


# ---- the restart window counts instants: the night the clocks go back, and forward -----------


async def counted(readings: list[tuple[datetime, int]]):
    """The recording of nginx read at each UTC instant (the clock gives its Eastern reading),
    its NRestarts failure-injected to each count; the last observation."""
    clock = Clock(T0)
    injected = {"nginx": {"NRestarts": "0"}}
    check = UnitsCheck([SERVICE], RESTARTS, run=real_run(injected), clock=clock, **pace("units"))
    for instant, count in readings:
        clock.now = instant.astimezone(NY)
        injected["nginx"]["NRestarts"] = str(count)
        seen = by_key(await check.run())
    return seen["unit:nginx"]


async def test_restarts_an_hour_back_do_not_count_after_the_clocks_go_back():
    """Restarts starting 01:35 EDT (2026-11-01), then a reading an hour later, at 01:35 EST less
    one gap: none of them is within the window, though the wall clock reads earlier than the
    last restart's."""
    start = datetime(2026, 11, 1, 5, 35, tzinfo=UTC)  # 01:35 EDT
    steps = RESTARTS.count - 1  # one short of a loop
    gap = RESTARTS.within / (RESTARTS.count + 1)  # every reading inside the window
    readings = [(start + n * gap, 10 + n) for n in range(steps + 1)]
    readings.append((start + timedelta(hours=1) - gap, 10 + steps))  # an hour on, past the window
    seen = await counted(readings)
    assert seen.ok and seen.title == "unit nginx is active"


async def test_restarts_across_the_skipped_hour_count_by_their_instants():
    """Half a window before 03:00 EDT (2026-03-08), then the count's restarts by 03:00 EDT: within
    the window, though the skipped hour makes the wall clock say an hour more."""
    half = RESTARTS.within / 2  # the two readings are within the window
    start = datetime(2026, 3, 8, 7, 0, tzinfo=UTC) - half  # a half window before 03:00 EDT
    seen = await counted([(start, 10), (start + half, 10 + RESTARTS.count)])
    assert not seen.ok and seen.title == "unit nginx is restarting repeatedly"
