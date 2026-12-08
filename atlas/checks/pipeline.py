"""Scheduled runs: missed, failed, late and stuck runs, from a table each run writes a row to.

A run is expected at each slot of the watch list (an Eastern time and the slot's number). A row
belongs to a slot by its number, so a re-run or a late start is still its slot's run. Every
slot reports every run (`run:<HH:MM>`): the latest row with its number decides it: a status of
a normal finished run is ok, running is ok for a while, any other status is a finding. A slot
is missed when no row of today has its number once its time plus the grace has passed; only the
slots marked always_run can be missed (any other may be skipped, leaving no row). A row
matching no slot (a manual run) is reported only when it did not succeed
(`run:unscheduled:<id>`) and clears once it leaves the 36 hour window, which is why the check
declares absence_means_ok.

Whether runs are expected today at all is not this check's to know: a Calendar is injected. On
a day it expects none nothing is "missed"; when it cannot say, the always_run slots with no row
are unknown this run and the check reports the calendar's read itself, while rows that failed
still report. The calendar is read only when a run is missing.

Times are compared as UTC instants, never as Eastern wall time: a slot on the day the clocks go
back is the instant of either reading of its hour, and one in the hour the clocks skip lands
after the gap. The rows are read with a SELECT of the table's named columns only (RunsTable),
over a database session that is Eastern, read-only and bounded in every way it can wait.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dtime
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from atlas.findings import Kind, Observation, Owner, Urgency
from atlas.runner import CheckFailed, Confirm
from atlas.sqlnames import is_plain_name, is_plain_table

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
WINDOW = timedelta(hours=36)
CONNECT_TIMEOUT_S = 5
# Every limit ends the read inside the runner's cut-off (timing.cut_off_s), which must be above
# their sum, the slowest way a read can end, so a stuck server can never hold a thread for good.
STATEMENT_TIMEOUT_S = 30
LOCK_TIMEOUT_S = 10
IDLE_IN_TRANSACTION_TIMEOUT_S = 30
KEEPALIVES_IDLE_S = 30  # a silent connection is probed after this
KEEPALIVES_INTERVAL_S = 10
KEEPALIVES_COUNT = 3  # unanswered probes before the connection is dropped
TCP_USER_TIMEOUT_MS = 30_000  # sent data the server never acknowledges drops it too
SESSION_OPTIONS = (
    "-c timezone=America/New_York -c default_transaction_read_only=on "
    f"-c statement_timeout={STATEMENT_TIMEOUT_S}s -c lock_timeout={LOCK_TIMEOUT_S}s "
    f"-c idle_in_transaction_session_timeout={IDLE_IN_TRANSACTION_TIMEOUT_S}s"
)

FetchRuns = Callable[[datetime], Awaitable[list[dict]]]


@dataclass(frozen=True)
class ExpectedRun:
    at: dtime  # Eastern
    always_run: bool  # False: the run may be skipped, which may leave no row
    run_number: int  # the slot's number, as the rows carry it


@dataclass(frozen=True)
class RunsTable:
    """The table the runs write, the column of each part of a run, and the statuses: those of a
    normal finished run (`ok`), of one still going (`running`), of one that failed (a critical
    finding) and of one that ended partial (a warning). Any other status is a warning."""

    name: str  # the table, "schema.table" or "table"
    id: str
    day: str  # the run's date
    slot: str  # the slot's number
    kind: str  # how the run was started
    started: str  # when it started (a timestamp)
    status: str
    duration: str  # seconds it took
    ok: frozenset[str]
    running: str
    failed: frozenset[str]
    partial: frozenset[str]

    def __post_init__(self):
        if not is_plain_table(self.name) or not all(is_plain_name(c) for c in self.columns):
            raise ValueError("a table or column name must be a plain SQL name")

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.id, self.day, self.slot, self.kind, self.started, self.status, self.duration)

    def query(self) -> str:
        """The one read: the named columns of the rows started since a moment."""
        return (
            f"SELECT {', '.join(self.columns)} FROM {self.name} "
            f"WHERE {self.started} >= %s ORDER BY {self.started}"
        )


class CalendarUnreadable(Exception):
    """Whether runs are expected could not be read; the text names the source, never a secret."""


@dataclass(frozen=True)
class Calendar:
    """Whether runs are expected on the day of a moment: `expected(now)` answers, or raises
    CalendarUnreadable. The rest names the finding a failed read is."""

    expected: Callable[[datetime], Awaitable[bool]]
    key: str = "calendar-read"
    title: str = "Atlas cannot read whether runs are expected today"
    affects: str = "knowing whether a missing run is a problem"
    first_check: str = "the calendar's source"


def connection_kwargs(host: str, port: int, dbname: str, env: Mapping[str, str]) -> dict:
    """The login arguments: Eastern and read-only for the session; a short connect timeout,
    statement, lock and idle limits, TCP keepalives and a TCP user timeout, so no read can
    hang for good."""
    return {
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": env["ATLAS_DB_USER"],
        "password": env["ATLAS_DB_PASSWORD"],
        "connect_timeout": CONNECT_TIMEOUT_S,
        "options": SESSION_OPTIONS,
        "keepalives": 1,
        "keepalives_idle": KEEPALIVES_IDLE_S,
        "keepalives_interval": KEEPALIVES_INTERVAL_S,
        "keepalives_count": KEEPALIVES_COUNT,
        "tcp_user_timeout": TCP_USER_TIMEOUT_MS,
    }


def default_connect(**kwargs):
    import psycopg2

    return psycopg2.connect(**kwargs)


class PgRunReader:
    """Reads the table's rows since a moment; blocking psycopg2 in a thread, closed after each
    run. Each row is a mapping of the table's named columns."""

    def __init__(
        self,
        host: str,
        port: int,
        dbname: str,
        env: Mapping[str, str],
        table: RunsTable,
        connect: Callable[..., object] = default_connect,
    ):
        self.kwargs = connection_kwargs(host, port, dbname, env)
        self.table = table
        self.connect = connect

    def _read(self, since: datetime) -> list[dict]:
        conn = self.connect(**self.kwargs)
        try:
            cursor = conn.cursor()
            cursor.execute(self.table.query(), (since,))
            columns = self.table.columns
            rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
            cursor.close()
            return rows
        finally:
            conn.close()

    async def __call__(self, since: datetime) -> list[dict]:
        return await asyncio.to_thread(self._read, since)


def _when(value: object) -> datetime:
    """The row's moment as a UTC instant: comparisons never go through Eastern wall time."""
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    return stamp.astimezone(UTC)


def _instants(day: date, at: dtime) -> set[datetime]:
    """The UTC instants of an Eastern wall time: one, or two when the hour repeats (fall back).
    A time that does not exist (spring forward) resolves with fold=0 to the instant after the
    gap: a 02:15 slot that day is 03:15 EDT."""
    wall = datetime.combine(day, at)
    return {wall.replace(tzinfo=NY, fold=fold).astimezone(UTC) for fold in (0, 1)}


def _day(value: object) -> date:
    return date.fromisoformat(value) if isinstance(value, str) else value


class PipelineCheck:
    name = "pipeline"
    absence_means_ok = True
    watches_production = True

    def __init__(
        self,
        fetch_runs: FetchRuns,
        runs: list[ExpectedRun],
        grace: timedelta,
        calendar: Calendar,
        max_run: timedelta,
        clock: Callable[[], datetime] | None = None,
        *,
        table: RunsTable,
        owner: str,
        affects: str = "what the {hhmm} run produces",
        interval: timedelta,
        confirm: Confirm,
    ):
        """`affects`: what a slot's finding affects, its {hhmm} the slot's time."""
        self.interval, self.confirm = interval, confirm
        self.fetch_runs = fetch_runs
        self.runs = runs
        self.grace = grace
        self.calendar = calendar
        self.max_run = max_run
        self.clock = clock or (lambda: datetime.now(NY))
        self.table = table
        self.owner = owner
        self.affects = affects
        self.unknown_prefixes: set[str] = set()

    async def run(self) -> list[Observation]:
        self.unknown_prefixes = set()
        now = self.clock().astimezone(UTC)
        today = now.astimezone(NY).date()
        t = self.table
        try:
            raw = await self.fetch_runs(now - WINDOW)
        except Exception as exc:  # the message may carry a login: only the type is kept
            raise CheckFailed(f"{t.name} ({type(exc).__name__})") from exc
        rows = [
            {**r, "_started": _when(r[t.started]), "_day": _day(r[t.day])}
            for r in raw
            if now - WINDOW <= _when(r[t.started]) <= now
        ]
        matched: set[int] = set()
        slots = [self._slot(spec, rows, matched, now, today) for spec in self.runs]
        found: list[Observation] = []
        expected: bool | None = None
        if any(s["missing"] for s in slots):  # the calendar is read only when it decides
            try:
                expected = await self.calendar.expected(now)
            except CalendarUnreadable as exc:
                self.unknown_prefixes = {"run:"}
                found.append(self._calendar_read(False, str(exc)))
            else:
                found.append(self._calendar_read(True, "read"))
        for slot in slots:
            if slot["missing"] and expected is None:
                continue  # unknown this run
            if slot["missing"] and not expected:
                slot["missing"] = False
            found.append(self._slot_observation(slot, now, today))
        for row in rows:
            if row[t.id] not in matched and not self._judge(row, now)[0]:
                found.append(self._unscheduled(row, now))
        return found

    def _slot(
        self, spec: ExpectedRun, rows: list[dict], matched: set[int], now: datetime, today: date
    ) -> dict:
        t = self.table
        hits = [row for row in rows if row[t.slot] == spec.run_number]
        matched.update(r[t.id] for r in hits)
        latest = max(hits, key=lambda r: (r["_day"], r["_started"]), default=None)
        due = max(_instants(today, spec.at)) + self.grace < now
        todays = any(r["_day"] == today for r in hits)
        return {
            "spec": spec,
            "row": latest,
            "missing": spec.always_run and due and not todays,
        }

    def _judge(self, row: dict, now: datetime) -> tuple[bool, Kind, Urgency, str]:
        """(ok, kind, urgency, what happened) for a row's status, by the table's statuses:
        running while it runs, one of the ok ones, failed or partial when it ends."""
        t = self.table
        status = row[t.status]
        if status in t.ok:
            return True, Kind.DOWN, Urgency.CRITICAL, "is fine"
        if status == t.running:
            if now < row["_started"] + self.max_run:
                return True, Kind.DOWN, Urgency.CRITICAL, "is running"
            return False, Kind.DOWN, Urgency.CRITICAL, f"is still running after {self.max_run}"
        if status in t.failed:
            return False, Kind.DOWN, Urgency.CRITICAL, "failed"
        if status in t.partial:
            return False, Kind.QUIETLY_WRONG, Urgency.WARNING, "ended partial"
        return False, Kind.DOWN, Urgency.WARNING, f"has an unknown status ({status!r})"

    def _slot_observation(self, slot: dict, now: datetime, today: date) -> Observation:
        t = self.table
        hhmm = f"{slot['spec'].at:%H:%M}"
        row = slot["row"]
        key = f"run:{hhmm}"
        if slot["missing"]:
            return self._observation(
                key,
                False,
                f"the {hhmm} run was missed",
                f"no row for {today} run {slot['spec'].run_number} ({hhmm}) "
                f"{self.grace} after its time",
                f"SELECT {t.id}, {t.slot}, {t.status} FROM {t.name} WHERE {t.day} = '{today}'",
                hhmm,
                fingerprint=f"missed {today} {hhmm}",
            )
        if row is None:
            return self._observation(
                key,
                True,
                f"the {hhmm} run is fine",
                "no row, none expected yet or the run was skipped",
                self._first_check(row),
                hhmm,
            )
        ok, kind, urgency, what = self._judge(row, now)
        return self._observation(
            key,
            ok,
            f"the {hhmm} run {what}",
            self._evidence(row),
            self._first_check(row),
            hhmm,
            urgency=urgency,
            kind=kind,
        )

    def _unscheduled(self, row: dict, now: datetime) -> Observation:
        stamp = f"{row['_started'].astimezone(NY):%H:%M}"
        _, kind, _, what = self._judge(row, now)
        return self._observation(
            f"run:unscheduled:{row[self.table.id]}",
            False,
            f"a run at {stamp} that is not on the schedule {what}",
            self._evidence(row),
            self._first_check(row),
            stamp,
            urgency=Urgency.WARNING,
            kind=kind,
        )

    def _evidence(self, row: dict) -> str:
        t = self.table
        return (
            f"audit row {t.id}={row[t.id]} {t.status}={row[t.status]} {t.kind}={row[t.kind]} "
            f"at {row['_started'].astimezone(NY).isoformat()} duration {row[t.duration]}s"
        )

    def _first_check(self, row: dict | None) -> str:
        t = self.table
        if row is None:
            return f"SELECT {t.id}, {t.status} FROM {t.name} ORDER BY {t.id} DESC LIMIT 5"
        return f"SELECT {t.id}, {t.status}, {t.kind} FROM {t.name} WHERE {t.id} = {row[t.id]}"

    def _observation(
        self,
        key: str,
        ok: bool,
        title: str,
        evidence: str,
        first_check: str,
        hhmm: str,
        urgency: Urgency = Urgency.CRITICAL,
        kind: Kind = Kind.DOWN,
        fingerprint: str = "",
    ) -> Observation:
        return Observation(
            check=self.name,
            key=key,
            fingerprint=fingerprint,
            ok=ok,
            kind=kind,
            urgency=urgency,
            owner=self.owner,
            title=title,
            evidence=evidence,
            affects=self.affects.format(hhmm=hhmm),
            first_check=first_check,
        )

    def _calendar_read(self, ok: bool, evidence: str) -> Observation:
        calendar = self.calendar
        return Observation(
            check=self.name,
            key=calendar.key,
            ok=ok,
            kind=Kind.DOWN,
            urgency=Urgency.WARNING,
            owner=Owner.BOTS,
            title=calendar.title,
            evidence=evidence,
            affects=calendar.affects,
            first_check=calendar.first_check,
        )
