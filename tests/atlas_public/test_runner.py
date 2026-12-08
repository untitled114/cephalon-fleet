"""The runner: due checks, confirmation before the store, and failing checks kept loud.

The checks are real ones on the recordings (a unit down is the recorded inactive `stopped`, a
unit up is the recorded active `nginx`); the scripted checks play back real observations, and the
failures (a hung read, a store error) are injected.
"""

import asyncio
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from atlas.checks.host import HostCheck
from atlas.checks.units import UnitsCheck
from atlas.checks.web import CertCheck, WatchedDomain, WatchedURL, WebCheck
from atlas.findings import Kind, Observation, Owner, Urgency
from atlas.runner import CheckFailed, Confirm, Runner, check_slot, confirm_for
from atlas.store import Store

from .helpers import MEMINFO, TREE, TREE_HASH, fake_statvfs, snapshot_observations, watched_unit
from .recorded import FIXTURES, RUNNER, pace, watch
from .test_report import RESTARTS, real_run

# The confirms, by what they are for, as the watch list gives them.
CONFIRM_UNITS = pace("units")["confirm"]
CONFIRM_SNAPSHOT = pace("snapshot")["confirm"]
CONFIRM_FACT = pace("certs")["confirm"]  # a fact: the certificates', ...
CONFIRM_FACT_READ = RUNNER["fact_read"]
FAILS = CONFIRM_UNITS.failures
WINDOW = CONFIRM_UNITS.within

EST = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 8, 9, 0, tzinfo=EST)
MIN = timedelta(minutes=1)
HOLD = WINDOW // MIN  # the recovery hold of a unit, in one-minute ticks

DOWN, UP = "stopped", "nginx"  # a recorded inactive unit, a recorded active one


def unit_obs(unit: str, active: bool | None = None) -> Observation:
    """An observation of a recorded unit; `active` overrides the recorded state (failure
    injection)."""
    text = (FIXTURES / "systemctl_show" / f"{unit}.txt").read_text()
    state = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    ok = state["ActiveState"] == "active" if active is None else active
    return Observation(
        check="unit_active",
        key=unit,
        ok=ok,
        kind=Kind.DOWN,
        urgency=Urgency.CRITICAL,
        owner=Owner.BOTS,
        title=f"{unit} is {state['ActiveState']}",
        evidence=f"ActiveState={state['ActiveState']} SubState={state['SubState']}",
        affects="the unit",
        first_check="systemctl status",
    )


class Script:
    """A check double: each run pops the next scripted outcome (observations or an exception)."""

    def __init__(
        self,
        outcomes,
        name="unit_active",
        interval=MIN,
        confirm=CONFIRM_UNITS,
        absence_means_ok=None,
        watches_production=None,
    ):
        self.name, self.interval, self.confirm = name, interval, confirm
        if absence_means_ok is not None:  # a check that never sets it means False
            self.absence_means_ok = absence_means_ok
        if watches_production is not None:  # a check that never says is taken as production
            self.watches_production = watches_production
        self.outcomes = list(outcomes)
        self.runs = 0

    async def run(self):
        self.runs += 1
        out = self.outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "atlas.db")


def cut_off(seconds: float) -> dict:
    """The runner's settings, its cut-off shortened so a hung check is cut off within the
    test."""
    return {**RUNNER, "cut_off": timedelta(seconds=seconds)}


def runner_for(store, *checks):
    return Runner(store, list(checks), clock=lambda: T0, **RUNNER)


def units_check(overrides=None, names=(UP,)):
    return UnitsCheck(
        [watched_unit(n) for n in names], RESTARTS, run=real_run(overrides), **pace("units")
    )


def test_the_units_confirm_is_a_real_window_and_a_fact_has_none():
    """What the tests below build on: failures within a window for the units and snapshot
    checks (the window holds its failures, one ok between them), none for a fact."""
    assert FAILS >= 2 and timedelta(0) < WINDOW and FAILS * MIN <= WINDOW
    assert CONFIRM_SNAPSHOT.failures >= 2 and CONFIRM_SNAPSHOT.within > timedelta(0)
    assert Confirm(1, timedelta(0)) == CONFIRM_FACT
    assert CONFIRM_FACT_READ.failures >= 2 and CONFIRM_FACT_READ.within > timedelta(0)


async def test_one_failure_is_not_a_problem_yet(store):
    check = Script([[unit_obs(DOWN)]])
    changes = await runner_for(store, check).tick(T0)
    assert store.open_findings() == []
    assert changes == []


async def test_failures_within_the_window_confirm(store):
    check = Script([[unit_obs(DOWN)]] * (FAILS + 1))
    runner = runner_for(store, check)
    for step in range(FAILS - 1):
        assert await runner.tick(T0 + step * MIN) == []
    assert await runner.tick(T0 + (FAILS - 1) * MIN) == ["opened"]
    assert [f.key for f in store.open_findings()] == [DOWN]
    assert await runner.tick(T0 + FAILS * MIN) == ["still_open"]


async def test_failures_spread_beyond_the_window_do_not_confirm(store):
    check = Script([[unit_obs(DOWN)]] * FAILS)
    runner = runner_for(store, check)
    for step in range(FAILS):
        assert await runner.tick(T0 + step * (WINDOW + MIN)) == []
    assert store.open_findings() == []


async def test_a_recovery_inside_the_window_sends_nothing(store):
    """One blip (a failure with oks around it) never reaches the store."""
    bad, good = unit_obs(DOWN), unit_obs(DOWN, active=True)
    check = Script([[good], [bad], [good], [good], [good]])
    runner = runner_for(store, check)
    changes = []
    for step in range(5):
        changes += await runner.tick(T0 + step * MIN)
    assert store.open_findings() == []
    assert store.find("unit_active", DOWN) is None
    assert "opened" not in changes
    assert [ok for _, ok in store.history("unit_active", T0)] == [True] * 4


async def test_oks_between_failures_do_not_reset_the_count(store):
    """Failures count within the sliding window whatever oks fall between."""
    bad, good = unit_obs(DOWN), unit_obs(DOWN, active=True)
    check = Script([[bad]] * (FAILS - 1) + [[good], [bad]])
    runner = runner_for(store, check)
    for step in range(FAILS - 1):
        assert await runner.tick(T0 + step * MIN) == []
    await runner.tick(T0 + (FAILS - 1) * MIN)  # the ok between them
    # the confirming failure falls FAILS minutes in, the window's edge, with an ok between
    assert await runner.tick(T0 + FAILS * MIN) == ["opened"]
    assert [f.key for f in store.open_findings()] == [DOWN]


async def test_failures_that_age_out_of_the_window_do_not_count(store):
    bad, good = unit_obs(DOWN), unit_obs(DOWN, active=True)
    outcomes = [[bad]] * (FAILS - 1) + [[good]] * HOLD + [[bad]]
    check = Script(outcomes)
    runner = runner_for(store, check)
    changes = []
    for step in range(len(outcomes)):
        changes += await runner.tick(T0 + step * MIN)
    # the last failure comes a minute past the window of the one before it
    assert "opened" not in changes and store.open_findings() == []


async def test_an_open_finding_recovers_only_once_ok_holds_for_the_window(store):
    """Recovery hysteresis: an ok held for the confirm window with no failure in it recovers the
    finding; a failure inside the hold starts it over."""
    bad, good = unit_obs(DOWN), unit_obs(DOWN, active=True)
    outcomes = [[bad]] * FAILS + [[good]] * (HOLD - 1) + [[bad]] + [[good]] * (HOLD + 1)
    runner = runner_for(store, Script(outcomes))
    changes = [await runner.tick(T0 + step * MIN) for step in range(len(outcomes))]
    opened = FAILS - 1
    assert changes[opened] == ["opened"]
    first_ok = FAILS
    # ok, but not yet for the whole window
    assert changes[first_ok : first_ok + HOLD - 1] == [["held"]] * (HOLD - 1)
    blip = first_ok + HOLD - 1
    # one failure: it starts the hold over, and with the failures before it inside the window it
    # is confirmed again when the confirm needs no more than two
    assert changes[blip] == (["still_open"] if FAILS <= 2 else [])
    assert changes[blip + 1 : blip + 1 + HOLD] == [["held"]] * HOLD
    assert changes[-1] == ["recovered"]  # ok from the blip's next minute for the whole window
    found = store.find("unit_active", DOWN)
    assert found.status == "recovered" and found.recovered_at == T0 + (len(outcomes) - 1) * MIN
    # the held oks are still readings: the history knows the unit answered
    readings = [ok for _, ok in store.history("unit_active", T0 + first_ok * MIN)]
    assert readings.count(True) == 2 * HOLD


async def test_a_fact_recovers_at_the_first_ok(store):
    """A Confirm with `within` 0 (a fact) has no window to hold: the first ok recovers."""
    bad, good = unit_obs(DOWN), unit_obs(DOWN, active=True)
    runner = runner_for(store, Script([[bad], [good]], confirm=CONFIRM_FACT))
    assert await runner.tick(T0) == ["opened"]
    assert await runner.tick(T0 + MIN) == ["recovered"]


async def test_a_fact_check_confirms_on_the_first_failure(store):
    check = Script([[unit_obs(DOWN)]], confirm=CONFIRM_FACT)
    assert await runner_for(store, check).tick(T0) == ["opened"]


async def test_a_check_that_cannot_read_is_a_down_finding_not_ok(store):
    check = Script(
        [CheckFailed("systemctl show")] * FAILS + [[], []],
        confirm=CONFIRM_UNITS,
        watches_production=False,
    )
    runner = runner_for(store, check)
    for step in range(FAILS - 1):
        assert await runner.tick(T0 + step * MIN) == []
    assert await runner.tick(T0 + (FAILS - 1) * MIN) == ["opened"]
    finding = store.find("unit_active", check_slot("unit_active"))
    assert finding.kind is Kind.DOWN
    assert finding.urgency is Urgency.WARNING
    assert finding.owner == Owner.BOTS
    assert finding.title == "check unit_active cannot read systemctl show"
    assert finding.evidence == "systemctl show"
    assert finding.key == "unit_active::check"
    # Running cleanly again recovers it, once clean runs have held for the window.
    assert await runner.tick(T0 + FAILS * MIN) == ["held"]
    assert await runner.tick(T0 + (FAILS + HOLD) * MIN) == ["recovered"]
    assert store.open_findings() == []


@pytest.mark.parametrize(
    "production, urgency",
    [(True, Urgency.CRITICAL), (False, Urgency.WARNING), (None, Urgency.CRITICAL)],
    ids=["watches_production", "watches_no_production", "does_not_say"],
)
async def test_cannot_read_is_critical_for_a_check_that_watches_production(
    store, production, urgency
):
    """Atlas blind to production must page; a check that does not say is taken
    as watching it (a warning that could become critical is critical)."""
    check = Script(
        [CheckFailed("systemctl show")] * FAILS,
        confirm=CONFIRM_UNITS,
        watches_production=production,
    )
    runner = runner_for(store, check)
    for step in range(FAILS):
        await runner.tick(T0 + step * MIN)
    assert store.find("unit_active", check_slot("unit_active")).urgency is urgency


async def test_a_clean_run_records_nothing_for_a_check_that_never_failed(store):
    check = Script([[unit_obs(UP)]])
    assert await runner_for(store, check).tick(T0) == ["none"]


async def test_a_check_that_raises_anything_else_is_recorded_not_swallowed(store, caplog):
    boom = KeyError("ActiveState")
    check = Script([boom] * FAILS, confirm=CONFIRM_UNITS)
    runner = runner_for(store, check)
    with caplog.at_level(logging.ERROR, logger="atlas.runner"):
        for step in range(FAILS - 1):
            await runner.tick(T0 + step * MIN)
        assert await runner.tick(T0 + (FAILS - 1) * MIN) == ["opened"]
    finding = store.find("unit_active", check_slot("unit_active"))
    assert finding.title == "check unit_active failed: KeyError"
    assert finding.kind is Kind.DOWN and finding.owner == Owner.BOTS
    assert "KeyError" in caplog.text and "test_runner.py" in caplog.text


async def test_one_failing_check_does_not_stop_the_others(store):
    broken = Script([RuntimeError("x")], name="broken")
    fine = Script([[unit_obs(DOWN)]], confirm=CONFIRM_FACT)
    changes = await runner_for(store, broken, fine).tick(T0)
    assert fine.runs == 1
    assert changes == ["opened"]


async def test_checks_run_on_their_own_intervals(store):
    fast = Script([[unit_obs(UP)]] * 6, name="fast", interval=MIN)
    slow = Script([[unit_obs(UP)]] * 6, name="slow", interval=5 * MIN, confirm=CONFIRM_FACT)
    runner = runner_for(store, fast, slow)
    for step in range(6):
        await runner.tick(T0 + step * MIN)
    assert fast.runs == 6
    assert slow.runs == 2  # the first tick, then once 5 minutes have elapsed


@pytest.mark.parametrize(
    "failure",
    [CheckFailed("systemctl show"), KeyError("ActiveState")],
    ids=["cannot_read", "raises"],
)
async def test_a_clean_run_between_failed_runs_does_not_reset_the_count(store, failure):
    """A check that fails to run as often as its confirm needs, within the window,
    cannot read, a clean run between those failures or not."""
    check = Script([failure] * (FAILS - 1) + [[], failure], confirm=CONFIRM_UNITS)
    runner = runner_for(store, check)
    changes = []
    for step in range(FAILS + 1):
        changes += await runner.tick(T0 + step * MIN)
    assert changes == ["opened"]
    assert [f.key for f in store.open_findings()] == [check_slot("unit_active")]


async def test_one_failed_run_among_clean_ones_opens_nothing(store):
    check = Script([[], CheckFailed("systemctl show"), [], []], confirm=CONFIRM_UNITS)
    runner = runner_for(store, check)
    for step in range(4):
        await runner.tick(T0 + step * MIN)
    assert store.open_findings() == []


async def test_an_ordinary_finding_on_the_check_name_is_not_the_cannot_run_slot(store):
    own = Observation(**{**unit_obs(DOWN).__dict__, "key": "unit_active"})
    check = Script([[own], [], [own]], confirm=CONFIRM_FACT)
    runner = runner_for(store, check)
    assert await runner.tick(T0) == ["opened"]
    assert await runner.tick(T0 + MIN) == []
    assert await runner.tick(T0 + 2 * MIN) == ["still_open"]
    assert [f.key for f in store.open_findings()] == ["unit_active"]


async def test_a_real_failure_does_not_recover_the_cannot_run_finding(store):
    real = unit_obs(DOWN)
    failed = CheckFailed("systemctl show")
    reads = CONFIRM_FACT_READ.failures
    check = Script([failed] * reads + [[real]], confirm=CONFIRM_FACT)
    runner = runner_for(store, check)
    for step in range(reads - 1):
        assert await runner.tick(T0 + step * MIN) == []
    # a fact's read slot confirms on the runner's fact-read confirm
    assert await runner.tick(T0 + (reads - 1) * MIN) == ["opened"]
    # The same run reports the real failure and holds the cannot-run slot, each on its own key.
    assert await runner.tick(T0 + reads * MIN) == ["opened", "held"]
    assert [f.key for f in store.open_findings()] == [check_slot("unit_active"), DOWN]


async def test_a_fact_checks_read_slot_confirms_on_its_own_confirm():
    """A fact check's cannot-read slot takes the fact-read confirm when the check
    runs often enough to meet it; a fact check run seldom keeps its own; others keep theirs."""
    often = CONFIRM_FACT_READ.within / (CONFIRM_FACT_READ.failures - 1)  # just often enough
    deploys = Script([], name="deploys", interval=often, confirm=CONFIRM_FACT)
    slot = check_slot(deploys.name)
    assert confirm_for(deploys, slot, CONFIRM_FACT_READ) == CONFIRM_FACT_READ
    assert confirm_for(deploys, "tree:/opt", CONFIRM_FACT_READ) == CONFIRM_FACT
    certs = Script([], name="certs", interval=pace("certs")["interval"], confirm=CONFIRM_FACT)
    assert certs.interval > often
    assert confirm_for(certs, check_slot("certs"), CONFIRM_FACT_READ) == CONFIRM_FACT
    units = Script([], confirm=CONFIRM_UNITS)
    assert confirm_for(units, slot, CONFIRM_FACT_READ) == CONFIRM_UNITS


async def test_a_secret_in_an_exception_message_never_reaches_evidence_or_logs(store, caplog):
    name, value = TREE, TREE_HASH  # a real path and a real hash standing in for a secret
    reads = CONFIRM_FACT_READ.failures
    check = Script([RuntimeError(f"{name} contains {value}")] * reads, confirm=CONFIRM_FACT)
    with caplog.at_level(logging.DEBUG, logger="atlas.runner"):
        runner = runner_for(store, check)
        for step in range(reads - 1):
            await runner.tick(T0 + step * MIN)
        assert await runner.tick(T0 + (reads - 1) * MIN) == ["opened"]
    finding = store.find("unit_active", check_slot("unit_active"))
    assert value not in finding.evidence and value not in finding.title
    assert value not in caplog.text and name not in caplog.text
    assert "RuntimeError" in finding.evidence and "RuntimeError" in caplog.text


def test_a_confirm_that_can_never_be_met_is_refused(store):
    # FAILS failures within the window need a check at least this often.
    often = WINDOW / (FAILS - 1)
    check = Script([], name="units", interval=often + timedelta(seconds=1), confirm=CONFIRM_UNITS)
    with pytest.raises(ValueError, match="units"):
        Runner(store, [check], clock=lambda: T0, **RUNNER)
    Runner(store, [Script([], interval=often, confirm=CONFIRM_UNITS)], lambda: T0, **RUNNER)


def test_the_snapshot_confirmation_is_reachable_at_its_interval(store):
    check = Script([[unit_obs(DOWN)]], name="snapshot", **pace("snapshot"))
    # a snapshot finding must be able to confirm at the check's own interval: the runner
    # refuses a check whose confirm can never be met, and building the runner is the proof
    runner = runner_for(store, check)
    assert runner.checks == [check]


# Real observations of the recorded snapshot, the journal injected past its cap: the exited
# `batch` container is the problem, the running ones are fine (a container that is not running
# well and one that is).


def container_obs(tmp_path, name: str, ok: bool) -> Observation:
    """A real observation of one recorded container (failure injection: `ok` False reads it as
    not running well)."""
    seen = snapshot_observations(tmp_path)[f"container:{name}"]
    return Observation(**{**seen.__dict__, "ok": ok})


@pytest.fixture
def bad(tmp_path):
    return container_obs(tmp_path, "batch", False)


@pytest.fixture
def other(tmp_path):
    return container_obs(tmp_path, "web", True)


async def test_a_finding_the_check_stops_reporting_recovers_when_absence_means_ok(
    store, bad, other
):
    check = Script(
        [[bad, other], [other]], name="snapshot", interval=2 * MIN, confirm=CONFIRM_FACT,
        absence_means_ok=True,
    )  # fmt: skip
    runner = runner_for(store, check)
    assert await runner.tick(T0) == ["opened", "none"]
    assert await runner.tick(T0 + 2 * MIN) == ["none", "recovered"]
    assert store.open_findings() == []


@pytest.mark.parametrize("flag", [False, None])
async def test_nothing_recovers_by_absence_unless_the_check_says_so(store, bad, flag):
    check = Script(
        [[bad], []], name="snapshot", interval=2 * MIN, confirm=CONFIRM_FACT,
        absence_means_ok=flag,
    )  # fmt: skip
    runner = runner_for(store, check)
    await runner.tick(T0)
    assert await runner.tick(T0 + 2 * MIN) == []
    assert len(store.open_findings()) == 1


async def test_the_cannot_run_slot_is_never_recovered_by_absence(store):
    name = "snapshot"
    reads = CONFIRM_FACT_READ.failures
    step = 2 * MIN
    held_ticks = CONFIRM_FACT_READ.within // step  # clean runs inside the hold
    check = Script(
        [CheckFailed("the snapshot file")] * reads + [[]] * (held_ticks + 1), name=name,
        interval=step, confirm=CONFIRM_FACT, absence_means_ok=True,
    )  # fmt: skip
    runner = runner_for(store, check)
    for n in range(reads):
        await runner.tick(T0 + n * step)
    assert store.find(name, check_slot(name)).status == "open"
    # Clean runs recover it through its own path (once, after the hold), never as an absent key.
    held = [await runner.tick(T0 + n * step) for n in range(reads, reads + held_ticks)]
    assert held == [["held"]] * held_ticks
    assert await runner.tick(T0 + reads * step + CONFIRM_FACT_READ.within) == ["recovered"]


async def test_absence_only_clears_the_findings_of_the_check_that_ran(store, bad):
    mine = Script(
        [[bad], []],
        name="snapshot",
        interval=2 * MIN,
        confirm=CONFIRM_FACT,
        absence_means_ok=True,
    )
    down = unit_obs(DOWN, active=False)
    theirs = Script([[down], [down]], confirm=CONFIRM_FACT)
    runner = runner_for(store, mine, theirs)
    await runner.tick(T0)
    await runner.tick(T0 + 2 * MIN)
    assert [f.check for f in store.open_findings()] == ["unit_active"]


async def test_an_accepted_finding_clears_by_absence_silently(store, bad):
    check = Script(
        [[bad], []], name="snapshot", interval=2 * MIN, confirm=CONFIRM_FACT,
        absence_means_ok=True,
    )  # fmt: skip
    runner = runner_for(store, check)
    await runner.tick(T0)
    found = store.find("snapshot", bad.key)
    store.accept(found.id, "known", T0)
    assert await runner.tick(T0 + 2 * MIN) == ["none"]
    assert store.find("snapshot", bad.key).status == "recovered"


@pytest.fixture
def unseen(tmp_path):
    return container_obs(tmp_path, "blinker", False)  # failure-injected: not running well


async def test_a_prefix_the_check_could_not_see_is_never_cleared_by_absence(store, bad, unseen):
    check = Script(
        [[bad, unseen], []], name="snapshot", interval=2 * MIN, confirm=CONFIRM_FACT,
        absence_means_ok=True,
    )  # fmt: skip
    check.unknown_prefixes = {unseen.key}
    runner = runner_for(store, check)
    await runner.tick(T0)
    await runner.tick(T0 + 2 * MIN)
    assert [f.key for f in store.open_findings()] == [unseen.key]


def watched_url() -> WatchedURL:
    """The first URL of the watch list, as it gives it."""
    return WatchedURL(**watch()["urls"][0])


async def test_a_check_that_never_answers_is_cut_off_and_the_others_still_record(store):
    """Two real checks in one tick: the web check's fetch never answers (an awaitable that
    never completes), the units check reads the recorded systemctl output."""

    async def never_answers(url, timeout_s):
        await asyncio.Event().wait()

    hung = WebCheck([watched_url()], never_answers, **pace("web"))
    units = units_check()
    runner = Runner(store, [hung, units], clock=lambda: T0, **cut_off(1))
    ticking = asyncio.create_task(runner.tick_changes(T0))
    for _ in range(50):  # the units check records while the web check still waits
        if store.history("units", T0 - MIN):
            break
        await asyncio.sleep(0.01)
    assert store.history("units", T0 - MIN) == [(T0, True)]
    assert not ticking.done()
    done, _ = await asyncio.wait({ticking}, timeout=5)
    assert ticking in done
    changes = ticking.result()
    # one hung read is not yet a finding (it needs its confirm's failures)
    assert [(c.check, c.change) for c in changes] == [("units", "none")]
    for n in range(1, hung.confirm.failures - 1):
        await runner.tick_changes(T0 + n * hung.interval)
    again = await runner.tick_changes(T0 + (hung.confirm.failures - 1) * hung.interval)
    assert ("web", "opened") in [(c.check, c.change) for c in again]
    cut = store.find("web", check_slot("web"))
    assert cut.status == "open"
    assert cut.title == "check web cannot read its source in time (no answer within 0:00:01)"


async def test_a_checks_own_timeout_is_an_ordinary_failure_not_the_cut_off(store):
    """A TimeoutError the check raises itself (well inside the cut-off) keeps its type."""
    reads = CONFIRM_FACT_READ.failures
    check = Script([TimeoutError()] * reads, confirm=CONFIRM_FACT)
    runner = runner_for(store, check)
    for step in range(reads - 1):
        await runner.tick(T0 + step * MIN)
    assert await runner.tick(T0 + (reads - 1) * MIN) == ["opened"]
    finding = store.find("unit_active", check_slot("unit_active"))
    assert finding.title == "check unit_active failed: TimeoutError"


def blocked_cert(threads, release):
    """The real certificate check, its read injected to block in its thread until released."""
    certs = json.loads((FIXTURES / "certs.json").read_text())
    rule = watch()["certs"]
    domain = WatchedDomain(**rule["domains"][0])

    def reader(domain, timeout_s):
        threads.append(threading.current_thread().name)
        release.wait(10)
        return certs[domain]["notAfter"]

    return CertCheck(
        [domain],
        rule["warn_days"],
        rule["crit_days"],
        rule["timeout_s"],
        reader=reader,
        clock=lambda: T0,
        **pace("certs"),
    )


async def until_not_late(runner):
    for _ in range(200):
        if not runner.late():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the late run never ended")


async def test_a_cut_off_run_is_never_started_again_while_its_thread_still_runs(store):
    """The real certificate read, injected to block in its thread past the cut-off (a
    threading.Event the test releases), next to the units check on the recordings."""
    release, threads = threading.Event(), []
    certs = blocked_cert(threads, release)
    runner = Runner(store, [certs, units_check()], clock=lambda: T0, **cut_off(0.2))
    slot = check_slot("certs")
    try:
        first = await runner.tick_changes(T0)
        assert ("certs", slot, "opened") in [(c.check, c.key, c.change) for c in first]
        # a tick inside the check's interval folds nothing for it; the due tick folds
        inside = await runner.tick_changes(T0 + MIN)
        assert "certs" not in [c.check for c in inside] and len(threads) == 1
        due = await runner.tick_changes(T0 + certs.interval)
        assert ("certs", slot, "still_open") in [(c.check, c.key, c.change) for c in due]
        assert store.find("certs", slot).title.endswith("(no answer within 0:00:00.200000)")
        assert len(threads) == 1  # no second thread while the first still runs
        assert runner.late() == ["certs"]
        assert len(store.history("units", T0)) == 3  # units recorded at every tick
    finally:
        release.set()
    await until_not_late(runner)
    assert runner.late() == []
    await runner.tick_changes(T0 + 2 * certs.interval)  # due again: a fresh run, it reads
    assert len(threads) == 2 and store.find("certs", slot).status == "recovered"


async def test_a_late_checks_fold_that_fails_orphans_no_other_check(store, monkeypatch):
    """A late check whose fold hits a store error (injected) between two real due checks:
    both still run and record in that tick."""
    host_rule = watch()["host"]
    threads, release = [], threading.Event()
    # the thresholds moved past the recorded usage, so every reading is a clean one to count
    host = HostCheck(
        host_rule["mounts"], 99, 99, 99, statvfs=fake_statvfs(), meminfo=MEMINFO, **pace("host")
    )
    runner = Runner(
        store,
        [units_check(), blocked_cert(threads, release), host],
        clock=lambda: T0,
        **cut_off(0.2),
    )
    later = T0 + blocked_cert([], release).interval  # every check is due; the certificate one late
    try:
        await runner.tick_changes(T0)
        real_record = store.record

        def record(obs, at, **kwargs):
            if obs.check == "certs":
                raise sqlite3.OperationalError("database is locked")
            return real_record(obs, at, **kwargs)

        monkeypatch.setattr(store, "record", record)
        try:
            await runner.tick_changes(later)
            outcome = "no error"
        except sqlite3.OperationalError:
            outcome = "the fold's error, raised once every check had run"
        assert store.history("units", later) == [(later, True)]
        assert len(store.history("host", later)) == len(host_rule["mounts"]) + 1  # mounts + memory
        assert outcome == "the fold's error, raised once every check had run"
    finally:
        release.set()


async def test_a_late_check_folds_only_when_due_so_its_confirm_holds(store):
    """The host check on the recorded disk readings, its read injected to hang: ticks inside
    its interval fold nothing, and its confirm counts hung intervals, not hung ticks: one
    hung interval does not open the finding, as many as its confirm needs do."""
    host_rule = watch()["host"]
    release = threading.Event()

    def blocked(mount):
        release.wait(10)
        return fake_statvfs()(mount)

    host = HostCheck(
        host_rule["mounts"],
        host_rule["disk_warn_pct"],
        host_rule["disk_crit_pct"],
        host_rule["mem_warn_pct"],
        statvfs=blocked,
        meminfo=MEMINFO,
        **pace("host"),
    )
    failures, interval = host.confirm.failures, host.interval
    assert failures >= 2 and (failures - 1) * interval <= host.confirm.within
    runner = Runner(store, [host], clock=lambda: T0, **cut_off(0.2))
    slot = check_slot("host")
    try:
        for n in range(failures - 1):
            await runner.tick_changes(T0 + n * interval)  # a hung interval
            for minute in range(1, interval // MIN):  # ticks inside its interval fold nothing
                assert await runner.tick_changes(T0 + n * interval + minute * MIN) == []
        assert store.find("host", slot) is None  # not yet: one short of its confirm
        await runner.tick_changes(T0 + (failures - 1) * interval)  # due again, still hung
        assert store.find("host", slot).status == "open"
    finally:
        release.set()


async def test_a_late_run_that_ends_lets_the_check_run_fresh_at_the_next_tick(store):
    threads, release = [], threading.Event()
    runner = Runner(store, [blocked_cert(threads, release)], clock=lambda: T0, **cut_off(0.2))
    slot = check_slot("certs")
    await runner.tick_changes(T0)
    cut = store.find("certs", slot)
    assert cut.status == "open" and cut.title.endswith("(no answer within 0:00:00.200000)")
    release.set()
    await until_not_late(runner)
    await runner.tick_changes(T0 + MIN)  # the next tick, not a whole interval on
    assert len(threads) == 2
    assert store.find("certs", slot).status == "recovered"


# ---- time is counted in instants, not Eastern wall-clock time ----------------------------

UTC = timezone.utc
# 2026-11-01 is the fall-back night: 01:00 to 01:59 Eastern happens twice (EDT, then EST).
BEFORE_FALL_BACK = datetime(2026, 11, 1, 5, 58, tzinfo=UTC)  # 01:58 EDT


def eastern(instant: datetime) -> datetime:
    """The Eastern reading of a UTC instant, as Atlas's clock gives it."""
    return instant.astimezone(EST)


async def test_a_one_minute_check_runs_every_minute_through_the_repeated_hour(store):
    """Ticks every 30 seconds from 01:58 EDT to 01:05 EST: the check is due once a minute by
    the instants, though the wall clock goes from 01:59 back to 01:00."""
    good = unit_obs(UP)
    check = Script([[good]] * 20)
    runner = runner_for(store, check)
    for half_minutes in range(16):
        await runner.tick(eastern(BEFORE_FALL_BACK + half_minutes * timedelta(seconds=30)))
    assert check.runs == 8  # 01:58 EDT, 01:59 EDT, then 01:00 to 01:05 EST


async def test_failures_an_hour_apart_in_the_repeated_hour_do_not_confirm(store):
    """The failures start at 01:58 EDT, each a minute on, and the last comes an hour later by
    the instants, at the same wall-clock time as the one before it (01:58 + the minutes, EST):
    by the wall clock they fall together, by the instants they do not."""
    bad = unit_obs(DOWN)
    check = Script([[bad]] * FAILS)
    runner = runner_for(store, check)
    offsets = [n * MIN for n in range(FAILS - 1)] + [(FAILS - 2) * MIN + 60 * MIN]
    changes = []
    for offset in offsets:
        changes += await runner.tick(eastern(BEFORE_FALL_BACK + offset))
    wall = [f"{eastern(BEFORE_FALL_BACK + o):%H:%M}" for o in offsets]
    assert wall[-1] == wall[-2]  # the wall clock cannot tell the last two apart
    assert check.runs == FAILS
    assert changes == [] and store.open_findings() == []


async def test_a_recovery_hold_in_the_repeated_hour_is_counted_in_instants(store):
    """Down before the night, ok from 01:58 EDT: held for the window by the instants, though the
    wall clock reads an hour earlier when it ends."""
    bad, good = unit_obs(DOWN), unit_obs(DOWN, active=True)
    check = Script([[bad]] * FAILS + [[good]] * (HOLD + 1))
    runner = runner_for(store, check)
    for minutes in range(-10, -10 + FAILS):
        await runner.tick(eastern(BEFORE_FALL_BACK + minutes * MIN))
    assert [f.key for f in store.open_findings()] == [DOWN]
    changes = []
    ends = eastern(BEFORE_FALL_BACK + HOLD * MIN)
    for minutes in range(HOLD + 1):
        changes += await runner.tick(eastern(BEFORE_FALL_BACK + minutes * MIN))
    assert changes == ["held"] * HOLD + ["recovered"]
    assert ends.hour == 1 and ends < eastern(BEFORE_FALL_BACK)  # the clock went backwards


async def test_a_run_whose_record_fails_runs_again_at_the_next_tick(store, monkeypatch):
    """A long-interval check's change hits a store error (injected) on its first record: the
    next tick, 30 seconds later, runs it again and records the change, not an interval on."""
    bad = unit_obs(DOWN)
    check = Script([[bad]] * 2, interval=pace("certs")["interval"], confirm=CONFIRM_FACT)
    runner = runner_for(store, check)
    real_record = store.record
    failures = [sqlite3.OperationalError("database is locked")]

    def record(obs, at, **kwargs):
        if failures:
            raise failures.pop()
        return real_record(obs, at, **kwargs)

    monkeypatch.setattr(store, "record", record)
    with pytest.raises(sqlite3.OperationalError):
        await runner.tick(T0)
    assert await runner.tick(T0 + timedelta(seconds=30)) == ["opened"]
    assert check.runs == 2


async def test_a_fact_checks_read_failures_confirm_on_the_runners_fact_read(store):
    """The runner is given its fact-read Confirm: with the watch list's, the failed reads of a
    fact check it names confirm its cannot-read finding; with one asking for one more failure
    in a longer window, they confirm one read later."""
    reads, within = CONFIRM_FACT_READ.failures, CONFIRM_FACT_READ.within
    interval = within / (reads - 1)  # often enough to meet it
    stricter = Confirm(reads + 1, within + interval)
    for fact_read, opens_at in ((CONFIRM_FACT_READ, reads), (stricter, reads + 1)):
        db = Store(store.path.with_name(f"read-{opens_at}.db"))
        check = Script([CheckFailed("the runs table")] * opens_at, interval=interval,
                       confirm=CONFIRM_FACT)  # fmt: skip
        runner = Runner(db, [check], clock=lambda: T0, **{**RUNNER, "fact_read": fact_read})
        changes = [await runner.tick(T0 + n * interval) for n in range(opens_at)]
        assert changes == [[]] * (opens_at - 1) + [["opened"]]


async def test_runs_whose_record_fails_do_not_count_their_failures_twice(store, monkeypatch):
    """The recorded nginx down (failure-injected) and the recorded cron up, one units check. The
    ok record of cron hits a store error twice: the tick task crashes and is run again 5
    seconds, then 30 seconds later. Each re-run replaces the run that failed, so nginx's one
    failure stays one, and it does not open early."""
    units = units_check(
        {"nginx": {"ActiveState": "failed", "SubState": "failed"}}, names=("nginx", "cron")
    )
    runner = Runner(store, [units], clock=lambda: T0, **RUNNER)
    real_record, locked = store.record, [sqlite3.OperationalError("database is locked")] * 2

    def record(obs, at, **kwargs):
        if obs.key == "unit:cron" and locked:
            raise locked.pop()
        return real_record(obs, at, **kwargs)

    monkeypatch.setattr(store, "record", record)
    for seconds in (0, 5):
        with pytest.raises(sqlite3.OperationalError):
            await runner.tick(T0 + timedelta(seconds=seconds))
    first = T0 + timedelta(seconds=35)
    assert await runner.tick(first) == ["none"]  # cron only: nginx's first failure
    assert store.find("units", "unit:nginx") is None
    for n in range(1, FAILS - 1):  # the failures before the confirming one
        await runner.tick(first + n * units.interval)
        assert store.find("units", "unit:nginx") is None
    assert "opened" in await runner.tick(first + (FAILS - 1) * units.interval)  # the confirming


async def test_a_run_whose_record_fails_leaves_the_recovery_hold_as_it_was(store, monkeypatch):
    """The recorded stopped unit confirmed down (failure-injected), then ok from the next
    minute. The next run reads it down (failure-injected) and then fails on a store error
    recording the recorded nginx: that run is done again 5 seconds later and reads ok, so the
    hold still counts from the first ok and the finding recovers when the window has passed."""
    bad, good = unit_obs(DOWN), unit_obs(DOWN, active=True)
    other = unit_obs(UP)
    check = Script([[bad, other]] * FAILS + [[good, other], [bad, other]] + [[good, other]] * HOLD)
    runner = runner_for(store, check)
    for minute in range(FAILS + 1):  # down, then the first ok
        await runner.tick(T0 + minute * MIN)
    real_record, locked = store.record, [sqlite3.OperationalError("database is locked")]

    def record(obs, at, **kwargs):
        if obs.key == UP and locked:
            raise locked.pop()
        return real_record(obs, at, **kwargs)

    monkeypatch.setattr(store, "record", record)
    blip = T0 + (FAILS + 1) * MIN
    with pytest.raises(sqlite3.OperationalError):
        await runner.tick(blip)
    redone = blip + timedelta(seconds=5)
    await runner.tick(redone)
    for extra in range(2, HOLD):  # the next runs fall a minute after the redone one
        await runner.tick(T0 + (FAILS + extra) * MIN + timedelta(seconds=5))
    assert "recovered" in await runner.tick(T0 + (FAILS + HOLD) * MIN + timedelta(seconds=5))


# 2026-03-08 is the spring-forward night: 02:00 to 02:59 Eastern does not happen.
BEFORE_SPRING_FORWARD = datetime(2026, 3, 8, 6, 58, tzinfo=UTC)  # 01:58 EST


async def test_failures_a_minute_apart_across_the_skipped_hour_confirm(store):
    """The last failure at 03:00 EDT, the ones before it a minute apart at 01:59 EST and
    earlier: a minute apart as instants, though the wall clock says an hour more. They confirm."""
    bad = unit_obs(DOWN)
    check = Script([[bad]] * FAILS)
    runner = runner_for(store, check)
    changes = []
    for minutes in range(3 - FAILS, 3):
        changes += await runner.tick(eastern(BEFORE_SPRING_FORWARD + minutes * MIN))
    assert f"{eastern(BEFORE_SPRING_FORWARD + 2 * MIN):%H:%M %Z}" == "03:00 EDT"
    assert check.runs == FAILS and changes == ["opened"]
