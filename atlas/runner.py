"""The runner: runs checks on their schedules and lets a problem through only once confirmed."""

import asyncio
import logging
import sqlite3
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from atlas.findings import Kind, Observation, Owner, Urgency
from atlas.store import Store

log = logging.getLogger(__name__)
UTC = timezone.utc

# What store.record returns: opened, still_open, recovered, reopened, held or none.
Change = str


@dataclass(frozen=True)
class Changed:
    """One recorded change and the finding slot it happened to (check name and key)."""

    change: Change
    check: str
    key: str


@dataclass(frozen=True)
class Confirm:
    """A failure is real once `failures` of them fall within `within`, whatever oks fall
    between them (a crash loop is down, not a string of recoveries). A confirmed finding
    recovers only once ok has held for `within` with no failure in it; with `within` 0 (a
    fact) the first ok recovers it."""

    failures: int
    within: timedelta


class CheckFailed(Exception):
    """A check could not read its source. The text names the source, never a secret value.
    `fingerprint` is the same without any live reading (a stale file's age), so an accepted
    "cannot read" holds while only that reading moves."""

    def __init__(self, source: str, fingerprint: str | None = None):
        super().__init__(source)
        self.source = source
        self.fingerprint = fingerprint or source


class Check(Protocol):
    name: str
    # How often it runs and what confirms one of its failures: each check is built with the
    # watch list's (checks.<name>).
    interval: timedelta
    confirm: Confirm
    # True: the check's keys enumerate what exists now, so an open finding it no longer
    # reports has cleared. A Check that omits this means False (the runner reads it with getattr).
    absence_means_ok: bool = False
    # Key prefixes of the parts this run could not see; absence never clears findings under them.
    # A check sets it in run(); one that omits it means none.
    unknown_prefixes: set[str]
    # Numbers measured by the last run (for example bytes used per mount), kept by the runner
    # after a clean run for the weekly trends. A check that omits it measures nothing.
    readings: dict[str, float]
    # True when the check watches production (a production unit, container or URL, scheduled
    # runs, the snapshot): a failure of the check itself is then CRITICAL, since Atlas blind to
    # production must page. A check that omits it is taken as True.
    watches_production: bool = True

    async def run(self) -> list[Observation]: ...


SLOT_SUFFIX = "::check"


def confirm_for(check: "Check", key: str, fact_read: Confirm) -> Confirm:
    """The Confirm that governs one key of a check: its own, except for the cannot-read slot
    of a fact check (one whose window is 0), which takes `fact_read` when its interval can
    meet it. A fact's one-failure Confirm is for what it reads (a failed run, a date), never
    for reading it: one failed read of the source must not page. A check that runs too seldom
    to meet `fact_read` keeps its own."""
    own = check.confirm
    if key != check_slot(check.name) or own.within:
        return own
    read = fact_read
    return own if (read.failures - 1) * check.interval > read.within else read


def check_slot(check_name: str) -> str:
    """The reserved key for "this check cannot run". A check's own observations use their own
    keys; none of them can equal this, so the two never share a finding or a pending count."""
    return f"{check_name}{SLOT_SUFFIX}"


def _failure(check: Check, title: str, evidence: str, fingerprint: str = "") -> Observation:
    production = getattr(check, "watches_production", True)
    return Observation(
        check=check.name,
        key=check_slot(check.name),
        ok=False,
        kind=Kind.DOWN,
        urgency=Urgency.CRITICAL if production else Urgency.WARNING,
        owner=Owner.BOTS,
        title=title,
        evidence=evidence,
        affects=f"everything the {check.name} check watches",
        first_check=f"the {check.name} check's logs",
        fingerprint=fingerprint,
    )


# Called inside each store.record's transaction, on its connection, before it commits: what it
# writes there (the change's DM) lands with the recorded change or, if anything fails, neither
# does. No stop, crash or store error can fall between a change and what it asks for.
OnChange = Callable[[Changed, datetime, sqlite3.Connection], None]


def _utc(at: datetime) -> datetime:
    """The instant `at`, in UTC: Eastern times subtracted directly count the wall clock, which
    repeats an hour on the night the clocks go back."""
    return at.astimezone(UTC)


def _late(limit: timedelta) -> CheckFailed:
    return CheckFailed(f"its source in time (no answer within {limit})")


class Runner:
    def __init__(
        self,
        store: Store,
        checks: list[Check],
        clock: Callable[[], datetime],
        on_change: OnChange | None = None,
        *,
        cut_off: timedelta,
        fact_read: Confirm,
    ):
        """`cut_off`: a check's whole run must end within it, or it is that check's "cannot
        read" failure. `fact_read`: the Confirm of a fact check's own cannot-read finding
        (confirm_for)."""
        self.store = store
        self.checks = checks
        self.clock = clock
        self.on_change = on_change
        self.cut_off = cut_off
        self.fact_read = fact_read
        for check in checks:
            if (check.confirm.failures - 1) * check.interval > check.confirm.within:
                raise ValueError(
                    f"check {check.name} can never confirm: {check.confirm.failures} failures "
                    f"within {check.confirm.within} cannot happen at an interval of "
                    f"{check.interval}"
                )
        self._last_run: dict[str, datetime] = {}
        # Per check, per key: the failures inside the confirm window, and since when the key
        # has read ok with no failure (the recovery hold).
        self._pending: dict[str, dict[str, list[datetime]]] = {}
        self._ok_since: dict[str, dict[str, datetime]] = {}
        # A cut-off run still going (its blocking read cannot be stopped): never run twice.
        self._in_flight: dict[str, asyncio.Task] = {}
        # Per check: the key prefixes its last clean run could not see, and since when each has
        # been unseen run after run (FLEET reads "unknown" for what lies under them).
        self._blind: dict[str, dict[str, datetime]] = {}

    async def tick(self, now: datetime) -> list[Change]:
        return [changed.change for changed in await self.tick_changes(now)]

    def blind_since(self, check_name: str, key: str) -> datetime | None:
        """Since when the check's clean runs have not seen this key's part (one of its
        unknown prefixes), or None when its last clean run saw it."""
        since = [t for p, t in self._blind.get(check_name, {}).items() if key.startswith(p)]
        return min(since, default=None)

    def late(self) -> list[str]:
        """The checks whose cut-off run is still going, in the checks' order."""
        running = {name for name, task in self._in_flight.items() if not task.done()}
        return [c.name for c in self.checks if c.name in running]

    async def tick_changes(self, now: datetime) -> list[Changed]:
        """Run the due checks side by side, so a slow one delays none of the others; each
        recorded change with the slot it happened to.

        A check whose cut-off run is still going is not started again: when it comes due it
        reads "cannot read in time" instead, so its confirmation counts hung intervals. When
        that run ends, the check runs fresh at the next tick. Every run and every fold is done
        inside one gather, so no error can cancel or orphan another check: all finish, then
        the first error is raised. A check's last run is set only once what it saw is recorded:
        a store error leaves it due at the next tick."""
        runs, folds = [], []
        for check in self.checks:
            if self._retire(check):
                self._last_run.pop(check.name, None)  # its late run ended: run it fresh now
            last = self._last_run.get(check.name)
            if last is not None and _utc(now) - last < check.interval:
                continue
            (folds if check.name in self._in_flight else runs).append(check)
        results = await asyncio.gather(
            *(self._run_one(check, now) for check in runs),
            *(self._fold_late(check, now) for check in folds),
            return_exceptions=True,
        )
        changes: list[Changed] = []
        errors = [r for r in results if isinstance(r, BaseException)]
        for result in results:
            if not isinstance(result, BaseException):
                changes += result
        if errors:
            raise errors[0]
        return changes

    def _retire(self, check: Check) -> bool:
        """True when the check's cut-off run has just ended (its stale answer is dropped)."""
        task = self._in_flight.get(check.name)
        if task is None or not task.done():
            return False
        del self._in_flight[check.name]
        error = None if task.cancelled() else task.exception()
        how = f"with {type(error).__name__}" if error is not None else "cleanly"
        log.info("check %s: its late run ended %s", check.name, how)
        return True

    async def _fold_late(self, check: Check, now: datetime) -> list[Changed]:
        """A due check whose cut-off run still goes: this interval it cannot read in time."""
        changes = self._fold(check, [self._cannot_read(check, _late(self.cut_off))], now)
        self._last_run[check.name] = _utc(now)
        return changes

    @contextmanager
    def _undone_on_error(self, check: Check) -> Iterator[None]:
        """The check's confirm counts (its failures in the window, its recovery holds) as they
        were before this run, back in place when the run's fold fails: the run is done again at
        the next tick and replaces this one, so no failure of it counts twice."""
        pending = dict(self._pending.get(check.name, {}))
        ok_since = dict(self._ok_since.get(check.name, {}))
        try:
            yield
        except BaseException:
            self._pending[check.name], self._ok_since[check.name] = pending, ok_since
            raise

    async def _observe(self, check: Check) -> list[Observation]:
        """The check's run, cut off at the runner's cut-off: one that never answers cannot read.
        The cut-off run keeps going (a thread cannot be stopped) and is kept, so it is never
        started twice."""
        limit = self.cut_off
        task = asyncio.ensure_future(check.run())
        try:
            done, _ = await asyncio.wait({task}, timeout=limit.total_seconds())
        except asyncio.CancelledError:
            task.cancel()  # a stop: nothing of this tick runs on
            raise
        if not done:
            self._in_flight[check.name] = task
            raise _late(limit)
        return task.result()

    def _cannot_read(self, check: Check, exc: CheckFailed) -> Observation:
        title = f"check {check.name} cannot read {exc.source}"
        return _failure(check, title, str(exc), f"cannot read {exc.fingerprint}")

    async def _run_one(self, check: Check, now: datetime) -> list[Changed]:
        """Run the check and fold what it saw; only then is this its last run, so a run whose
        record fails (a store error) runs again at the next tick, in place of this one."""
        with self._undone_on_error(check):
            changes = await self._run_and_fold(check, now)
        self._last_run[check.name] = _utc(now)
        return changes

    async def _run_and_fold(self, check: Check, now: datetime) -> list[Changed]:
        try:
            observations = await self._observe(check)
        except CheckFailed as exc:
            return self._fold(check, [self._cannot_read(check, exc)], now)
        except Exception as exc:
            # The message may carry a secret value: only the type and the frames are kept.
            frames = "".join(traceback.format_tb(exc.__traceback__))
            kind = type(exc).__name__
            log.error("check %s failed: %s\n%s", check.name, kind, frames)
            obs = _failure(check, f"check {check.name} failed: {kind}", f"{kind}\n{frames}")
            return self._fold(check, [obs], now)
        for key, value in getattr(check, "readings", {}).items():
            self.store.add_reading(check.name, key, now, value)
        was = self._blind.get(check.name, {})
        unseen = getattr(check, "unknown_prefixes", ())
        self._blind[check.name] = {prefix: was.get(prefix, _utc(now)) for prefix in unseen}
        extra = self._clear_check_failure(check)
        if getattr(check, "absence_means_ok", False):
            extra += self._cleared_by_absence(check, observations)
        return self._fold(check, observations + extra, now)

    def _cleared_by_absence(self, check: Check, reported: list[Observation]) -> list[Observation]:
        """Open or accepted findings of this check that it did not report this run, as ok readings,
        except those under a prefix it could not see."""
        seen = {obs.key for obs in reported} | {check_slot(check.name)}
        unknown = tuple(getattr(check, "unknown_prefixes", ()))
        cleared = []
        for found in self.store.tracked_findings():
            if found.check != check.name or found.key in seen:
                continue
            if not found.key.startswith(unknown):
                fields = {name: getattr(found, name) for name in Observation.__dataclass_fields__}
                cleared.append(Observation(**{**fields, "ok": True}))
        return cleared

    def _clear_check_failure(self, check: Check) -> list[Observation]:
        """A clean run: an ok reading for an unrecovered "cannot run" finding (it recovers once
        clean runs have held for the confirm window). Its failure count is not reset: failed
        runs within the window still count, clean runs between them or not."""
        slot = check_slot(check.name)
        found = self.store.find(check.name, slot)
        if found is None or found.status == "recovered":
            return []
        fields = {name: getattr(found, name) for name in Observation.__dataclass_fields__}
        return [Observation(**{**fields, "ok": True})]

    def _fold(self, check: Check, observations: list[Observation], now: datetime) -> list[Changed]:
        """Each observation through the check's Confirm: a failure reaches the store once
        `failures` of them fall within the window (oks between them reset nothing); an ok
        reaches it at once, but recovers an open finding only after ok has held for the
        window (until then the store keeps it as a reading only: "held"). Windows are counted
        in instants."""
        changes: list[Changed] = []
        instant = _utc(now)
        pending = self._pending.setdefault(check.name, {})
        ok_since = self._ok_since.setdefault(check.name, {})
        for obs in observations:
            confirm = confirm_for(check, obs.key, self.fact_read)
            within = confirm.within
            key = obs.key
            times = [t for t in pending.get(key, []) if t >= instant - within]
            if obs.ok:
                if times:
                    pending[key] = times
                else:
                    pending.pop(key, None)
                since = ok_since.setdefault(key, instant)
                changes.append(self._record(obs, now, recover=instant - since >= within))
                continue
            ok_since.pop(key, None)
            pending[key] = times + [instant]
            if len(pending[key]) >= confirm.failures:
                changes.append(self._record(obs, now))
        return changes

    def _record(self, obs: Observation, now: datetime, recover: bool = True) -> Changed:
        def then(conn: sqlite3.Connection, change: Change) -> None:
            if self.on_change is not None:
                self.on_change(Changed(change, obs.check, obs.key), now, conn)

        return Changed(self.store.record(obs, now, recover=recover, then=then), obs.check, obs.key)
