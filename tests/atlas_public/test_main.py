"""python -m atlas: the three supervised tasks, the DMs a tick queues, and the morning digest.

The checks run on the recordings (systemctl show, the snapshot, statvfs, the certificate dates,
the recorded scoreboard). Crashes are injected, the clock and the sleeps are code doubles, and
the Discord client is a double as in the client tests: no network, no real Discord. Every pace
and every count is read from the test watch list (watch.yaml).
"""

import asyncio
import copy
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
from datetime import datetime, time, timedelta, timezone
from fractions import Fraction

import discord
import pytest

import atlas.__main__ as app
from atlas.__main__ import (
    EXECUTOR_PREFIX,
    EXECUTOR_WORKERS,
    Atlas,
    Supervisor,
    configure_logging,
    main,
    next_digest,
    serve,
)
from atlas.checks import build_checks
from atlas.checks.deploys import DeploysCheck
from atlas.checks.host import HostCheck
from atlas.checks.units import UnitsCheck
from atlas.checks.web import CertCheck, WatchedDomain, WebCheck
from atlas.findings import Urgency
from atlas.outbox import Outbox
from atlas.report import SHADOW, critical_text, recovery_text
from atlas.runner import Confirm
from atlas.store import EST, Store

from .helpers import (
    MAX_AGE,
    MEMINFO,
    PASSWORD,
    SNAPSHOT,
    STATVFS,
    TAKEN,
    TOKEN,
    Channel,
    build_findings,
    changed,
    env_for,
    fake_statvfs,
    problems,
    settings_for,
    snapshot_check,
    watch_file,
    watched_unit,
)
from .recorded import (
    FIXTURES,
    FLEET_STALE,
    MISSING_FINDING_ID,
    OUTBOX_BACKOFF,
    OWNER_ID,
    RUNNER,
    SUPERVISOR,
    pace,
    scoreboard,
    watch,
)
from .test_discord_client import make_client
from .test_outbox import long_real_text
from .test_report import (
    GAMES_LINE,
    OWNERS,
    RESTARTS,
    SNAPSHOT_FAILURES,
    UNIT_FAILURES,
    World,
    real_run,
    snapshot_findings,
    weekly_world,
)

UTC = timezone.utc
MIN = timedelta(minutes=1)
LISTED = watch()
BOARD = json.dumps(scoreboard())
BOARD_URL = LISTED["espn"]["scoreboard_url"]
CERTS = json.loads((FIXTURES / "certs.json").read_text())
CERT_DOMAIN = next(iter(CERTS))
DIGEST_AT = time(*map(int, LISTED["digest"]["at"].split(":")))
# The recorded scoreboard's day, with the watch list's digest time on it.
DIGEST = datetime(2026, 11, 24, DIGEST_AT.hour, DIGEST_AT.minute, tzinfo=EST)
TICK = timedelta(seconds=LISTED["timing"]["tick_s"])
# The units the tests watch: one that serves production, one that does not.
NGINX = [watched_unit("nginx")]
CRON = [watched_unit("cron")]
FAILED = {"ActiveState": "failed", "SubState": "failed"}
FAILS = UNIT_FAILURES  # failed readings that confirm a unit
HOLD = pace("units")["confirm"].within // MIN  # minutes ok must hold before a recovery
UNITS_EVERY = pace("units")["interval"]  # the units check's interval: FLEET counts in these
READS = RUNNER["fact_read"].failures  # failed reads that confirm a fact check cannot read
CERT = LISTED["certs"]
SNAPSHOT_CONFIRM = pace("snapshot")["confirm"]
WEB_FAILS = pace("web")["confirm"].failures
FLAP = "container:web"  # the recorded production container the flap tests take down
BACKOFF = SUPERVISOR["backoff"]


def at(day, hour, minute=0, month=11):
    return datetime(2026, month, day, hour, minute, tzinfo=EST)


def clock_text(when):
    return f"{when.astimezone(EST):%I:%M %p}".lstrip("0")


def hhmm(when):
    return f"{when.astimezone(EST):%I:%M}".lstrip("0")


def wait_of(streak):
    """The supervisor's wait after the `streak`th crash in a row."""
    return BACKOFF[min(streak, len(BACKOFF)) - 1].total_seconds()


def crash_times(count):
    """Seconds after the first crash of a task that crashes at once, each time it starts."""
    times = [0.0]
    for streak in range(1, count):
        times.append(times[-1] + wait_of(streak))
    return times


def first_report(times):
    """The 1-based crash at which a crash-looping task is first reported: the one that makes
    `crashes_to_report` crashes within the crash window."""
    window = SUPERVISOR["crash_window"].total_seconds()
    for k, t in enumerate(times, 1):
        if sum(1 for s in times[:k] if t - s < window) >= SUPERVISOR["crashes_to_report"]:
            return k
    raise AssertionError("never reported")


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now = (self.now.astimezone(UTC) + timedelta(seconds=seconds)).astimezone(EST)


class Naps:
    """A sleep that records each nap and moves the clock on by it. It ends the task (as a
    cancellation would) at the `stop`th nap, or once `until()` holds."""

    def __init__(self, clock, stop=None, until=None):
        self.clock, self.stop, self.until = clock, stop, until
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)
        if (self.stop is not None and len(self.calls) >= self.stop) or (
            self.until is not None and self.until()
        ):
            raise asyncio.CancelledError
        self.clock.advance(seconds)


class Asleep:
    """A sleep that records the nap and never wakes up (until cancelled)."""

    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)
        await asyncio.Event().wait()


class Fetches:
    """The recorded scoreboard, or a failure."""

    def __init__(self, fail=None, status=200):
        self.urls, self.fail, self.status = [], fail, status

    async def __call__(self, url, timeout_s):
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return self.status, BOARD


class FakeClient:
    """The Discord client's surface that Atlas uses: built, started with the token, closed."""

    def __init__(self, owner_id, outbox, on_command, send_every, fail=None):
        self.args = (owner_id, outbox, on_command, send_every)
        self.token, self.closed, self.fail = None, False, fail

    async def start(self, token):
        self.token = token
        if self.fail is not None:
            raise self.fail
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True


async def stop():
    """The shutdown as a stop delivers it: this task is cancelled from outside."""
    asyncio.current_task().cancel()
    await asyncio.sleep(0)


async def kept(supervisor, name, factory):
    """The supervisor's loop for one task, in a task of its own (as Supervisor.run runs it)."""
    await asyncio.create_task(supervisor.keep(name, factory))


async def until(condition):
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the condition never held")


def outbox_keys_of(store):
    conn = store.connect()
    try:
        return [k for (k,) in conn.execute("SELECT key FROM outbox ORDER BY id")]
    finally:
        conn.close()


def outbox_keys(atlas):
    return outbox_keys_of(atlas.store)


def units_check(watched, injected=None, **kwargs):
    return UnitsCheck(watched, RESTARTS, run=real_run(injected), **pace("units"), **kwargs)


def cert_check(clock, domain=CERT_DOMAIN):
    return CertCheck(
        [WatchedDomain(domain, CERTS_OWNER)],
        CERT["warn_days"],
        CERT["crit_days"],
        CERT["timeout_s"],
        reader=lambda d, timeout: CERTS[d]["notAfter"],
        clock=clock,
        **pace("certs"),
    )


CERTS_OWNER = LISTED["certs"]["domains"][0]["owner"]
NOT_AFTER = datetime.strptime(CERTS[CERT_DOMAIN]["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(
    tzinfo=timezone.utc
)
# Two days on which the recorded certificate is a warning (past warn_days) and a critical (inside
# crit_days): the calendar moved, the certificate as recorded.
WARN_DAY = NOT_AFTER.astimezone(EST) - timedelta(days=CERT["crit_days"] + 5)
CRIT_DAY = NOT_AFTER.astimezone(EST) - timedelta(days=CERT["crit_days"] - 3)


# ---- python -m atlas ------------------------------------------------------------------


async def test_main_starts_the_three_tasks(tmp_path):
    settings = settings_for(tmp_path)
    start = DIGEST - 2 * MIN
    clock, naps, stop, clients = Clock(start), Asleep(), asyncio.Event(), []

    def client_factory(*args):
        clients.append(FakeClient(*args))
        return clients[-1]

    threads, run = [], real_run()

    def run_in_a_thread(argv, **kwargs):
        threads.append(threading.current_thread().name)
        return run(argv, **kwargs)

    checks = [UnitsCheck(NGINX, RESTARTS, run=run_in_a_thread, **pace("units"))]
    serving = asyncio.create_task(
        serve(
            settings,
            clock=clock,
            sleep=naps,
            fetch=Fetches(),
            client_factory=client_factory,
            build=lambda s, clock: checks,
            stop=stop,
        )
    )
    await until(lambda: clients and clients[0].token and len(naps.calls) == 2)
    names = {task.get_name() for task in asyncio.all_tasks()}
    assert {"atlas:client", "atlas:tick", "atlas:digest"} <= names
    client = clients[0]
    owner, outbox, on_command, every = client.args
    timing = settings.watch.timing
    assert (client.token, owner, every) == (TOKEN, OWNER_ID, timing.send_every)
    assert timing.send_every == timedelta(seconds=LISTED["timing"]["send_every_s"])
    assert timing.tick == TICK
    # the tick ran the check, then waits one tick; the digest waits for its time
    assert sorted(naps.calls) == sorted([TICK.total_seconds(), 120.0])
    store = Store(settings.state_dir / "atlas.db")
    assert store.history("units", at(24, 0)) == [(start, True)]
    watching = outbox.get("watching:2026-11-24")
    assert watching.text == "[shadow] Atlas is watching, read-only, in shadow mode: 1 check."
    assert await on_command(f"accept {MISSING_FINDING_ID} not a finding") == (
        f"[shadow] No finding #{MISSING_FINDING_ID}."
    )
    assert await on_command("how is nginx?") is None
    # blocking reads run on Atlas's own, larger pool
    assert EXECUTOR_WORKERS == 32 and threads and threads[0].startswith(EXECUTOR_PREFIX)
    stop.set()
    assert await serving == 0
    assert client.closed
    assert not any(t.get_name().startswith("atlas:") for t in asyncio.all_tasks())


async def test_a_sigterm_stops_atlas_cleanly(tmp_path):
    settings = settings_for(tmp_path)
    clients = []

    def client_factory(*args):
        clients.append(FakeClient(*args))
        return clients[-1]

    before = signal.getsignal(signal.SIGTERM)
    serving = asyncio.create_task(
        serve(
            settings,
            clock=Clock(DIGEST - 2 * MIN),
            sleep=Asleep(),
            fetch=Fetches(),
            client_factory=client_factory,
            build=lambda s, clock: [],
        )
    )
    await until(lambda: clients and clients[0].token)
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(serving, 5) == 0
    assert clients[0].closed
    assert signal.getsignal(signal.SIGTERM) == before  # the handlers are put back


def test_main_refuses_a_bad_config_and_names_the_problem(tmp_path, caplog):
    env = env_for(tmp_path, ATLAS_OWNER_ID=TOKEN, ATLAS_WATCH=str(watch_file(tmp_path)))
    assert main(env) == 2
    assert "ATLAS_OWNER_ID must be a positive integer" in caplog.text
    assert TOKEN not in caplog.text


def test_main_runs_atlas_with_the_settings_from_the_environment(tmp_path, monkeypatch, capsys):
    seen = {}

    async def fake_serve(settings):
        seen["settings"] = settings
        logging.getLogger("atlas.test").error("the token %s", settings.discord_token)
        return 0

    monkeypatch.setattr(app, "serve", fake_serve)
    level = logging.getLogger().level
    assert main(env_for(tmp_path, ATLAS_WATCH=str(watch_file(tmp_path)))) == 0
    assert seen["settings"].owner_id == OWNER_ID
    err = capsys.readouterr().err
    assert "the token <redacted>" in err and TOKEN not in err
    assert logging.getLogger().level == level  # main leaves the logging as it found it


def test_main_reports_a_start_that_fails(tmp_path, monkeypatch, caplog):
    async def broken(settings):
        raise sqlite3.OperationalError(f"unable to open database file {PASSWORD}")

    monkeypatch.setattr(app, "serve", broken)
    assert main(env_for(tmp_path, ATLAS_WATCH=str(watch_file(tmp_path)))) == 1
    assert "Atlas could not start: OperationalError" in caplog.text
    assert PASSWORD not in caplog.text


def test_the_log_never_carries_a_secret_value(capsys):
    handler, secrets = configure_logging()
    secrets.add(TOKEN, PASSWORD)
    secrets.add("")  # an empty value would match everywhere: ignored
    log = logging.getLogger("atlas.test")
    try:
        log.error("login with %s", TOKEN)
        try:
            raise ValueError(f"password {PASSWORD} refused")
        except ValueError:
            log.exception("the login failed")
        log.warning("nothing secret here")
    finally:
        logging.getLogger().removeHandler(handler)
    err = capsys.readouterr().err
    assert TOKEN not in err and PASSWORD not in err
    assert err.count("<redacted>") == 2 and "ValueError" in err
    assert "nothing secret here" in err


def test_the_redaction_formats_a_traceback_no_other_handler_has():
    secrets = app.RedactSecrets()
    secrets.add(PASSWORD)
    try:
        raise ValueError(f"password {PASSWORD} refused")
    except ValueError:
        record = logging.LogRecord(
            "atlas", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    assert record.exc_text is None
    assert secrets.filter(record) is True
    assert PASSWORD not in record.exc_text and "<redacted>" in record.exc_text


def test_a_check_off_the_tick_or_a_name_used_twice_is_refused(tmp_path):
    settings = settings_for(tmp_path)
    odd = units_check(NGINX)
    odd.interval = TICK * 3 / 2
    message = f"interval {odd.interval} is not a multiple of the {TICK} tick"
    with pytest.raises(ValueError, match=re.escape(message)):
        Atlas(settings, [odd])
    twice = [units_check(NGINX), units_check(CRON)]
    with pytest.raises(ValueError, match="two checks are named units"):
        Atlas(settings, twice)


# ---- the supervisor -------------------------------------------------------------------


async def test_a_crashing_task_is_restarted_and_reported_once(tmp_path, caplog):
    store = Store(tmp_path / "atlas.db")
    clock = Clock(at(24, 3, 0))
    outbox = Outbox(store, clock, backoff=OUTBOX_BACKOFF)
    naps = Naps(clock)
    runs = []
    reported = first_report(crash_times(100))
    crashes = reported + 3  # the report comes once, though the task crashes on

    async def tick():
        runs.append(clock())
        if len(runs) > crashes:
            await stop()  # the shutdown
        # injected: the store's disk failing, with a recorded value in the error text
        raise sqlite3.OperationalError(f"disk I/O error near {TOKEN}")

    supervisor = Supervisor(outbox, clock=clock, sleep=naps, shadow=True, **SUPERVISOR)
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "tick", tick)
    assert len(runs) == crashes + 1  # restarted after each of the crashes
    assert supervisor.backoff == tuple(wait.total_seconds() for wait in BACKOFF)
    assert supervisor.crash_window == SUPERVISOR["crash_window"]
    assert naps.calls == [wait_of(streak) for streak in range(1, crashes + 1)]
    keys = [k for k in outbox_keys_of(store) if k.startswith("crashing:")]
    assert keys == ["crashing:tick:2026-11-24"]
    assert outbox.get(keys[0]).text == (
        f"[shadow] Atlas's tick task keeps crashing: {reported} times in a row, the last with "
        "OperationalError. It restarts by itself; the details are in the log."
    )
    assert "task tick crashed: OperationalError" in caplog.text
    assert TOKEN not in caplog.text and TOKEN not in outbox.get(keys[0]).text


async def test_a_task_that_keeps_crashing_is_reported_again_the_next_day(tmp_path):
    store = Store(tmp_path / "atlas.db")
    clock = Clock(at(24, 23, 50))
    outbox = Outbox(store, clock, backoff=OUTBOX_BACKOFF)
    runs = []
    times = crash_times(1000)
    midnight = (at(25, 0, 0) - clock()).total_seconds()
    first = first_report(times)
    second = next(k for k, t in enumerate(times, 1) if t >= midnight)
    assert first < second

    async def digest():
        runs.append(clock())
        if len(runs) > second + 2:
            await stop()  # the shutdown
        raise sqlite3.OperationalError("disk I/O error")

    supervisor = Supervisor(outbox, clock=clock, sleep=Naps(clock), shadow=False, **SUPERVISOR)
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "digest", digest)
    keys = [k for k in outbox_keys_of(store) if k.startswith("crashing:")]
    assert keys == ["crashing:digest:2026-11-24", "crashing:digest:2026-11-25"]
    head = "Atlas's digest task keeps crashing: "
    assert outbox.get(keys[0]).text.startswith(f"{head}{first} times")
    # once looping it stays so, however far apart the crashes come
    assert outbox.get(keys[1]).text.startswith(f"{head}{second} times")


async def test_a_task_that_ran_well_for_a_while_starts_its_backoff_over(tmp_path):
    clock = Clock(at(24, 3, 0))
    store = Store(tmp_path / "atlas.db")
    naps = Naps(clock)
    runs = []
    good = 4  # the run that lasts as long as the crash window before it crashes

    async def client():
        runs.append(clock())
        if len(runs) == good:
            clock.advance(SUPERVISOR["crash_window"].total_seconds() + 60)
        if len(runs) > good + 1:
            await stop()  # the shutdown
        raise discord.LoginFailure("Improper token has been passed.")

    supervisor = Supervisor(
        Outbox(store, clock, backoff=OUTBOX_BACKOFF),
        clock=clock,
        sleep=naps,
        shadow=True,
        **SUPERVISOR,
    )
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "client", client)
    assert naps.calls == [wait_of(n) for n in (1, 2, 3, 1, 2)]


async def test_a_task_that_returns_is_restarted_and_a_cancel_is_not_a_crash(tmp_path, caplog):
    clock = Clock(at(24, 3, 0))
    store = Store(tmp_path / "atlas.db")
    naps = Naps(clock, stop=2)
    runs = []

    async def returns():
        runs.append(clock())

    supervisor = Supervisor(
        Outbox(store, clock, backoff=OUTBOX_BACKOFF),
        clock=clock,
        sleep=naps,
        shadow=True,
        **SUPERVISOR,
    )
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "tick", returns)
    assert len(runs) == 2 and naps.calls == [wait_of(1), wait_of(2)]
    assert "task tick ended; restarting it" in caplog.text


async def test_a_crash_report_that_cannot_be_stored_does_not_stop_the_supervisor(
    tmp_path, caplog, monkeypatch
):
    clock = Clock(at(24, 3, 0))
    outbox = Outbox(Store(tmp_path / "atlas.db"), clock, backoff=OUTBOX_BACKOFF)

    def full(key, text):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(outbox, "queue", full)
    runs = []
    crashes = first_report(crash_times(100)) + 1  # past the report

    async def tick():
        runs.append(clock())
        if len(runs) > crashes:
            await stop()  # the shutdown
        raise OSError(28, "No space left on device")

    supervisor = Supervisor(outbox, clock=clock, sleep=Naps(clock), shadow=True, **SUPERVISOR)
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "tick", tick)
    assert len(runs) == crashes + 1
    assert "could not queue the crash report for tick: OperationalError" in caplog.text


async def test_the_supervisor_runs_every_task_by_name_and_stops_them_together(tmp_path):
    clock = Clock(at(24, 3, 0))
    supervisor = Supervisor(
        Outbox(Store(tmp_path / "atlas.db"), clock, backoff=OUTBOX_BACKOFF),
        clock=clock,
        **SUPERVISOR,
    )
    started = []

    async def forever(name):
        started.append(name)
        await asyncio.Event().wait()

    running = asyncio.create_task(
        supervisor.run({"a": lambda: forever("a"), "b": lambda: forever("b")})
    )
    await until(lambda: len(started) == 2)
    assert {"atlas:a", "atlas:b"} <= {t.get_name() for t in asyncio.all_tasks()}
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.sleep(0)
    assert not any(t.get_name() in ("atlas:a", "atlas:b") for t in asyncio.all_tasks())


# ---- the client task ------------------------------------------------------------------


async def test_the_client_task_builds_a_fresh_client_and_closes_it(tmp_path):
    settings = settings_for(tmp_path)
    clients = []

    def client_factory(*args):
        clients.append(FakeClient(*args, fail=discord.LoginFailure("Improper token")))
        return clients[-1]

    atlas = Atlas(settings, [], client_factory=client_factory)
    for _ in range(2):
        with pytest.raises(discord.LoginFailure):
            await atlas.run_client()
    assert len(clients) == 2 and all(c.closed and c.token == TOKEN for c in clients)


async def test_closing_the_real_client_stops_its_send_loop(tmp_path):
    box = Outbox(Store(tmp_path / "atlas.db"), backoff=OUTBOX_BACKOFF)
    client = make_client(box, Channel())
    await client.on_ready()
    loop_task = client._send_task
    assert loop_task is not None and not loop_task.done()
    await client.close()
    await asyncio.sleep(0)
    assert loop_task.cancelled() and client._send_task is None
    await client.close()  # a second close is harmless


# ---- what a tick sends ----------------------------------------------------------------


async def test_a_confirmed_critical_is_dmed_once_and_its_recovery_once(tmp_path):
    settings = settings_for(tmp_path)
    injected = {"nginx": dict(FAILED)}
    atlas = Atlas(settings, [units_check(NGINX, injected)])
    queued = []
    first = 14
    for minute in range(first, first + FAILS + 4):
        queued += await atlas.tick_once(at(24, 2, minute))
    found = atlas.store.find("units", "unit:nginx")
    confirmed = at(24, 2, first + FAILS - 1)
    assert found.first_seen == confirmed
    assert queued == [f"critical:{found.id}"]  # confirmed at the last failure, then quiet
    assert atlas.outbox.get(queued[0]).text == critical_text(
        found, now=confirmed, shadow=True, owners=OWNERS
    )
    injected.clear()
    back = 55
    for minute in range(back, back + HOLD):  # back, but not yet for the hold a recovery needs
        assert await atlas.tick_once(at(24, 2, minute)) == []
    assert await atlas.tick_once(at(24, 2, back + HOLD)) == [f"recovery:{found.id}"]
    text = atlas.outbox.get(f"recovery:{found.id}").text
    down = (at(24, 2, back + HOLD) - confirmed) // MIN
    assert text == f"[shadow] nginx is back, down {down} minutes."
    assert await atlas.tick_once(at(24, 2, back + HOLD + 1)) == []


async def drive(atlas, injected, start, minutes, down):
    """Tick once a minute for `minutes`; `down(minute)` says whether the unit reads failed then
    (the recording with ActiveState and SubState failure-injected)."""
    queued = []
    for minute in range(minutes):
        if down(minute):
            injected["nginx"] = dict(FAILED)
        else:
            injected.pop("nginx", None)
        queued += await atlas.tick_once(start + minute * MIN)
    return queued


async def test_a_unit_down_3_of_every_4_minutes_is_one_critical_and_no_recovery_while_it_loops(
    tmp_path,
):
    """A unit down 3 of every 4 minutes for two hours: one DM, not one pair per loop."""
    injected = {}
    atlas = Atlas(settings_for(tmp_path), [units_check(NGINX, injected)])
    start = at(24, 1, 0)
    queued = await drive(atlas, injected, start, 120, lambda minute: minute % 4 != 3)
    found = atlas.store.find("units", "unit:nginx")
    assert queued == [f"critical:{found.id}"]
    assert found.status == "open" and outbox_keys(atlas) == [f"critical:{found.id}"]
    # it stops looping (its last up minute was 119): the recovery comes once, after ok has
    # held for the recovery window
    calm = await drive(atlas, injected, start + 120 * MIN, 10, lambda minute: False)
    assert calm == [f"recovery:{found.id}"]
    assert atlas.store.get(found.id).recovered_at == start + (119 + HOLD) * MIN


async def test_a_unit_down_2_of_every_3_minutes_is_confirmed_with_one_dm(tmp_path):
    """A unit down 2 of every 3 minutes: oks between failures reset nothing, so it confirms."""
    injected = {}
    atlas = Atlas(settings_for(tmp_path), [units_check(NGINX, injected)])
    queued = await drive(atlas, injected, at(24, 1, 0), 120, lambda minute: minute % 3 != 2)
    found = atlas.store.find("units", "unit:nginx")
    assert found is not None and found.status == "open"
    assert queued == [f"critical:{found.id}"]


async def test_a_unit_that_restarts_repeatedly_is_one_critical_though_it_reads_active(tmp_path):
    """The recording read active at every tick, its NRestarts failure-injected to rise by one
    every 2 minutes for an hour: one DM; once the restarts stop, one recovery."""
    injected = {"nginx": {"NRestarts": "0"}}
    clock = Clock(at(24, 1, 0))
    check = units_check(NGINX, injected, clock=clock)
    atlas = Atlas(settings_for(tmp_path), [check], clock=clock)
    queued = []
    for minute in range(60):
        injected["nginx"]["NRestarts"] = str(minute // 2)
        queued += await atlas.tick_once(clock())
        clock.advance(60)
    found = atlas.store.find("units", "unit:nginx")
    assert found.title == "unit nginx is restarting repeatedly"
    assert queued == [f"critical:{found.id}"]
    calm = []
    for _ in range(30):  # the counter stays: the restarts age out of the window, then the hold
        calm += await atlas.tick_once(clock())
        clock.advance(60)
    assert calm == [f"recovery:{found.id}"]


def exits_nonzero(run):
    """The recording's answer with systemctl's exit status failure-injected to 1."""

    def failing(argv, **kwargs):
        done = run(argv, **kwargs)
        return type(done)(argv, 1, stdout=done.stdout, stderr="")

    return failing


async def test_an_accepted_crash_loop_stays_accepted_and_quiet(tmp_path):
    """The recording, NRestarts rising by one a minute, its phases alternating between the
    recorded active/running and activating/auto-restart (Result and ExecMainStatus injected as
    systemd writes them for a failed start). Accepted once, it stays accepted and sends nothing
    for 30 minutes."""
    injected = {"nginx": {"NRestarts": "0"}}
    clock = Clock(at(24, 1, 0))
    atlas = Atlas(settings_for(tmp_path), [units_check(NGINX, injected, clock=clock)], clock=clock)
    looping = {"ActiveState": "activating", "SubState": "auto-restart"}
    looping |= {"Result": "exit-code", "ExecMainStatus": "1"}

    async def minute(n):
        injected["nginx"] = {"NRestarts": str(n), **(looping if n % 2 else {})}
        queued = await atlas.tick_once(clock())
        clock.advance(60)
        return queued

    queued = []
    for n in range(10):
        queued += await minute(n)
    found = atlas.store.find("units", "unit:nginx")
    assert queued == [f"critical:{found.id}"]
    reply = await atlas.on_command(f"accept {found.id} rebuilding it, known loop")
    assert reply.startswith(f"[shadow] Accepted #{found.id}")
    after = []
    for n in range(10, 40):
        after += await minute(n)
    assert after == []
    assert atlas.store.get(found.id).status == "accepted"


async def test_a_late_start_digest_waits_for_the_first_tick(tmp_path):
    """Atlas starts after the digest time and the digest goes at once, but only after the first
    tick has read the fleet (its systemctl held in its thread until released), never with "no
    reading yet" for what the tick was about to read."""
    release, run = threading.Event(), real_run()

    def systemctl(argv, **kwargs):
        release.wait(5)
        return run(argv, **kwargs)

    clock = Clock(at(24, 9, 15))
    settings = settings_for(tmp_path)
    # a recorded finding already in Atlas's store (the snapshot's journal past its cap), so the
    # digest is not a quiet one and carries FLEET
    await snapshot_findings(
        tmp_path / "snap", at(24, 6, 0), store=Store(settings.state_dir / "atlas.db")
    )
    check = UnitsCheck(NGINX, RESTARTS, run=systemctl, clock=clock, **pace("units"))
    atlas = Atlas(settings, [check], clock=clock, sleep=Asleep(), fetch=Fetches())
    tasks = [asyncio.create_task(atlas.run_digests()), asyncio.create_task(atlas.run_ticks())]
    try:
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert not atlas.outbox.used("digest:2026-11-24")  # the first tick still reads
        release.set()
        await until(lambda: atlas.outbox.used("digest:2026-11-24"))
        text = atlas.outbox.get("digest:2026-11-24").text
        assert "nginx: ok" in text.split("FLEET\n")[1].splitlines()
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_a_first_tick_that_never_ends_does_not_hold_the_digest_back(tmp_path, caplog):
    """The wait is bounded (two of a run's cut-offs): a digest is never dropped behind a stuck
    tick. The watch list's cut-off is shortened so the wait ends within the test."""
    data = changed(("timing", "cut_off_s"), 0.025)
    clock = Clock(at(24, 9, 15))
    atlas = Atlas(
        settings_for(tmp_path, data),
        [units_check(NGINX, clock=clock)],
        clock=clock,
        sleep=Naps(clock, stop=1),
        fetch=Fetches(),
    )
    assert atlas.first_tick_wait == timedelta(seconds=0.05)
    with pytest.raises(asyncio.CancelledError):
        await atlas.run_digests()  # no tick task runs at all
    assert atlas.outbox.used("digest:2026-11-24")
    assert "the first tick took longer than" in caplog.text


async def test_atlas_blind_to_production_units_pages_at_once(tmp_path):
    """The units check, which watches production, cannot read: a critical DM once confirmed,
    not a warning that waits for the digest."""
    atlas = Atlas(
        settings_for(tmp_path),
        [UnitsCheck(NGINX, RESTARTS, run=exits_nonzero(real_run()), **pace("units"))],
    )
    queued = []
    for minute in range(FAILS):
        queued += await atlas.tick_once(at(24, 2, 14 + minute))
    slot = atlas.store.find("units", "units::check")
    assert slot.urgency == Urgency.CRITICAL
    assert queued == [f"critical:{slot.id}"]
    since = clock_text(at(24, 2, 14 + FAILS - 1))
    assert atlas.outbox.get(queued[0]).text.startswith(
        f"[shadow] check units cannot read systemctl show nginx. Since {since}."
    )


async def test_a_check_that_reads_again_says_so_by_its_name(tmp_path):
    """Now that a blind production check pages, its recovery DM names the check."""
    run, failing = real_run(), [True]

    def systemctl(argv, **kwargs):
        return (exits_nonzero(run) if failing else run)(argv, **kwargs)

    atlas = Atlas(
        settings_for(tmp_path), [UnitsCheck(NGINX, RESTARTS, run=systemctl, **pace("units"))]
    )
    for minute in range(FAILS):
        await atlas.tick_once(at(24, 2, 14 + minute))
    failing.clear()
    queued = []
    back = 20
    for minute in range(back, back + HOLD + 1):
        queued += await atlas.tick_once(at(24, 2, minute))
    slot = atlas.store.find("units", "units::check")
    assert queued == [f"recovery:{slot.id}"]
    text = atlas.outbox.get(queued[0]).text
    down = (at(24, 2, back + HOLD) - at(24, 2, 14 + FAILS - 1)) // MIN
    assert text == f"[shadow] the units check is back, down {down} minutes."


def snapshot_atlas(tmp_path, data, clock):
    """Atlas on the real snapshot check over the recorded snapshot `data` (written under
    tmp_path, as the file it reads); returns it with that path."""
    path = tmp_path / "snapshot.json"
    return Atlas(settings_for(tmp_path), [snapshot_check(path, data, clock)], clock=clock), path


async def test_a_stale_snapshot_pages_at_once(tmp_path):
    """The recorded snapshot, its clock moved past max_age: the production containers unseen."""
    clock = Clock(TAKEN + MAX_AGE + MIN)
    atlas, _ = snapshot_atlas(tmp_path, SNAPSHOT, clock)
    queued = []
    for _ in range(SNAPSHOT_CONFIRM.failures):
        queued += await atlas.tick_once(clock())
        clock.advance(pace("snapshot")["interval"].total_seconds())
    slot = atlas.store.find("snapshot", "snapshot::check")
    assert slot.urgency == Urgency.CRITICAL and queued == [f"critical:{slot.id}"]


async def test_a_check_that_watches_no_production_cannot_read_as_a_warning(tmp_path):
    """The deploys check over Atlas's own state file, its content failure-injected to be
    unreadable: a warning for the digest."""
    state = tmp_path / "deploys.json"
    state.write_text((FIXTURES / "deployed_hashes.json").read_text()[:40])
    check = DeploysCheck([FIXTURES / "web"], state, **pace("deploys"))
    atlas = Atlas(settings_for(tmp_path), [check])
    every = pace("deploys")["interval"]
    for read in range(READS):  # a fact's read slot: its failures within its window
        assert await atlas.tick_once(at(24, 2, 0) + read * every) == []
    slot = atlas.store.find("deploys", "deploys::check")
    assert slot.status == "open" and slot.urgency == Urgency.WARNING


async def test_a_single_blip_of_a_unit_sends_nothing(tmp_path):
    """From the top: one failed reading among good ones is no finding, no DM."""
    injected = {}
    atlas = Atlas(settings_for(tmp_path), [units_check(NGINX, injected)])
    queued = await drive(atlas, injected, at(24, 1, 0), 30, lambda minute: minute == 10)
    assert queued == [] and outbox_keys(atlas) == []
    assert atlas.store.find("units", "unit:nginx") is None


async def test_a_warning_waits_for_the_digest(tmp_path):
    settings = settings_for(tmp_path)
    injected = {"cron": dict(FAILED)}
    atlas = Atlas(settings, [units_check(CRON, injected)])
    queued = []
    for minute in range(0, FAILS + 3):
        queued += await atlas.tick_once(at(24, 3, minute))
    found = atlas.store.find("units", "unit:cron")
    assert found.status == "open" and found.urgency == Urgency.WARNING
    assert queued == [] and outbox_keys(atlas) == []
    injected.clear()
    queued = []
    back = 17  # back from 3:17; the hold passes HOLD minutes on
    for minute in range(back, back + HOLD + 1):
        queued += await atlas.tick_once(at(24, 3, minute))  # its recovery is the digest's too
    assert queued == [] and atlas.store.get(found.id).status == "recovered"


async def test_a_warning_that_becomes_critical_is_dmed_at_once(tmp_path):
    """The recorded certificate date read as the calendar reaches it."""
    settings = settings_for(tmp_path)
    clock = Clock(WARN_DAY)
    atlas = Atlas(settings, [cert_check(clock)], clock=clock)
    assert await atlas.tick_once(clock()) == []
    found = atlas.store.find("certs", f"cert:{CERT_DOMAIN}")
    assert (found.status, found.urgency) == ("open", Urgency.WARNING)
    clock.now = CRIT_DAY
    assert await atlas.tick_once(clock()) == [f"critical:{found.id}"]
    text = atlas.outbox.get(f"critical:{found.id}").text
    days = CERT["crit_days"] - 3
    assert text.startswith(f"[shadow] certificate of {CERT_DOMAIN} expires in {days} days. Since ")
    clock.now += timedelta(hours=6)
    assert await atlas.tick_once(clock()) == []


async def test_a_reopened_critical_is_dmed_again_and_recovers_once(tmp_path):
    settings = settings_for(tmp_path)
    injected = {"nginx": dict(FAILED)}
    clock = Clock(at(24, 9, 0))
    atlas = Atlas(settings, [units_check(NGINX, injected)], clock=clock)
    for minute in range(0, FAILS):
        await atlas.tick_once(at(24, 9, minute))
    found = atlas.store.find("units", "unit:nginx")
    clock.now = at(24, 9, 4)
    reply = await atlas.on_command(f"accept {found.id} restarting it by hand")
    assert reply.startswith(f"[shadow] Accepted #{found.id}")
    quiet = []
    for minute in range(5, 8):
        quiet += await atlas.tick_once(at(24, 9, minute))
    assert quiet == []
    injected["nginx"]["Result"] = "exit-code"  # the evidence changes
    queued = []
    for minute in range(8, 8 + FAILS + 1):
        queued += await atlas.tick_once(at(24, 9, minute))
    reopened = atlas.store.get(found.id)
    changed_at = at(24, 9, 8)  # the first tick that reads the new evidence
    assert queued == [f"reopened:{found.id}:{changed_at.isoformat()}"]
    assert atlas.outbox.get(queued[0]).text == critical_text(
        reopened, now=changed_at, shadow=True, owners=OWNERS
    )
    injected.clear()
    back = 27
    for minute in range(back, back + HOLD):  # back, the hold not yet passed
        assert await atlas.tick_once(at(24, 9, minute)) == []
    assert await atlas.tick_once(at(24, 9, back + HOLD)) == [f"recovery:{found.id}"]


async def test_a_warning_accepted_then_reopened_as_critical_is_told_once(tmp_path):
    """The recorded certificate again: a warning accepted, then critical with new evidence."""
    settings = settings_for(tmp_path)
    clock = Clock(WARN_DAY)
    atlas = Atlas(settings, [cert_check(clock)], clock=clock)
    await atlas.tick_once(clock())
    found = atlas.store.find("certs", f"cert:{CERT_DOMAIN}")
    reply = await atlas.on_command(f"accept {found.id} renewing it")
    assert reply.startswith("[shadow] Accepted")
    clock.now = CRIT_DAY
    queued = await atlas.tick_once(clock())
    assert queued == [f"reopened:{found.id}:{CRIT_DAY.isoformat(timespec='seconds')}"]
    clock.now += timedelta(hours=6)
    assert await atlas.tick_once(clock()) == []  # still open, already told


MOUNTS = LISTED["host"]["mounts"]


def host_check(statvfs=None):
    host = LISTED["host"]
    return HostCheck(
        MOUNTS,
        host["disk_warn_pct"],
        host["disk_crit_pct"],
        host["mem_warn_pct"],
        statvfs=statvfs or fake_statvfs(),
        meminfo=MEMINFO,
        **pace("host"),
    )


async def test_disk_readings_are_kept_for_the_week(tmp_path):
    atlas = Atlas(settings_for(tmp_path), [host_check()])
    await atlas.tick_once(at(24, 8, 0))
    for mount in MOUNTS:
        st = STATVFS[mount]
        used = (st["blocks"] - st["bfree"]) * st["bsize"]
        assert atlas.store.readings("host", f"disk:{mount}", at(24, 0)) == [(at(24, 8), used)]
    assert atlas.store.reading_keys("host") == sorted(f"disk:{mount}" for mount in MOUNTS)


async def test_a_host_run_that_fails_keeps_no_reading(tmp_path):
    def statvfs(mount):
        if mount == MOUNTS[-1]:
            raise FileNotFoundError(mount)
        return fake_statvfs()(mount)

    atlas = Atlas(settings_for(tmp_path), [host_check(statvfs)])
    await atlas.tick_once(at(24, 8, 0))
    assert atlas.store.reading_keys("host") == []


def test_every_part_of_a_long_dm_carries_the_shadow_label(tmp_path):
    """Every part of a long digest begins "[shadow] ", the second one too."""
    atlas = Atlas(settings_for(tmp_path), [])
    atlas.outbox.queue("digest:2026-11-25", SHADOW + long_real_text(build_findings(tmp_path)))
    parts = [k for k in outbox_keys(atlas) if k.startswith("digest:2026-11-25#")]
    assert len(parts) >= 2
    assert all(atlas.outbox.get(key).text.startswith(SHADOW) for key in parts)
    (tmp_path / "live").mkdir()
    live = Atlas(settings_for(tmp_path / "live", ATLAS_SHADOW="off"), [])
    live.outbox.queue("digest:2026-11-25", long_real_text(build_findings(tmp_path)))
    assert not any(live.outbox.get(key).text.startswith(SHADOW) for key in outbox_keys(live))


async def test_the_start_dm_says_he_is_watching_once_a_day(tmp_path):
    checks = [units_check(NGINX), units_check(CRON)]
    checks[1].name = "units2"
    shadow = Atlas(settings_for(tmp_path), checks)
    shadow.announce(at(24, 9, 0))
    shadow.announce(at(24, 10, 0))
    live = Atlas(settings_for(tmp_path, ATLAS_SHADOW="off"), checks)
    live.announce(at(25, 9, 0))
    assert outbox_keys(live) == ["watching:2026-11-24", "watching:2026-11-25"]
    assert live.outbox.get("watching:2026-11-24").text == (
        "[shadow] Atlas is watching, read-only, in shadow mode: 2 checks."
    )
    assert live.outbox.get("watching:2026-11-25").text == "Atlas is watching, read-only: 2 checks."


async def test_the_tick_keeps_its_cadence(tmp_path):
    clock = Clock(at(24, 3, 0))
    run = real_run()
    work = TICK.total_seconds() * 0.8  # a read that takes most of a tick

    def slow_run(argv, **kwargs):
        clock.advance(work)
        return run(argv, **kwargs)

    every = int(pace("units")["interval"] / TICK)  # ticks between the check's runs
    naps = Naps(clock, stop=every + 1)
    atlas = Atlas(
        settings_for(tmp_path),
        [UnitsCheck(NGINX, RESTARTS, run=slow_run, **pace("units"))],
        clock=clock,
        sleep=naps,
    )
    with pytest.raises(asyncio.CancelledError):
        await atlas.run_ticks()
    rest = TICK.total_seconds() - work  # the rest of the tick after the work
    assert naps.calls == [rest] + [TICK.total_seconds()] * (every - 1) + [rest]


# ---- the morning digest ---------------------------------------------------------------


def fleet_of(atlas, now):
    return {line.name: line.state for line in atlas.fleet(now)}


async def test_fleet_reads_down_since_accepted_ok_or_no_reading(tmp_path):
    settings = settings_for(tmp_path)
    world = World(settings.state_dir)  # the recorded units; Atlas's own store
    nginx = await world.fail("nginx", at(24, 6, 0))  # the runner's clock only moves forward
    world.store.accept(nginx.id, "restarted by hand, on the care list", at(24, 6, 10))
    await world.fail("docker", at(24, 7, 30))
    atlas = Atlas(settings, [])
    read = at(24, 7, 30) + (FAILS - 1) * MIN  # the world's last reading
    fresh = read + FLEET_STALE * UNITS_EVERY
    states = fleet_of(atlas, fresh)
    assert states["docker"] == f"down since {clock_text(read)}"
    assert states["nginx"] == "accepted"
    assert states["cron"] == "ok"  # read at `read`, FLEET_STALE intervals ago
    assert states["ssh"] == "no reading yet"
    later = fleet_of(atlas, fresh + UNITS_EVERY)
    assert later["cron"] == f"no reading since {clock_text(read)}"  # beyond the intervals


async def test_fleet_reads_unknown_while_the_units_check_cannot_read(tmp_path):
    """Good readings, then 6 hours of "cannot read" (the recording with systemctl's exit
    status failure-injected). Never "ok"."""
    run, failing = real_run(), []

    def systemctl(argv, **kwargs):
        return (exits_nonzero(run) if failing else run)(argv, **kwargs)

    atlas = Atlas(
        settings_for(tmp_path), [UnitsCheck(NGINX, RESTARTS, run=systemctl, **pace("units"))]
    )
    for minute in range(4, 14):
        await atlas.tick_once(at(24, 2, minute))
    failing.append(True)
    start = at(24, 2, 14)
    for minute in range(6 * 60):
        await atlas.tick_once(start + minute * MIN)
    states = fleet_of(atlas, start + 6 * 60 * MIN)
    since = clock_text(start + (FAILS - 1) * MIN)
    assert states["nginx"] == f"unknown since {since}, check units cannot read"
    # a listed unit the check does not read is as blind
    assert states["ssh"] == f"unknown since {since}, check units cannot read"


async def test_fleet_reads_unknown_for_containers_when_the_docker_section_failed(tmp_path):
    """The recorded snapshot, then the same with its docker section's ok failure-injected
    false, then true again: one reading per interval from its recorded time, each inside its
    max age (its taken_at as recorded)."""
    step = pace("snapshot")["interval"].total_seconds()
    clock = Clock(TAKEN)
    data = copy.deepcopy(SNAPSHOT)
    atlas, path = snapshot_atlas(tmp_path, data, clock)
    await atlas.tick_once(clock())
    assert fleet_of(atlas, clock())["web"] == "ok"
    data["docker"]["ok"] = False
    path.write_text(json.dumps(data))
    clock.advance(step)
    blind = clock()
    await atlas.tick_once(blind)
    clock.advance(step)
    assert fleet_of(atlas, clock())["web"] == (
        f"unknown since {clock_text(blind)}, check snapshot cannot read"
    )
    data["docker"]["ok"] = True  # the section reads again: seen, and ok
    path.write_text(json.dumps(data))
    await atlas.tick_once(clock())
    assert fleet_of(atlas, clock())["web"] == "ok"
    assert clock() - TAKEN <= MAX_AGE  # never stale: the recorded taken_at holds throughout


async def test_fleet_reads_unknown_for_containers_while_the_snapshot_is_stale(tmp_path):
    clock = Clock(TAKEN + MIN)
    atlas, _ = snapshot_atlas(tmp_path, SNAPSHOT, clock)
    await atlas.tick_once(clock())
    clock.now = TAKEN + MAX_AGE + MIN  # the root timer stopped writing it
    await atlas.tick_once(clock())
    for _ in range(SNAPSHOT_CONFIRM.failures - 1):  # the stale reads that confirm it
        clock.advance(60)
        await atlas.tick_once(clock())
    slot = atlas.store.find("snapshot", "snapshot::check")
    assert slot.status == "open"
    assert fleet_of(atlas, clock())["web"] == (
        f"unknown since {clock_text(slot.first_seen)}, check snapshot cannot read"
    )


async def test_fleet_reads_no_reading_beyond_the_checks_intervals(tmp_path):
    atlas = Atlas(settings_for(tmp_path), [units_check(NGINX)])
    await atlas.tick_once(at(24, 2, 0))
    assert fleet_of(atlas, at(24, 2, 0) + FLEET_STALE * UNITS_EVERY)["nginx"] == "ok"
    assert fleet_of(atlas, at(24, 2, 0) + (FLEET_STALE + 1) * UNITS_EVERY)["nginx"] == (
        "no reading since 2:00 AM"
    )


async def digest_world(settings, tmp_path):
    """Recorded findings in Atlas's own store: from the recorded snapshot (journal past its
    cap, the exited container) since Saturday, and nginx failed and back early on Tuesday."""
    world = World(settings.state_dir)
    found = await snapshot_findings(tmp_path / "snap", at(21, 9, 0), store=world.store)
    nginx = await world.fail("nginx", at(24, 2, 14))
    nginx = await world.heal("nginx", at(24, 2, 58))
    return world, found, nginx


async def test_the_digest_fires_at_the_watch_lists_time_eastern(tmp_path):
    settings = settings_for(tmp_path)
    world, found, nginx = await digest_world(settings, tmp_path)
    clock = Clock(DIGEST - 2 * MIN)
    fetches = Fetches()
    atlas = Atlas(settings, [], clock=clock, fetch=fetches)
    seen_before = []
    naps = Naps(clock, stop=3)

    async def nap(seconds):
        seen_before.append(atlas.outbox.get("digest:2026-11-24"))
        await naps(seconds)

    atlas.sleep = nap
    with pytest.raises(asyncio.CancelledError):
        await atlas.run_digests()
    assert seen_before[0] is None  # nothing two minutes before
    assert naps.calls[:2] == [120.0, 300.0]  # to the digest time, then toward tomorrow in naps
    row = atlas.outbox.get("digest:2026-11-24")
    assert fetches.urls == [f"{BOARD_URL}?dates=20261124"]
    exited, journal = found["container:batch"], found["journal"]
    text = row.text
    went_down, back = at(24, 2, 14) + (FAILS - 1) * MIN, at(24, 2, 58)  # the world's own times
    assert (nginx.first_seen, nginx.recovered_at) == (went_down, back)
    wall_owner = OWNERS.get(journal.owner, journal.owner)  # a label with no display name
    assert text.startswith(
        "[shadow] Morning digest, Tuesday November 24\n\n"
        f"NEW\n#{nginx.id} nginx down {hhmm(went_down)} to {clock_text(back)}, recovered\n\n"
        f"STILL OPEN\n#{exited.id} {exited.title}, open 2 days, {OWNERS[exited.owner]}\n\n"
        f"HEADING FOR A WALL\n#{journal.id} {journal.title}, {wall_owner}\n\n"
        f"TODAY\n{GAMES_LINE}\n\n"
        "FLEET\n"
    )
    fleet = text.split("FLEET\n")[1].splitlines()
    # the world's runner last read the units at the heal and the snapshot on Saturday
    assert f"nginx: no reading since {clock_text(back)}" in fleet
    assert f"docker: no reading since {clock_text(back)}" in fleet
    assert "ssh: no reading yet" in fleet
    saturday = at(21, 9, 0) + (SNAPSHOT_FAILURES - 1) * MIN
    assert f"web: no reading since Sat Nov 21, {clock_text(saturday)}" in fleet
    assert len(fleet) == len(settings.watch.units) + len(settings.watch.containers)
    assert "WEEK" not in text  # a Tuesday


def test_the_next_digest_counts_the_hour_daylight_saving_adds():
    assert next_digest(DIGEST - MIN, DIGEST_AT) == DIGEST
    assert next_digest(DIGEST, DIGEST_AT) == DIGEST + timedelta(days=1)
    saturday = at(31, DIGEST_AT.hour, DIGEST_AT.minute, month=10)
    sunday = next_digest(saturday, DIGEST_AT)
    assert sunday == at(1, DIGEST_AT.hour, DIGEST_AT.minute) and sunday.utcoffset() == timedelta(
        hours=-5
    )
    assert sunday.astimezone(UTC) - saturday.astimezone(UTC) == timedelta(hours=25)


async def test_the_digest_after_the_clocks_go_back_still_lands_at_its_time(tmp_path):
    settings = settings_for(tmp_path)
    saturday = at(31, DIGEST_AT.hour, DIGEST_AT.minute, month=10)
    clock = Clock(saturday - MIN)
    atlas = Atlas(settings, [], clock=clock, fetch=Fetches())
    naps = Naps(clock, until=lambda: atlas.outbox.get("digest:2026-11-01") is not None)
    atlas.sleep = naps
    with pytest.raises(asyncio.CancelledError):
        await atlas.run_digests()
    assert naps.calls[0] == 60.0
    assert sum(naps.calls[1:-1]) == 25 * 3600  # Saturday's time in EDT to Sunday's in EST
    assert atlas.outbox.get("digest:2026-10-31") is not None


async def test_the_digest_is_sent_once_a_day_even_across_restarts(tmp_path):
    settings = settings_for(tmp_path)
    first = Atlas(settings, [], clock=Clock(DIGEST), fetch=Fetches())
    assert await first.digest_once(DIGEST) is True
    again = Fetches()
    restarted = Atlas(settings, [], clock=Clock(DIGEST + MIN), fetch=again)
    assert await restarted.digest_once(DIGEST + MIN) is False
    assert again.urls == []  # it did not even build the text


async def test_a_late_start_sends_the_missed_digest_at_once(tmp_path):
    settings = settings_for(tmp_path)
    clock = Clock(at(24, 9, 15))
    naps = Naps(clock, stop=1)
    atlas = Atlas(settings, [], clock=clock, sleep=naps, fetch=Fetches())
    with pytest.raises(asyncio.CancelledError):
        await atlas.run_digests()
    assert atlas.outbox.get("digest:2026-11-24") is not None
    assert naps.calls == [300.0]


@pytest.mark.parametrize("fetch", [Fetches(fail=asyncio.TimeoutError()), Fetches(status=503)])
async def test_a_schedule_that_cannot_be_read_still_sends_the_digest(tmp_path, fetch, caplog):
    settings = settings_for(tmp_path)
    atlas = Atlas(settings, [], fetch=fetch)
    assert await atlas.digest_once(DIGEST) is True
    text = atlas.outbox.get("digest:2026-11-24").text
    watched = settings.watch
    unseen = [f"{u.name}: no reading yet" for u in watched.units]
    unseen += [f"{c.name}: no reading yet" for c in watched.containers]
    assert text == (
        "[shadow] Morning digest, Tuesday November 24\n"
        "All quiet. Nothing new, nothing open.\n\n"
        "TODAY\nSchedule unavailable.\n\n"
        "FLEET\n" + "\n".join(unseen)
    )
    assert "the scoreboard could not be read" in caplog.text


async def test_the_digest_puts_a_new_wall_under_the_wall_and_never_shows_an_accepted_one(
    tmp_path,
):
    settings = settings_for(tmp_path)
    store = Store(settings.state_dir / "atlas.db")
    found = await snapshot_findings(tmp_path / "snap", at(23, 9, 0), store=store)
    exited, journal = found["container:batch"], found["journal"]
    atlas = Atlas(settings, [], fetch=Fetches())
    open_, new, wall = atlas.digest_parts(DIGEST)
    assert [f.id for f in new] == [exited.id] and open_ == []
    assert [f.id for f in wall] == [journal.id]
    tomorrow = DIGEST + timedelta(days=1)
    open_, new, wall = atlas.digest_parts(tomorrow)  # a day on, the exited container is not new
    assert [f.id for f in open_] == [exited.id] and new == []
    store.accept(exited.id, "a test container, on the care list", at(24, 9, 0))
    open_, new, wall = atlas.digest_parts(tomorrow)
    assert open_ == [] and new == [] and [f.id for f in wall] == [journal.id]


async def test_mondays_digest_carries_the_week(tmp_path):
    settings = settings_for(tmp_path)
    await weekly_world(settings.state_dir)
    atlas = Atlas(settings, [], fetch=Fetches())
    monday = at(23, DIGEST_AT.hour, DIGEST_AT.minute)
    assert await atlas.digest_once(monday) is True
    text = atlas.outbox.get("digest:2026-11-23").text
    week = text.split("WEEK\n")[1].splitlines()
    assert "Disk /: +1.0 GiB" in week and "Disk /boot: +0.5 GiB" in week
    assert any(line.startswith("Uptime nginx: ") for line in week)
    assert not any(line.startswith("Uptime ssh") for line in week)


# ---- commands, DMs as they are recorded, and what a crash is ------------------------------


async def test_a_command_that_fails_still_answers_with_the_shadow_label(
    tmp_path, monkeypatch, caplog
):
    settings = settings_for(tmp_path)
    atlas = Atlas(settings, [units_check(NGINX, {"nginx": dict(FAILED)})])
    for minute in range(0, FAILS):
        await atlas.tick_once(at(24, 9, minute))
    found = atlas.store.find("units", "unit:nginx")

    def locked(finding_id, reason, at):
        raise sqlite3.OperationalError(f"database is locked near {PASSWORD}")  # injected

    monkeypatch.setattr(atlas.store, "accept", locked)
    try:
        reply = await atlas.on_command(f"accept {found.id} restarting it")
    except Exception as exc:
        reply = f"raised {type(exc).__name__}"
    assert reply == "[shadow] I could not do that; the details are in my log."
    # the log keeps the type and the frames (as the runner does), never the message
    assert "the owner's command failed: OperationalError" in caplog.text
    assert "in locked" in caplog.text and PASSWORD not in caplog.text
    live = Atlas(settings_for(tmp_path, ATLAS_SHADOW="off"), [])
    assert await live.on_command(f"accept {MISSING_FINDING_ID} none") == (
        f"No finding #{MISSING_FINDING_ID}."
    )


async def test_a_dm_is_queued_the_moment_its_change_is_recorded(tmp_path):
    """A recorded reopened critical: its tick is cancelled (a stop) while another check still
    reads, right after the record, and the DM is already in the outbox."""
    settings = settings_for(tmp_path)
    injected = {"nginx": dict(FAILED)}
    page = json.loads((FIXTURES / "web" / "page.json").read_text())
    hang = asyncio.Event()

    async def fetch(url, timeout_s):
        if hang.is_set():
            await asyncio.Event().wait()  # this read never answers
        return page["status"], page["body"]

    web = WebCheck(settings.watch.configured["web"], fetch, **pace("web"))
    clock = Clock(at(24, 9, 0))
    atlas = Atlas(settings, [units_check(NGINX, injected), web], clock=clock)
    for minute in range(0, FAILS):
        await atlas.tick_once(at(24, 9, minute))
    found = atlas.store.find("units", "unit:nginx")
    clock.now = at(24, 9, FAILS)
    assert (await atlas.on_command(f"accept {found.id} restarting it")).startswith("[shadow]")
    injected["nginx"]["Result"] = "exit-code"  # the evidence changes
    hang.set()
    changing = at(24, 9, FAILS + 1)
    ticking = asyncio.create_task(atlas.tick_once(changing))
    await until(lambda: any(k.startswith(f"reopened:{found.id}:") for k in outbox_keys(atlas)))
    assert not ticking.done()  # the web check still reads
    ticking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ticking
    keys = [k for k in outbox_keys(atlas) if k.startswith(f"reopened:{found.id}:")]
    reopened = atlas.store.get(found.id)
    assert atlas.outbox.get(keys[0]).text == critical_text(
        reopened, now=changing, shadow=True, owners=OWNERS
    )


async def test_a_fold_that_fails_in_one_check_leaves_the_others_dms_queued(tmp_path, monkeypatch):
    """One tick, two checks: the host check's writes fail (injected), and the recorded
    certificate, read on the day it is critical, opens and is DMed all the same."""
    settings = settings_for(tmp_path)
    clock = Clock(CRIT_DAY)
    atlas = Atlas(settings, [host_check(), cert_check(clock)], clock=clock)
    real_record = atlas.store.record

    def record(obs, at, **kwargs):
        if obs.check == "host":
            raise sqlite3.OperationalError("database is locked")
        return real_record(obs, at, **kwargs)

    monkeypatch.setattr(atlas.store, "record", record)
    try:
        await atlas.tick_once(clock())
        outcome = "no error"
    except sqlite3.OperationalError:
        outcome = "the tick reported the host failure"
    found = atlas.store.find("certs", f"cert:{CERT_DOMAIN}")
    assert found is not None and found.urgency == Urgency.CRITICAL  # not orphaned
    assert atlas.outbox.used(f"critical:{found.id}")
    assert outcome == "the tick reported the host failure"


async def test_an_accepted_finding_that_recovers_stays_out_of_the_digest(tmp_path):
    settings = settings_for(tmp_path)
    world = World(settings.state_dir)
    nginx = await world.fail("nginx", at(24, 3, 0))
    world.store.accept(nginx.id, "restarting it by hand", at(24, 3, 5))
    back = await world.heal("nginx", at(24, 3, 20))
    assert (back.status, back.accepted_reason) == ("recovered", "restarting it by hand")
    atlas = Atlas(settings, [], fetch=Fetches())
    open_, new, wall = atlas.digest_parts(DIGEST + timedelta(days=1))
    assert nginx.id not in [f.id for f in open_ + new + wall]
    assert world.store.findings_since(at(24, 0)) == []


async def test_anything_a_task_raises_but_a_stop_is_a_crash(tmp_path, caplog):
    clock = Clock(at(24, 3, 0))
    naps = Naps(clock)
    runs = []

    async def tick():
        runs.append(clock())
        if len(runs) == 1:
            raise asyncio.CancelledError()  # raised inside the task: no stop asked for it
        if len(runs) == 2:
            raise SystemExit(3)
        await stop()

    supervisor = Supervisor(
        Outbox(Store(tmp_path / "atlas.db"), clock, backoff=OUTBOX_BACKOFF),
        clock=clock,
        sleep=naps,
        **SUPERVISOR,
    )
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "tick", tick)
    assert len(runs) == 3 and naps.calls == [wait_of(1), wait_of(2)]
    assert "task tick crashed: CancelledError" in caplog.text
    assert "task tick crashed: SystemExit" in caplog.text


async def test_serve_fails_when_the_tasks_end_without_a_stop(tmp_path, caplog):
    settings = settings_for(tmp_path)

    class Ends(FakeClient):
        async def start(self, token):
            self.token = token
            await stop()  # its task is cancelled, but no stop was asked for

    serving = serve(
        settings,
        clock=Clock(DIGEST - 2 * MIN),
        sleep=Asleep(),
        fetch=Fetches(),
        client_factory=lambda *args: Ends(*args),
        build=lambda s, clock: [],
    )
    assert await asyncio.wait_for(serving, 5) == 1
    assert "Atlas's tasks ended without a stop" in caplog.text


async def test_a_generator_exit_is_never_taken_for_a_crash(tmp_path):
    clock = Clock(at(24, 3, 0))
    runs = []

    async def tick():
        runs.append(clock())
        if len(runs) == 1:
            raise GeneratorExit
        await stop()

    supervisor = Supervisor(
        Outbox(Store(tmp_path / "atlas.db"), clock, backoff=OUTBOX_BACKOFF),
        clock=clock,
        sleep=Naps(clock),
        **SUPERVISOR,
    )
    try:
        await kept(supervisor, "tick", tick)
        outcome = "returned"
    except GeneratorExit:
        outcome = "GeneratorExit went through"
    except asyncio.CancelledError:
        outcome = "taken for a crash, restarted, then stopped"
    assert outcome == "GeneratorExit went through" and len(runs) == 1


# ---- a change and its DM in one transaction ---------------------------------------------


def outbox_fails_once(atlas, monkeypatch):
    """The outbox's write of a DM raises the store's error once (failure injection: a full or
    locked database between the record and its DM), then works again."""
    real, calls = atlas.outbox.queue, []

    def queue(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 1:
            raise sqlite3.OperationalError("database or disk is full")
        return real(*args, **kwargs)

    monkeypatch.setattr(atlas.outbox, "queue", queue)
    return calls


async def tick_reporting(atlas, now):
    """One tick; the store error it raised, if any (the supervisor would log it)."""
    try:
        return await atlas.tick_once(now)
    except sqlite3.OperationalError as exc:
        return exc


async def test_a_recovery_whose_dm_cannot_be_stored_is_not_recorded_either(tmp_path, monkeypatch):
    """The recorded unit, failure-injected down, confirmed and DMed; back up, its recovery is
    due when the DM's write fails: neither lands (the finding is still open, no recovery DM).
    The next tick records the recovery and its DM together, so the owner is told it is back."""
    injected = {"nginx": dict(FAILED)}
    atlas = Atlas(settings_for(tmp_path), [units_check(NGINX, injected)])
    for minute in range(FAILS):
        await atlas.tick_once(at(24, 2, minute))
    found = atlas.store.find("units", "unit:nginx")
    assert outbox_keys(atlas) == [f"critical:{found.id}"]
    injected.clear()
    back = 10
    for minute in range(back, back + HOLD):  # ok, but inside the recovery hold
        assert await atlas.tick_once(at(24, 2, minute)) == []
    calls = outbox_fails_once(atlas, monkeypatch)
    due = at(24, 2, back + HOLD)  # the hold has passed: recovery due
    failed = await tick_reporting(atlas, due)
    assert isinstance(failed, sqlite3.OperationalError) and calls == [f"recovery:{found.id}"]
    assert atlas.store.get(found.id).status == "open"
    assert outbox_keys(atlas) == [f"critical:{found.id}"]
    assert await atlas.tick_once(due + MIN) == [f"recovery:{found.id}"]
    recovered = atlas.store.get(found.id)
    assert (recovered.status, recovered.recovered_at) == ("recovered", due + MIN)
    assert atlas.outbox.get(f"recovery:{found.id}").text == recovery_text(
        recovered, recovered.recovered_at - recovered.first_seen, shadow=True
    )


async def test_a_critical_whose_dm_cannot_be_stored_is_not_opened_either(tmp_path, monkeypatch):
    """The confirming failure's record and its critical DM: the DM's write fails, so the
    finding is not opened and its observation is not kept (the unconfirmed failures before it
    never reach the store). The next failure opens it with its DM in the same transaction."""
    injected = {"nginx": dict(FAILED)}
    atlas = Atlas(settings_for(tmp_path), [units_check(NGINX, injected)])
    for minute in range(FAILS - 1):
        await atlas.tick_once(at(24, 2, minute))
    outbox_fails_once(atlas, monkeypatch)
    failed = await tick_reporting(atlas, at(24, 2, FAILS - 1))  # the confirming failure
    assert isinstance(failed, sqlite3.OperationalError)
    assert atlas.store.find("units", "unit:nginx") is None
    assert outbox_keys(atlas) == []
    assert atlas.store.history("units", at(24, 0)) == []
    queued = await atlas.tick_once(at(24, 2, FAILS))
    found = atlas.store.find("units", "unit:nginx")
    assert (found.status, found.first_seen) == ("open", at(24, 2, FAILS))
    assert queued == [f"critical:{found.id}"] == outbox_keys(atlas)


# ---- retention ---------------------------------------------------------------------------

PRUNED = r"pruned (\d+) observations and (\d+) readings older than (\d+) days"


async def test_the_daily_prune_drops_old_rows_and_keeps_findings_and_the_outbox(tmp_path, caplog):
    """Recorded rows at moved clocks: the recorded unit failure-injected down (confirmed, its
    critical DM queued) and the recorded statvfs readings, beyond the watch list's retention
    and inside it. The daily job (with the digest) prunes observations and readings older than
    the retention, once a day; never a finding, never the outbox. The log holds counts only."""
    settings = settings_for(tmp_path)
    days = settings.watch.retention.days
    now, keep = DIGEST, timedelta(days=days)
    cutoff = now - keep
    injected = {"nginx": dict(FAILED)}
    clock = Clock(cutoff - timedelta(days=10))
    units = units_check(NGINX, injected, clock=clock)
    atlas = Atlas(settings, [units, host_check()], clock=clock, fetch=Fetches())
    for _ in range(FAILS):  # confirmed down long before the retention, its DM queued
        await atlas.tick_once(clock())
        clock.advance(60)
    found = atlas.store.find("units", "unit:nginx")
    injected.clear()
    for when in (cutoff - timedelta(hours=1), cutoff + timedelta(hours=1), now - timedelta(days=1)):
        clock.now = when
        await atlas.tick_once(when)
    far = cutoff - timedelta(days=30)
    kept_before = {check: atlas.store.history(check, far) for check in ("units", "host")}
    old = sum(1 for rows in kept_before.values() for t, _ in rows if t < cutoff)
    keys = [f"disk:{mount}" for mount in MOUNTS]
    readings = {k: atlas.store.readings("host", k, far) for k in keys}
    old_readings = sum(1 for rows in readings.values() for t, _ in rows if t < cutoff)
    assert old > 0 and old_readings > 0
    finding_before, outbox_before = atlas.store.get(found.id), outbox_keys(atlas)
    clock.now = now
    atlas.sleep = Naps(clock, stop=3)  # the digest at its time, then two more wakes that day
    with caplog.at_level(logging.INFO, logger="atlas"), pytest.raises(asyncio.CancelledError):
        await atlas.run_digests()
    for check, rows in kept_before.items():
        assert atlas.store.history(check, far) == [(t, ok) for t, ok in rows if t >= cutoff]
    for key, rows in readings.items():
        assert atlas.store.readings("host", key, far) == [(t, v) for t, v in rows if t >= cutoff]
        assert [t for t, _ in atlas.store.readings("host", key, far)] == [
            cutoff + timedelta(hours=1),
            now - timedelta(days=1),
        ]
    assert atlas.store.get(found.id) == finding_before  # first seen long before: kept
    assert outbox_keys(atlas) == outbox_before + ["digest:2026-11-24"]
    lines = [r.getMessage() for r in caplog.records if re.fullmatch(PRUNED, r.getMessage())]
    assert lines == [
        f"pruned {old} observations and {old_readings} readings older than {days} days"
    ]


def test_the_retention_is_read_from_the_watch_list_and_never_shorter_than_the_week(tmp_path):
    from .helpers import GONE

    assert settings_for(tmp_path).watch.retention.days == LISTED["retention"]["days"]
    week = "retention.days must be a whole number of at least 7 (the digest's WEEK reads a week)"
    for value in (6, 0, "forever", True):
        assert f"watch list: {week}" in problems(tmp_path, changed(("retention", "days"), value))
    assert "watch list: retention is missing" in problems(tmp_path, changed(("retention",), GONE))


# ---- container flapping ------------------------------------------------------------------


# The flap tests' snapshot max age (moved configuration): a day, longer than any of them runs,
# so the recorded snapshot, read as recorded from its own time on, never reads stale.
FLAP_MAX_AGE = timedelta(days=1)


class Flaps:
    """The recorded snapshot read at each reading as recorded (its taken_at untouched), from its
    recorded time on, the recorded production container `web` failure-injected to "exited" on
    the readings `down(n)` names. Its max age is moved to FLAP_MAX_AGE (configuration). The
    check runs at its own interval on the watch list's flapping rule, whose share is moved to a
    quarter so that a container down every fourth reading is flapping while its failures are
    further apart than a failing check confirms within."""

    def __init__(self, tmp_path):
        data = changed(("container_flapping", "down_share"), "1/4")
        data["snapshot"]["max_age_min"] = FLAP_MAX_AGE // MIN
        self.settings = settings_for(tmp_path, data)
        self.start = TAKEN
        self.clock = Clock(self.start)
        self.max_age = self.settings.watch.configured["snapshot"].max_age
        assert self.max_age == FLAP_MAX_AGE
        self.path = self.settings.watch.configured["snapshot"].path
        self.check = self.build()
        self.atlas = Atlas(self.settings, [self.check], clock=self.clock)
        self.n = 0
        self.rule = self.settings.watch.configured["snapshot"].flapping
        self.interval = self.check.interval
        self.step = round(1 / self.rule.share)  # one reading in `step` down is the share

    def one_in_step(self, n):
        """Reading n is down: one in every `step` readings."""
        return n % self.step == 0

    @property
    def calm_readings(self):
        """Readings that outlast the window and the check's own hold, with a margin."""
        return self.window_readings + int(SNAPSHOT_CONFIRM.within / self.interval) + 5

    def build(self):
        return {c.name: c for c in build_checks(self.settings, clock=self.clock)}["snapshot"]

    def reading(self, down: bool) -> dict:
        data = copy.deepcopy(SNAPSHOT)
        if down:
            container = next(c for c in data["docker"]["containers"] if c["name"] == "web")
            container["state"] = "exited"
        return data

    async def run(self, readings: int, down) -> list[str]:
        queued = []
        for _ in range(readings):
            assert self.clock() - TAKEN <= self.max_age, "the run outlasts the moved max age"
            self.path.write_text(json.dumps(self.reading(down(self.n))))
            queued += await self.atlas.tick_once(self.clock())
            self.clock.advance(self.interval.total_seconds())
            self.n += 1
        return queued

    def find(self, key):
        return self.atlas.store.find("snapshot", key)

    @property
    def window_readings(self):
        """Readings that span the flapping window."""
        return int(self.rule.within / self.interval)


async def test_a_container_down_every_fourth_reading_is_one_critical_then_one_recovery(tmp_path):
    """Down in a quarter of its readings (the moved share) for two hours: its failures are four
    readings apart, so the per-reading rule alone never confirms it; once the readings span the
    window it keeps going down, on its own key. One DM; once it is steady, one recovery after a
    window with no down reading (and the check's own hold)."""
    flaps = Flaps(tmp_path)
    rule = flaps.rule
    gap = flaps.step * flaps.interval
    assert (SNAPSHOT_CONFIRM.failures - 1) * gap > SNAPSHOT_CONFIRM.within
    total = int(timedelta(hours=2) / flaps.interval)
    queued = await flaps.run(total, flaps.one_in_step)
    found = flaps.find(FLAP)
    assert queued == [f"critical:{found.id}"]
    assert (found.urgency, found.owner) == (Urgency.CRITICAL, "app")
    # judged once the readings span the window: the reading where the container is down in at
    # least the share of the window's readings, in two or more spells; the check's own confirm
    # then counts the failed readings (the container's own, and the flapping ones) it reads
    window = flaps.window_readings

    down = flaps.one_in_step

    def counts(n):
        """The downs and the separate spells in the window of readings ending at n."""
        span = range(max(0, n - window + 1), n + 1)
        downs = [m for m in span if down(m)]
        return len(span), len(downs), sum(1 for m in downs if m - 1 not in downs)

    def flapping(n):
        size, downs, spells = counts(n)
        return n >= window and spells >= 2 and Fraction(downs, size) >= rule.share

    begins = next(n for n in range(200) if flapping(n))
    reach = int(SNAPSHOT_CONFIRM.within / flaps.interval)

    def failing(n):
        return down(n) or n >= begins

    confirmed = next(
        n
        for n in range(begins, 200)
        if sum(1 for m in range(n - reach, n + 1) if failing(m)) >= SNAPSHOT_CONFIRM.failures
    )
    assert found.first_seen == flaps.start + confirmed * flaps.interval
    assert found.title == "container web keeps going down"
    size, downs, spells = counts(confirmed)
    plural = "" if spells == 1 else "s"
    assert found.evidence.endswith(
        f"down in {downs} of {size} readings within {rule.within}, "
        f"in {spells} separate spell{plural}"
    )
    last_down = flaps.start + max(n for n in range(total) if down(n)) * flaps.interval
    calm = await flaps.run(flaps.calm_readings, lambda n: False)
    assert calm == [f"recovery:{found.id}"]
    back = flaps.atlas.store.get(found.id).recovered_at
    assert last_down + rule.within + SNAPSHOT_CONFIRM.within <= back
    assert back <= last_down + rule.within + SNAPSHOT_CONFIRM.within + 2 * flaps.interval


async def test_two_spells_that_reach_the_share_are_a_flap(tmp_path):
    """Two short spells down inside one window, the share of its readings reached: two spells
    are enough to keep going down (one spell is a plain outage)."""
    flaps = Flaps(tmp_path)
    window = flaps.window_readings
    warm = window + 5
    await flaps.run(warm, lambda n: False)  # the window is covered
    # the share of the window's readings, split into two spells with an up reading between
    downs = -(-window // flaps.step)  # the least number of down readings that reach the share
    first, second = downs // 2, downs - downs // 2
    gap = 2
    spells = {*range(warm, warm + first), *range(warm + first + gap, warm + first + gap + second)}
    seen, real_run = [], flaps.check.run

    async def run():
        out = await real_run()
        seen.extend(o for o in out if o.key == FLAP and not o.ok)
        return out

    flaps.check.run = run
    await flaps.run(first + gap + second, lambda n: n in spells)
    await flaps.run(flaps.calm_readings, lambda n: False)
    flapped = [o for o in seen if o.title == "container web keeps going down"]
    assert flapped and flapped[0].evidence.endswith("in 2 separate spells")


async def test_one_long_outage_is_the_containers_own_finding_never_a_flap(tmp_path):
    """A whole window down in one spell (over the share, failure-injected) is the plain
    container down it always was: DMed once, and back once the check's own hold has passed
    (the flapping rule neither renames it nor holds its recovery for a window)."""
    flaps = Flaps(tmp_path)
    warm = flaps.window_readings + 5
    await flaps.run(warm, lambda n: False)  # the window is covered
    spell = flaps.window_readings
    queued = await flaps.run(spell + 15, lambda n: warm <= n < warm + spell)
    down = flaps.find(FLAP)
    assert queued == [f"critical:{down.id}", f"recovery:{down.id}"]
    assert down.title == "container web is not running well"
    assert down.evidence == "state=exited health=None"
    back_up = flaps.start + (warm + spell) * flaps.interval
    assert back_up + SNAPSHOT_CONFIRM.within <= down.recovered_at
    assert down.recovered_at <= back_up + SNAPSHOT_CONFIRM.within + flaps.interval


async def test_an_accepted_flapping_container_stays_accepted_while_its_counts_move(tmp_path):
    """Accepted, it holds while its live counts move (one reading missed, as a held-up tick
    would): the condition is the rule, not the counts."""
    flaps = Flaps(tmp_path)
    await flaps.run(flaps.window_readings + 10, flaps.one_in_step)
    found = flaps.find(FLAP)
    flaps.atlas.store.accept(found.id, "the owner's restart policy test", flaps.clock())
    seen, real_run = [], flaps.check.run

    async def run():
        out = await real_run()
        seen.extend(o.evidence for o in out if o.key == FLAP and not o.ok)
        return out

    flaps.check.run = run
    flaps.clock.advance(flaps.interval.total_seconds())  # one reading missed
    assert await flaps.run(3 * flaps.window_readings, flaps.one_in_step) == []
    assert set(seen) - {found.evidence}  # the counts moved
    assert flaps.atlas.store.get(found.id).status == "accepted"


async def test_after_a_restart_an_open_flap_waits_a_window_before_it_can_recover(tmp_path):
    """A new check (a restart) has no readings yet: until they span the window a running reading
    cannot say the container is clean, so the open flapping finding neither recovers (by
    absence or by a running reading) nor is told again."""
    flaps = Flaps(tmp_path)
    await flaps.run(flaps.window_readings + 10, flaps.one_in_step)
    found = flaps.find(FLAP)
    restarted = flaps.build()
    flaps.check = restarted
    flaps.atlas = Atlas(flaps.settings, [restarted], clock=flaps.clock)
    assert await flaps.run(flaps.window_readings, flaps.one_in_step) == []
    assert FLAP in restarted.unknown_prefixes
    assert flaps.atlas.store.get(found.id).status == "open"


# ---- one container outage, one finding, one DM -------------------------------------------

# Crash-loop shapes, one reading per interval: down(n) for reading n of the shape. Each gave
# two criticals and two recoveries when the flap had a key of its own.
SHAPES = {
    "one outage with a single running reading inside it": (11, lambda n: n != 5),
    "a crash loop, each crash two readings with one up between": (30, lambda n: n % 3 != 2),
    "down every other reading": (30, lambda n: n % 2 == 0),
    "down every third reading": (30, lambda n: n % 3 == 0),
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
@pytest.mark.parametrize("warm", [True, False], ids=["after-the-warm-up", "from-the-start"])
async def test_each_crash_loop_shape_is_one_critical_and_one_recovery(tmp_path, shape, warm):
    """The recorded snapshot, the container's state failure-injected "exited" in each shape,
    then steady: one finding on the container's own key, one critical DM and one recovery DM,
    through the runner and the DM path."""
    readings, down = SHAPES[shape]
    flaps = Flaps(tmp_path)
    if warm:
        assert await flaps.run(flaps.window_readings + 5, lambda n: False) == []
    start = flaps.n
    queued = await flaps.run(readings, lambda n: down(n - start))
    queued += await flaps.run(flaps.calm_readings, lambda n: False)
    found = flaps.find(FLAP)
    assert queued == [f"critical:{found.id}", f"recovery:{found.id}"]
    assert outbox_keys(flaps.atlas) == queued
    assert [k for k in outbox_keys(flaps.atlas) if "flap" in k] == []


# ---- Atlas runs at the watch list's pace ---------------------------------------------------


def paced(tmp_path, **timing):
    """The test watch list's settings with `timing` fields set in the watch list."""
    data = copy.deepcopy(LISTED)
    data["timing"].update(timing)
    return settings_for(tmp_path, data)


async def test_the_tick_is_the_watch_lists(tmp_path):
    tick = LISTED["timing"]["tick_s"] * 2  # a moved tick every check is still on
    settings = paced(tmp_path, tick_s=tick)
    clock = Clock(at(24, 3, 0))
    naps = Naps(clock, stop=2)
    atlas = Atlas(settings, [units_check(NGINX)], clock=clock, sleep=naps)
    with pytest.raises(asyncio.CancelledError):
        await atlas.run_ticks()
    assert naps.calls == [float(tick), float(tick)]
    odd = units_check(NGINX)  # at the watch list's interval: on the tick
    odd.interval = timedelta(seconds=tick * 3 / 2)
    with pytest.raises(ValueError, match=f"not a multiple of the {timedelta(seconds=tick)} tick"):
        Atlas(settings, [odd])


async def test_the_runners_cut_off_and_fact_read_are_the_watch_lists(tmp_path):
    cut_off = LISTED["timing"]["cut_off_s"] + 30
    read = LISTED["timing"]["fact_read"]
    moved = {"failures": read["failures"] + 1, "within_min": read["within_min"] + 14}
    settings = paced(tmp_path, cut_off_s=cut_off, fact_read=moved)
    atlas = Atlas(settings, [])
    assert atlas.runner.cut_off == timedelta(seconds=cut_off)
    assert atlas.runner.fact_read == Confirm(
        moved["failures"], timedelta(minutes=moved["within_min"])
    )
    assert atlas.first_tick_wait == timedelta(seconds=2 * cut_off)


def test_the_outbox_backoff_is_the_watch_lists(tmp_path):
    recorded = LISTED["timing"]["outbox_backoff_s"]
    moved = [recorded[0] * 2, recorded[1] * 2]
    atlas = Atlas(paced(tmp_path, outbox_backoff_s=moved), [])
    assert [atlas.outbox.backoff(n) for n in (1, 2, 3)] == [
        timedelta(seconds=moved[0]),
        timedelta(seconds=moved[1]),
        timedelta(seconds=moved[1]),
    ]


async def test_the_client_sends_at_the_watch_lists_pace(tmp_path):
    every = LISTED["timing"]["send_every_s"] * 3
    settings = paced(tmp_path, send_every_s=every)
    clients = []

    def client_factory(*args):
        clients.append(FakeClient(*args))
        return clients[-1]

    atlas = Atlas(settings, [], client_factory=client_factory)
    running = asyncio.create_task(atlas.run_client())
    await until(lambda: clients and clients[0].token)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert clients[0].args[3] == timedelta(seconds=every)


async def test_the_supervisor_restarts_at_the_watch_lists_pace(tmp_path):
    window = LISTED["timing"]["crash_window_min"] * 3
    settings = paced(
        tmp_path, restart_backoff_s=[1, 2], crash_window_min=window, crashes_to_report=2
    )
    clock = Clock(at(24, 3, 0))
    store = Store(tmp_path / "atlas.db")
    outbox = Outbox(store, clock, backoff=OUTBOX_BACKOFF)
    supervisor = Supervisor.paced(outbox, settings.watch.timing, clock=clock, sleep=Naps(clock))

    async def crash():
        raise sqlite3.OperationalError("disk I/O error")  # injected

    naps = supervisor.sleep = Naps(clock, stop=2)  # two crashes, then the stop
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "tick", crash)
    assert naps.calls == [1.0, 2.0]
    # two crashes within the window are a loop: reported at the second
    assert [k for k in outbox_keys_of(store) if k.startswith("crashing:")] == [
        "crashing:tick:2026-11-24"
    ]
    supervisor.sleep = naps = Naps(clock, stop=3)  # a later run: the last wait repeats
    with pytest.raises(asyncio.CancelledError):
        await kept(supervisor, "tick", crash)
    assert naps.calls == [1.0, 2.0, 2.0]


async def test_fleet_staleness_is_the_watch_lists(tmp_path):
    stale = FLEET_STALE + 1
    atlas = Atlas(paced(tmp_path, fleet_stale_intervals=stale), [units_check(NGINX)])
    await atlas.tick_once(at(24, 2, 0))
    assert fleet_of(atlas, at(24, 2, 0) + stale * UNITS_EVERY)["nginx"] == "ok"
    assert fleet_of(atlas, at(24, 2, 0) + (stale + 1) * UNITS_EVERY)["nginx"] == (
        "no reading since 2:00 AM"
    )


async def test_fleet_staleness_counts_the_units_checks_own_interval(tmp_path):
    every = 2 * LISTED["checks"]["units"]["every_min"]
    entry = {"every_min": every, "failures": 2, "within_min": 2 * every}
    data = changed(("checks", "units"), entry)
    atlas = Atlas(settings_for(tmp_path, data), [units_check(NGINX)])
    await atlas.tick_once(at(24, 2, 0))
    gap = FLEET_STALE * every * MIN  # that many of the check's own intervals
    assert fleet_of(atlas, at(24, 2, 0) + gap)["nginx"] == "ok"
    assert fleet_of(atlas, at(24, 2, 0) + gap + MIN)["nginx"] == "no reading since 2:00 AM"


async def test_a_dm_names_the_owner_by_the_watch_lists_display_name(tmp_path):
    data = changed(("owners", "app"), "the app crew")
    atlas = Atlas(settings_for(tmp_path, data), [units_check(NGINX, {"nginx": FAILED})])
    for minute in range(FAILS):
        await atlas.tick_once(at(24, 2, minute))
    found = atlas.store.find("units", "unit:nginx")
    assert "Owner: the app crew." in atlas.outbox.get(f"critical:{found.id}").text
    tomorrow = DIGEST + timedelta(days=1)
    digest = atlas.digest_parts(tomorrow)
    assert digest[0] == [found]
    await atlas.digest_once(tomorrow)
    assert ", the app crew" in atlas.outbox.get("digest:2026-11-25").text


async def test_the_start_log_names_each_check_built(tmp_path, caplog):
    """The checks the watch list configures, by name, in the log line of the start."""
    settings = settings_for(tmp_path)
    clients = []

    def client_factory(*args):
        clients.append(FakeClient(*args))
        return clients[-1]

    async def read_nothing():
        return []

    def build(settings, clock):
        built = build_checks(settings, clock=clock)
        for check in built:
            check.run = read_nothing  # the start log is under test, not the reads
        return built

    stop = asyncio.Event()
    with caplog.at_level(logging.INFO, logger="atlas"):
        serving = asyncio.create_task(
            serve(
                settings,
                clock=Clock(DIGEST - 2 * MIN),
                sleep=Asleep(),
                fetch=Fetches(),
                client_factory=client_factory,
                build=build,
                stop=stop,
            )
        )
        await until(lambda: clients and clients[0].token)
        stop.set()
        assert await serving == 0
    built = ", ".join(kind.name for kind in settings.watch.kinds)
    assert f"Atlas is watching in shadow mode: {len(settings.watch.kinds)} checks ({built})" in (
        caplog.text
    )
    assert built == "units, snapshot, host, web, certs, deploys"
