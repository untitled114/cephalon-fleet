"""python -m atlas: Atlas's entry point.

Three supervised tasks run side by side, at the pace of the watch list's `timing`:
  client  the Discord client: the owner's DMs, and the outbox's sends (one every send_every_s);
  tick    the runner every tick_s; a confirmed critical change queues its DM at once;
  digest  the morning digest at the watch list's time (Eastern), once a day, then the day's
          prune of observations and readings older than the watch list's retention.

A task that crashes is logged (its type and frames, never its message) and restarted after
each wait of restart_backoff_s in turn, then after its last one again and again; one that
crashes crashes_to_report times within crash_window_min is reported to the owner, once per task
per day. Exit status: 0 after a clean stop (SIGTERM or SIGINT), 1 when Atlas cannot start, 2
for a configuration error.
"""

import asyncio
import json
import logging
import os
import signal
import sqlite3
import sys
import traceback
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone

from atlas.accept import handle
from atlas.checks import build_checks
from atlas.checks.snapshot import SnapshotCheck
from atlas.checks.units import UnitsCheck
from atlas.checks.web import Fetch, default_fetch
from atlas.config import ConfigError, Settings, Timing
from atlas.discord_client import COMMAND_FAILED, AtlasClient
from atlas.findings import Finding, Kind, Urgency
from atlas.outbox import Outbox
from atlas.report import SHADOW, FleetLine, Today, Weekly, critical_text, digest_text, recovery_text
from atlas.runner import Changed, Runner
from atlas.store import EST, Store

log = logging.getLogger("atlas")

# The digest task wakes at least this often, so a clock change cannot carry it past its time.
MAX_NAP = timedelta(minutes=5)
# How long a digest due at once (a late start) waits for the first tick to read the fleet, in
# runs' cut-offs (a tick cuts every check off at one): past that, it goes with what the store
# holds.
FIRST_TICK_CUT_OFFS = 2
STORE_FILE = "atlas.db"
# Atlas's own pool for blocking reads (systemctl, files, TLS, the database) and aiohttp's DNS
# lookups: larger than asyncio's default, so a few slow reads never starve the others.
EXECUTOR_WORKERS = 32
EXECUTOR_PREFIX = "atlas-io"
UTC = timezone.utc

Sleep = Callable[[float], Awaitable[object]]
TaskFactory = Callable[[], Awaitable[None]]


def _now() -> datetime:
    return datetime.now(EST)


def _seconds(later: datetime, earlier: datetime) -> float:
    """Seconds between two moments, counted in UTC: subtracting two Eastern times directly
    ignores a daylight-saving change between them."""
    return (later.astimezone(UTC) - earlier.astimezone(UTC)).total_seconds()


def _day(at: datetime) -> str:
    return at.astimezone(EST).date().isoformat()


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def _at_on(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=EST)


def next_digest(now: datetime, at: time) -> datetime:
    """The first digest moment after `now`: today at `at` (Eastern) if it is still ahead,
    else tomorrow at `at`."""
    today = now.astimezone(EST).date()
    due = _at_on(today, at)
    return due if _seconds(due, now) > 0 else _at_on(today + timedelta(days=1), at)


def _asked_to_stop() -> bool:
    """Whether this task was cancelled from outside (a stop), not by a cancel it raised."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


class Supervisor:
    """Keeps each named task running: a crash is logged and the task restarted after a
    backoff; a task that keeps crashing is reported to the owner once per task per day.

    `backoff`: the waits before the 1st, 2nd, ... restart in a row; every later one waits the
    last. Crashes within `crash_window` of each other count toward the report, which
    `crashes_to_report` of them call for; a run that lasts `crash_window` was a good run and
    starts the backoff over."""

    def __init__(
        self,
        outbox: Outbox,
        clock: Callable[[], datetime] = _now,
        sleep: Sleep = asyncio.sleep,
        shadow: bool = True,
        *,
        backoff: tuple[timedelta, ...],
        crash_window: timedelta,
        crashes_to_report: int,
    ):
        self.outbox, self.clock, self.sleep, self.shadow = outbox, clock, sleep, shadow
        self.backoff = tuple(wait.total_seconds() for wait in backoff)
        self.crash_window, self.crashes_to_report = crash_window, crashes_to_report

    @classmethod
    def paced(cls, outbox: Outbox, timing: Timing, **kwargs) -> "Supervisor":
        """A supervisor at the watch list's pace."""
        return cls(
            outbox,
            backoff=timing.restart_backoff,
            crash_window=timing.crash_window,
            crashes_to_report=timing.crashes_to_report,
            **kwargs,
        )

    async def run(self, tasks: Mapping[str, TaskFactory]) -> None:
        """Run every task under its own name until cancelled; a cancel stops them all."""
        running = [
            asyncio.create_task(self.keep(name, factory), name=f"atlas:{name}")
            for name, factory in tasks.items()
        ]
        try:
            await asyncio.gather(*running)
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    async def keep(self, name: str, factory: TaskFactory) -> None:
        """Run `factory()` again and again. A cancel is a stop, never a crash.

        A task is crash-looping once it crashes `crashes_to_report` times within
        `crash_window`, and stays so until a run lasts `crash_window`. Each crash of a looping
        task asks for the day's report; the outbox key lets one through per task per day."""
        crashes: list[datetime] = []
        streak = 0
        looping = False
        while True:
            started = self.clock()
            try:
                await factory()
            except BaseException as exc:  # all but a stop is a crash, a stray cancel too
                if isinstance(exc, GeneratorExit) or (
                    isinstance(exc, asyncio.CancelledError) and _asked_to_stop()
                ):
                    raise
                how = f"with {type(exc).__name__}"
                frames = "".join(traceback.format_tb(exc.__traceback__))
                log.error("task %s crashed: %s\n%s", name, type(exc).__name__, frames)
            else:
                how = "by ending on its own"
                log.error("task %s ended; restarting it", name)
            now = self.clock()
            window = self.crash_window.total_seconds()
            good_run = _seconds(now, started) >= window
            streak = 1 if good_run else streak + 1
            crashes = [t for t in crashes if _seconds(now, t) < window] + [now]
            looping = (looping and not good_run) or len(crashes) >= self.crashes_to_report
            if looping:
                self._report(name, streak, how, now)
            await self.sleep(self.backoff[min(streak, len(self.backoff)) - 1])

    def _report(self, name: str, streak: int, how: str, now: datetime) -> None:
        text = (
            f"Atlas's {name} task keeps crashing: {streak} times in a row, the last {how}. "
            "It restarts by itself; the details are in the log."
        )
        try:
            self.outbox.queue(
                f"crashing:{name}:{_day(now)}", SHADOW + text if self.shadow else text
            )
        except Exception as exc:  # the report must never stop the restarts
            log.error("could not queue the crash report for %s: %s", name, type(exc).__name__)


class Atlas:
    """The store, the outbox, the runner and the client, and the three tasks over them."""

    def __init__(
        self,
        settings: Settings,
        checks: list,
        *,
        clock: Callable[[], datetime] = _now,
        sleep: Sleep = asyncio.sleep,
        fetch: Fetch = default_fetch,
        client_factory: Callable[..., AtlasClient] = AtlasClient,
    ):
        timing = settings.watch.timing
        names = [check.name for check in checks]
        for check in checks:
            if check.interval % timing.tick:
                raise ValueError(
                    f"check {check.name}: interval {check.interval} is not a multiple of the "
                    f"{timing.tick} tick"
                )
            if names.count(check.name) > 1:
                raise ValueError(f"two checks are named {check.name}")
        self.settings, self.checks, self.timing = settings, checks, timing
        self.clock, self.sleep, self.fetch = clock, sleep, fetch
        self.client_factory = client_factory
        self.store = Store(settings.state_dir / STORE_FILE)
        self.outbox = Outbox(
            self.store,
            clock,
            label=SHADOW if settings.shadow else "",
            backoff=timing.outbox_backoff,
        )
        self.runner = Runner(
            self.store,
            checks,
            clock,
            on_change=self._on_change,
            cut_off=timing.cut_off,
            fact_read=timing.fact_read,
        )
        self._ticked = False
        self._queued: list[str] = []
        self._pruned_on: date | None = None  # the day the store was last pruned
        # Set once the first tick has finished (or failed), so a digest due at once does not
        # read the fleet before Atlas has: with no checks there is nothing to wait for.
        self.first_tick = asyncio.Event()
        if not checks:
            self.first_tick.set()

    def tasks(self) -> dict[str, TaskFactory]:
        return {"client": self.run_client, "tick": self.run_ticks, "digest": self.run_digests}

    def announce(self, now: datetime) -> None:
        """The DM that says Atlas is watching, on a day he starts: at most one a day (a restart
        the same day says nothing), none on a day he runs through without starting."""
        shadow = self.settings.shadow
        mode = ", in shadow mode" if shadow else ""
        text = f"Atlas is watching, read-only{mode}: {_plural(len(self.checks), 'check')}."
        self.outbox.queue(f"watching:{_day(now)}", SHADOW + text if shadow else text)

    async def on_command(self, text: str) -> str | None:
        """The owner's DM, as the client hands it over: the accept command, or nothing. The
        reply carries the shadow label like every DM; a failure gets the plain reply."""
        try:
            reply = handle(self.store, text, self.clock())
        except Exception as exc:  # the message may carry a value: the type and frames only
            frames = "".join(traceback.format_tb(exc.__traceback__))
            log.error("the owner's command failed: %s\n%s", type(exc).__name__, frames)
            reply = COMMAND_FAILED
        if reply is None:
            return None
        return SHADOW + reply if self.settings.shadow else reply

    # the client -----------------------------------------------------------------------

    async def run_client(self) -> None:
        """A fresh client each start (a closed discord client cannot start again)."""
        client = self.client_factory(
            self.settings.owner_id, self.outbox, self.on_command, self.timing.send_every
        )
        try:
            await client.start(self.settings.discord_token)
        finally:
            await client.close()

    # the tick -------------------------------------------------------------------------

    async def run_ticks(self) -> None:
        while True:
            started = self.clock()
            await self.tick_once(started)
            spent = _seconds(self.clock(), started)
            await self.sleep(max(0.0, self.timing.tick.total_seconds() - spent))

    async def tick_once(self, now: datetime) -> list[str]:
        """Run what is due. Each critical change's DM is queued the moment it is recorded (the
        runner calls _on_change); returns the keys queued during this tick."""
        self._queued = []
        try:
            changes = await self.runner.tick_changes(now)
        finally:
            self.first_tick.set()
        if not self._ticked:
            self._ticked = True
            log.info(
                "first tick: %d checks, %d observations recorded", len(self.checks), len(changes)
            )
        return list(self._queued)

    def _on_change(self, changed: Changed, now: datetime, conn: sqlite3.Connection) -> None:
        """Inside the record's transaction (`conn`): the change and its DM land together or,
        if either write fails, neither does (the next tick records the change again)."""
        dm = self._dm(changed, now, conn)
        if dm is not None and self.outbox.queue(*dm, conn=conn):
            log.info("queued %s", dm[0])
            self._queued.append(dm[0])

    def _told(self, finding_id: int, conn: sqlite3.Connection | None = None) -> bool:
        """Whether the owner was sent a critical DM about this finding."""
        return self.outbox.used(f"critical:{finding_id}", conn) or self.outbox.used_prefix(
            f"reopened:{finding_id}:", conn
        )

    def _dm(
        self, changed: Changed, now: datetime, conn: sqlite3.Connection | None = None
    ) -> tuple[str, str] | None:
        """(key, text) of the DM a change calls for, or None (warnings wait for the digest).

        A critical finding is DMed once, when it opens or when a warning becomes critical
        (a still-open finding the owner was not told about); an accepted one again when its
        evidence changes; and its recovery once, if the owner was told it was critical."""
        if changed.change not in ("opened", "still_open", "recovered", "reopened"):
            return None
        found: Finding = self.store.find(changed.check, changed.key, conn)
        shadow = self.settings.shadow
        if changed.change == "recovered":
            if not self._told(found.id, conn):
                return None
            down = timedelta(seconds=_seconds(found.recovered_at, found.first_seen))
            return f"recovery:{found.id}", recovery_text(found, down, shadow=shadow)
        if found.urgency != Urgency.CRITICAL:
            return None
        if changed.change == "still_open" and self._told(found.id, conn):
            return None
        text = critical_text(found, now=now, shadow=shadow, owners=self.settings.watch.owners)
        if changed.change == "reopened":
            stamp = found.last_seen.astimezone(EST).isoformat(timespec="seconds")
            return f"reopened:{found.id}:{stamp}", text
        return f"critical:{found.id}", text

    # the digest -----------------------------------------------------------------------

    async def run_digests(self) -> None:
        """Send today's digest once its time has come (at once after a late start), then
        sleep toward the next one."""
        at = self.settings.watch.digest.at
        while True:
            now = self.clock()
            if _seconds(now, _at_on(now.astimezone(EST).date(), at)) >= 0:
                await self._first_tick_done()
                await self.digest_once(self.clock())
                await self.prune_once(self.clock())
            wait = _seconds(next_digest(now, at), now)
            await self.sleep(min(wait, MAX_NAP.total_seconds()))

    async def prune_once(self, now: datetime) -> bool:
        """Once a day, after the digest: drop the observations and readings older than the
        watch list's retention (findings and the outbox stay). The log holds counts only. A
        failure raises (the supervisor logs it and restarts the task, which tries again)."""
        today = now.astimezone(EST).date()
        if self._pruned_on == today:
            return False
        days = self.settings.watch.retention.days
        observations, readings = await asyncio.to_thread(
            self.store.prune, now - timedelta(days=days)
        )
        self._pruned_on = today
        log.info(
            "pruned %d observations and %d readings older than %d days",
            observations,
            readings,
            days,
        )
        return True

    @property
    def first_tick_wait(self) -> timedelta:
        return FIRST_TICK_CUT_OFFS * self.timing.cut_off

    async def _first_tick_done(self) -> None:
        """Wait (at most first_tick_wait) for the first tick, so FLEET reads what it read."""
        wait = self.first_tick_wait
        try:
            await asyncio.wait_for(self.first_tick.wait(), wait.total_seconds())
        except TimeoutError:
            log.warning("the first tick took longer than %s; the digest goes as it is", wait)

    async def digest_once(self, now: datetime) -> bool:
        """Queue today's digest unless it already went (today's key, across restarts)."""
        key = f"digest:{_day(now)}"
        if self.outbox.used(key):
            return False
        open_, new, wall = self.digest_parts(now)
        today = await self.today(now.astimezone(EST).date())
        units = [UnitsCheck.key_for(unit.name) for unit in self.settings.watch.units]
        text = digest_text(
            open_,
            new,
            wall,
            self.fleet(now),
            today,
            Weekly.from_store(self.store, now, unit_keys=units),
            now=now,
            shadow=self.settings.shadow,
            owners=self.settings.watch.owners,
        )
        queued = self.outbox.queue(key, text)
        if queued:
            log.info("queued %s", key)
        return queued

    def digest_parts(self, now: datetime) -> tuple[list[Finding], list[Finding], list[Finding]]:
        """(open, new, wall): new = opened since the previous digest time; open = older and
        still open; wall = open HEADING_FOR_A_WALL, in neither of the others. Accepted
        findings are in none."""
        at = self.settings.watch.digest.at
        since = _at_on(now.astimezone(EST).date() - timedelta(days=1), at)
        still = self.store.open_findings()
        wall = [f for f in still if f.kind == Kind.HEADING_FOR_A_WALL]
        walls = {f.id for f in wall}
        new = [f for f in self.store.findings_since(since) if f.id not in walls]
        fresh = {f.id for f in new}
        open_ = [f for f in still if f.id not in walls and f.id not in fresh]
        return open_, new, wall

    async def today(self, day: date) -> Today | None:
        """Today's games from ESPN's scoreboard, or None (TODAY then says so)."""
        espn = self.settings.watch.espn
        try:
            status, body = await self.fetch(
                f"{espn.scoreboard_url}?dates={day:%Y%m%d}", espn.timeout_s
            )
            if status != 200:
                log.warning("the scoreboard could not be read (status %s)", status)
                return None
            return Today.from_scoreboard(
                json.loads(body), day, self.settings.watch.digest.safe_window
            )
        except Exception as exc:
            log.warning("the scoreboard could not be read (%s)", type(exc).__name__)
            return None

    def fleet(self, now: datetime) -> list[FleetLine]:
        """One line per watched unit and container, never "ok" for one Atlas could not see."""
        watch = self.settings.watch
        entries = [(UnitsCheck, UnitsCheck.key_for(u.name), u.name) for u in watch.units] + [
            (SnapshotCheck, SnapshotCheck.container_key(c.name), c.name) for c in watch.containers
        ]
        return [
            FleetLine.from_store(
                self.store,
                check.name,
                key,
                name,
                now,
                watch.checks[check.name].interval,
                self.runner.blind_since(check.name, key),
                stale_intervals=self.timing.fleet_stale_intervals,
            )
            for check, key, name in entries
        ]


@contextmanager
def _stop_on_signals(stop: asyncio.Event) -> Iterator[None]:
    """SIGTERM (systemd's stop) and SIGINT set `stop`; the old handlers come back after."""
    loop = asyncio.get_running_loop()
    signals = (signal.SIGTERM, signal.SIGINT)
    before = {sig: signal.getsignal(sig) for sig in signals}
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)
    try:
        yield
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
            if before[sig] is not None:
                signal.signal(sig, before[sig])


async def serve(
    settings: Settings,
    *,
    clock: Callable[[], datetime] = _now,
    sleep: Sleep = asyncio.sleep,
    fetch: Fetch = default_fetch,
    client_factory: Callable[..., AtlasClient] = AtlasClient,
    build: Callable[..., list] = build_checks,
    stop: asyncio.Event | None = None,
) -> int:
    """Build Atlas, say he is watching, and run the three tasks until `stop` (or a signal).
    0 after a stop; 1 if the tasks ended without one, so systemd's Restart=on-failure starts
    him again."""
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=EXECUTOR_WORKERS, thread_name_prefix=EXECUTOR_PREFIX)
    )
    atlas = Atlas(
        settings,
        build(settings, clock=clock),
        clock=clock,
        sleep=sleep,
        fetch=fetch,
        client_factory=client_factory,
    )
    atlas.announce(clock())
    mode = " in shadow mode" if settings.shadow else ""
    names = ", ".join(check.name for check in atlas.checks)
    log.info("Atlas is watching%s: %d checks (%s)", mode, len(atlas.checks), names)
    stop = asyncio.Event() if stop is None else stop
    supervisor = Supervisor.paced(
        atlas.outbox, settings.watch.timing, clock=clock, sleep=sleep, shadow=settings.shadow
    )
    with _stop_on_signals(stop):
        running = asyncio.create_task(supervisor.run(atlas.tasks()))
        stopping = asyncio.create_task(stop.wait())
        await asyncio.wait({running, stopping}, return_when=asyncio.FIRST_COMPLETED)
        stopped = stopping.done()
        for task in (running, stopping):
            task.cancel()
        await asyncio.gather(running, stopping, return_exceptions=True)
    if not stopped:
        log.error("Atlas's tasks ended without a stop; exiting so systemd starts him again")
        return 1
    log.info("Atlas stopped")
    return 0


class RedactSecrets(logging.Filter):
    """Replaces every known secret value in a log line, and in its traceback, with
    <redacted>: a last guard behind the rule that nothing logs a value."""

    def __init__(self):
        super().__init__()
        self.secrets: list[str] = []

    def add(self, *values: str) -> None:
        self.secrets += [value for value in values if value]

    def _clean(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "<redacted>")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = self._clean(message)
        if clean != message:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self._clean(record.exc_text)
        return True


def configure_logging() -> tuple[logging.Handler, RedactSecrets]:
    """A stderr handler (journald keeps it) whose filter takes the secrets once they are
    known."""
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    secrets = RedactSecrets()
    handler.addFilter(secrets)
    logging.getLogger().addHandler(handler)
    return handler, secrets


def main(environ: Mapping[str, str] | None = None) -> int:
    environ = os.environ if environ is None else environ
    root = logging.getLogger()
    level = root.level
    handler, secrets = configure_logging()
    root.setLevel(logging.INFO)
    try:
        try:
            settings = Settings.from_env(environ)
        except ConfigError as exc:
            for problem in exc.problems:
                log.error("config: %s", problem)
            return 2
        secrets.add(settings.discord_token, settings.db_password)
        try:
            return asyncio.run(serve(settings))
        except Exception as exc:  # the message may carry a value: the type and frames only
            frames = "".join(traceback.format_tb(exc.__traceback__))
            log.error("Atlas could not start: %s\n%s", type(exc).__name__, frames)
            return 1
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


if __name__ == "__main__":
    sys.exit(main())
