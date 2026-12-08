"""The scheduled-runs check, on the recorded runs table (runs.json): slots 1 and 2 succeeded, 3
failed, 4 was still running when the rows were read, 5 left no row (skipped) and 6 ended
partial.

The check is built here directly (with no add-on the core has no pipeline kind): the table
and its columns, the slots and their times come from the recording, the grace and the longest
run are moved configuration scaled to the recorded slot gap, and the calendar is a public
callable that says runs are expected. The rows are the recorded ones, cut to what a moved clock
could have read; the failures (an unknown status, a database error, a calendar that cannot be
read) are injected."""

import asyncio
import json
from dataclasses import asdict
from datetime import date, datetime
from datetime import time as dtime
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from atlas.checks.pipeline import (
    CONNECT_TIMEOUT_S,
    KEEPALIVES_COUNT,
    KEEPALIVES_IDLE_S,
    KEEPALIVES_INTERVAL_S,
    NY,
    STATEMENT_TIMEOUT_S,
    Calendar,
    CalendarUnreadable,
    ExpectedRun,
    PgRunReader,
    PipelineCheck,
    RunsTable,
    connection_kwargs,
    default_connect,
)
from atlas.findings import Kind, Owner, Urgency
from atlas.runner import CheckFailed, Runner
from atlas.sqlnames import is_plain_name, is_plain_table

from .helpers import TREE_HASH
from .recorded import FIXTURES, RUNNER, pace, watch

RECORDED = json.loads((FIXTURES / "runs.json").read_text())
PROVENANCE = json.loads((FIXTURES / "provenance.json").read_text())
ROLE = json.loads((FIXTURES / "db_role" / "reader.json").read_text())
SETTINGS = PROVENANCE["settings"]
S = ROLE["settings"]
ENV = {"ATLAS_DB_USER": S["ATLAS_DB_USER"], "ATLAS_DB_PASSWORD": TREE_HASH}
LOGIN = (S["ATLAS_DB_HOST"], int(S["ATLAS_DB_PORT"]), S["ATLAS_DB_NAME"], ENV)
COLUMNS = RECORDED["columns"]
ROWS = RECORDED["rows"]
STATUS = RECORDED["statuses"]
READ_AT = datetime.fromisoformat(RECORDED["read_at"])
TODAY = READ_AT.astimezone(NY).date()
TABLE = RunsTable(
    SETTINGS["table"],
    *COLUMNS[:6],
    COLUMNS[6],
    ok=frozenset({STATUS["ok"]}),
    running=STATUS["running"],
    failed=frozenset({STATUS["failed"]}),
    partial=frozenset({STATUS["partial"]}),
)
SLOTS = {s["slot"]: dtime.fromisoformat(s["at"]) for s in RECORDED["slots"]}
GAP = timedelta(minutes=int(SETTINGS["slot_gap_min"]))
GRACE = GAP / 2  # moved configuration: half a slot gap past a slot's time
MAX_RUN = GAP  # moved configuration: a run still going after a slot gap is stuck
OWNER = next(u["owner"] for u in watch()["units"] if u["name"] == "runs.timer")
PACE = pace("deploys")  # a one-failure confirm: a finding opens at its first run
RUNS = [ExpectedRun(at, True, slot) for slot, at in SLOTS.items()]
ID = {row["slot"]: row["id"] for row in ROWS}  # the recorded row of each slot that has one
STARTED = {row["id"]: datetime.fromisoformat(row["started"]) for row in ROWS}
FAILED, STUCK, MISSED, PARTIAL = 3, 4, 5, 6
assert ([r["status"] for r in ROWS], MISSED in ID) == (
    [STATUS[s] for s in ("ok", "ok", "failed", "running", "partial")],
    False,
)  # the recording is what the tests below name


async def expected_today(at):
    return True


EXPECTED = Calendar(expected_today)


def rows_until(now, *, drop=(), status=None):
    """The recorded rows a moved clock `now` could have read, the ones of `drop` (slots) left
    out and the status of the ids in `status` replaced (failure injection)."""
    rows = [dict(r) for r in ROWS if r["slot"] not in drop and STARTED[r["id"]] <= now]
    for row in rows:
        row["status"] = (status or {}).get(row["id"], row["status"])
    return rows


def make(rows, now, calendar=EXPECTED, runs=RUNS, error=None):
    async def fetch_runs(since):
        if error:
            raise error
        return rows

    return PipelineCheck(
        fetch_runs, runs, GRACE, calendar, MAX_RUN, clock=lambda: now, table=TABLE, owner=OWNER,
        **PACE,
    )  # fmt: skip


def observe(check):
    return {o.key: o for o in asyncio.run(check.run())}


def key(slot):
    return f"run:{SLOTS[slot]:%H:%M}"


def test_the_recorded_reading_is_each_slots_own_outcome():
    seen = observe(make(rows_until(READ_AT), READ_AT))
    for slot in (1, 2):
        assert seen[key(slot)].ok, slot
    failed, stuck, missed, partial = (seen[key(s)] for s in (FAILED, STUCK, MISSED, PARTIAL))
    assert (failed.ok, failed.kind, failed.urgency, failed.owner) == (
        False,
        Kind.DOWN,
        Urgency.CRITICAL,
        OWNER,
    )
    assert (stuck.ok, stuck.kind, stuck.urgency) == (False, Kind.DOWN, Urgency.CRITICAL)
    assert (missed.ok, missed.kind, missed.urgency) == (False, Kind.DOWN, Urgency.CRITICAL)
    assert (partial.ok, partial.kind, partial.urgency) == (
        False,
        Kind.QUIETLY_WRONG,
        Urgency.WARNING,
    )
    assert seen["calendar-read"].ok
    assert not any(k.startswith("run:unscheduled:") for k in seen)


def test_a_failed_run_names_its_row():
    seen = observe(make(rows_until(READ_AT), READ_AT))
    run = seen[key(FAILED)]
    row_id = ID[FAILED]
    assert f"{SLOTS[FAILED]:%H:%M}" in run.title and "failed" in run.title
    assert f"{COLUMNS[0]}={row_id}" in run.evidence
    assert f"{COLUMNS[5]}={STATUS['failed']}" in run.evidence
    assert f"{COLUMNS[3]}={ROWS[row_id - 1]['kind']}" in run.evidence
    assert str(row_id) in run.first_check
    assert run.affects == f"what the {SLOTS[FAILED]:%H:%M} run produces"


def test_a_slot_with_no_row_after_its_time_and_grace_is_missed():
    missed = observe(make(rows_until(READ_AT), READ_AT))[key(MISSED)]
    hhmm = f"{SLOTS[MISSED]:%H:%M}"
    assert "missed" in missed.title and hhmm in missed.title
    assert missed.evidence == f"no row for {TODAY} run {MISSED} ({hhmm}) {GRACE} after its time"
    assert missed.fingerprint == f"missed {TODAY} {hhmm}"
    assert missed.first_check == (
        f"SELECT {COLUMNS[0]}, {COLUMNS[2]}, {COLUMNS[5]} FROM {TABLE.name} "
        f"WHERE {COLUMNS[1]} = '{TODAY}'"
    )


def test_a_slot_not_yet_due_or_still_inside_its_grace_is_ok():
    inside = datetime.combine(TODAY, SLOTS[MISSED], tzinfo=NY) + GRACE
    rows = rows_until(inside)
    assert observe(make(rows, inside))[key(MISSED)].ok
    assert not observe(make(rows, inside + GRACE))[key(MISSED)].ok


def test_a_slot_that_may_be_skipped_with_no_row_is_ok():
    runs = [ExpectedRun(SLOTS[s], s != MISSED, s) for s in SLOTS]
    seen = observe(make(rows_until(READ_AT), READ_AT, runs=runs))
    assert seen[key(MISSED)].ok and "calendar-read" not in seen


def test_the_numbering_in_the_recorded_rows_is_the_slots():
    """Every row's slot number is the slot whose time it started at."""
    for row in ROWS:
        started = datetime.fromisoformat(row["started"]).astimezone(NY)
        assert f"{SLOTS[row['slot']]:%H:%M}" == f"{started:%H:%M}", row["id"]


def test_a_late_start_still_satisfies_its_slot():
    """A run starting long after its slot's time is still the slot's run, matched by number:
    slot 1's time moved 40 minutes before its recorded start leaves it ok."""
    first = ROWS[0]["slot"]
    early = (STARTED[ROWS[0]["id"]] - timedelta(minutes=40)).astimezone(NY).time()
    runs = [ExpectedRun(early, True, first)] + [r for r in RUNS if r.run_number != first]
    seen = observe(make(rows_until(READ_AT), READ_AT, runs=runs))
    assert seen[f"run:{early:%H:%M}"].ok
    assert f"{COLUMNS[0]}={ROWS[0]['id']}" in seen[f"run:{early:%H:%M}"].evidence
    assert not any(k.startswith("run:unscheduled:") for k in seen)


def test_a_row_of_another_slot_does_not_count_for_a_slot():
    """Rows are matched by number, not by time: without slot 1's row, slot 2's (which started
    after slot 1's time) is no run of slot 1."""
    seen = observe(make(rows_until(READ_AT, drop=(1,)), READ_AT))
    assert not seen[key(1)].ok and "missed" in seen[key(1)].title
    assert seen[key(2)].ok


def test_a_failed_row_of_the_day_before_stands_until_its_slot_runs_again():
    """A moved clock a few hours into the next day: no slot of that day is due, and slot 3's
    failed row of the day before still stands."""
    now = datetime.combine(TODAY + timedelta(days=1), dtime(2, 0), tzinfo=NY)
    seen = observe(make(rows_until(now), now))
    assert not seen[key(FAILED)].ok and "failed" in seen[key(FAILED)].title
    assert seen[key(1)].ok


def test_a_row_matching_no_slot_that_failed_is_a_warning_and_clears_when_it_ages_out(store):
    watched = [r for r in RUNS if r.run_number != FAILED]
    check = make(rows_until(READ_AT), READ_AT, runs=watched)
    seen = observe(check)
    run = seen[f"run:unscheduled:{ID[FAILED]}"]
    assert (run.ok, run.urgency, run.kind) == (False, Urgency.WARNING, Kind.DOWN)
    assert f"{STARTED[ID[FAILED]].astimezone(NY):%H:%M}" in run.title
    assert key(FAILED) not in seen and check.absence_means_ok

    runner = Runner(store, [check], lambda: READ_AT, **RUNNER)
    assert "opened" in asyncio.run(runner.tick(READ_AT))
    aged = READ_AT + timedelta(hours=37)
    check.clock = lambda: aged
    assert "recovered" in asyncio.run(runner.tick(aged))
    assert not any(k.startswith("run:unscheduled:") for k in observe(check))


def test_rows_older_than_the_window_are_ignored():
    watched = [r for r in RUNS if r.run_number != FAILED]
    aged = STARTED[ID[FAILED]] + timedelta(hours=37)
    seen = observe(make(rows_until(READ_AT), aged, runs=watched))
    assert not any(k.startswith("run:unscheduled:") for k in seen)
    assert all(o.ok for k, o in seen.items() if k != key(MISSED))


def test_a_day_the_calendar_expects_no_runs_misses_none():
    async def none_today(at):
        return False

    seen = observe(make(rows_until(READ_AT), READ_AT, calendar=Calendar(none_today)))
    assert seen[key(MISSED)].ok and seen["calendar-read"].ok
    assert seen[key(MISSED)].affects == f"what the {SLOTS[MISSED]:%H:%M} run produces"
    assert seen[key(MISSED)].owner == OWNER
    assert not seen[key(FAILED)].ok  # a failed run still reports


def test_a_calendar_that_cannot_say_leaves_the_missing_run_unknown_under_its_own_key():
    async def unreadable(at):
        raise CalendarUnreadable(f"the calendar's source ({TimeoutError.__name__})")

    check = make(rows_until(READ_AT), READ_AT, calendar=Calendar(unreadable))
    seen = observe(check)
    assert key(MISSED) not in seen and check.unknown_prefixes == {"run:"}
    read = seen["calendar-read"]
    assert (read.ok, read.kind, read.urgency, read.owner) == (
        False,
        Kind.DOWN,
        Urgency.WARNING,
        Owner.BOTS,
    )
    assert read.evidence == "the calendar's source (TimeoutError)"
    assert read.title == "Atlas cannot read whether runs are expected today"
    assert not seen[key(FAILED)].ok  # a failed row still reports
    watched = [r for r in RUNS if r.run_number != MISSED]
    healthy = make(rows_until(READ_AT), READ_AT, calendar=Calendar(unreadable), runs=watched)
    assert "calendar-read" not in observe(healthy) and healthy.unknown_prefixes == set()


def test_a_database_error_is_a_check_failure_naming_the_table_and_not_the_error():
    check = make([], READ_AT, error=OSError(TREE_HASH))  # a recorded value stands in a secret
    with pytest.raises(CheckFailed) as caught:
        asyncio.run(check.run())
    assert TABLE.name in caught.value.source and "OSError" in caught.value.source
    assert TREE_HASH not in caught.value.source


def test_the_check_has_the_pace_it_is_given_and_the_runner_accepts_it():
    check = make([], READ_AT)
    assert (check.interval, check.confirm) == (PACE["interval"], PACE["confirm"])
    assert check.owner == OWNER
    Runner(None, [check], lambda: None, **RUNNER)  # the interval guard accepts it


def test_the_connection_is_eastern_and_read_only():
    kwargs = connection_kwargs(*LOGIN)
    assert kwargs["options"] == (
        "-c timezone=America/New_York -c default_transaction_read_only=on "
        "-c statement_timeout=30s -c lock_timeout=10s "
        "-c idle_in_transaction_session_timeout=30s"
    )
    assert kwargs["connect_timeout"] == 5
    assert (kwargs["keepalives"], kwargs["keepalives_idle"]) == (1, 30)
    assert (kwargs["keepalives_interval"], kwargs["keepalives_count"]) == (10, 3)
    assert kwargs["tcp_user_timeout"] == 30_000
    cut_off = RUNNER["cut_off"].total_seconds()
    worst = (
        CONNECT_TIMEOUT_S
        + STATEMENT_TIMEOUT_S
        + KEEPALIVES_INTERVAL_S * KEEPALIVES_COUNT
        + KEEPALIVES_IDLE_S
    )
    assert worst < cut_off  # the slowest way a read can end is inside the runner's cut-off
    assert (kwargs["host"], kwargs["port"], kwargs["dbname"]) == (
        S["ATLAS_DB_HOST"],
        int(S["ATLAS_DB_PORT"]),
        S["ATLAS_DB_NAME"],
    )
    assert (kwargs["user"], kwargs["password"]) == (S["ATLAS_DB_USER"], TREE_HASH)


def test_the_table_reads_the_query_the_recording_ran():
    assert TABLE.query() == RECORDED["query"]
    assert TABLE.columns == tuple(COLUMNS)


def test_the_reader_selects_only_the_named_columns_and_closes_the_connection():
    taken = [tuple(r[c] for c in COLUMNS) for r in ROWS]
    log = {}

    class Cursor:
        def execute(self, sql, params):
            log["sql"], log["params"] = sql, params

        def fetchall(self):
            return taken

        def close(self):
            log["cursor_closed"] = True

    class Conn:
        def cursor(self):
            return Cursor()

        def close(self):
            log["closed"] = True

    def connect(**kwargs):
        log["kwargs"] = kwargs
        return Conn()

    reader = PgRunReader(*LOGIN, TABLE, connect=connect)
    since = datetime.fromisoformat(RECORDED["since"])
    got = asyncio.run(reader(since))
    assert got == ROWS  # the recorded rows, as this reader returned them
    assert log["sql"] == RECORDED["query"] and log["params"] == (since,)
    assert log["closed"] and log["cursor_closed"]
    assert "-c default_transaction_read_only=on" in log["kwargs"]["options"]


def test_the_connection_closes_when_the_query_fails():
    log = {}

    class Conn:
        def cursor(self):
            raise OSError("down")

        def close(self):
            log["closed"] = True

    reader = PgRunReader(*LOGIN, TABLE, lambda **k: Conn())
    with pytest.raises(OSError):
        asyncio.run(reader(READ_AT))
    assert log["closed"]


def test_default_connect_passes_the_kwargs_to_psycopg2(monkeypatch):
    import psycopg2

    seen = {}
    monkeypatch.setattr(psycopg2, "connect", lambda **kw: seen.update(kw) or "conn")
    assert default_connect(host=S["ATLAS_DB_HOST"], options="o") == "conn"
    assert seen == {"host": S["ATLAS_DB_HOST"], "options": "o"}


# Statuses.


def _slot_at(slot, now, status=None):
    row_id = ID[slot]
    rows = rows_until(now, status={row_id: status} if status else None)
    return observe(make(rows, now))[key(slot)]


def test_a_run_in_progress_is_ok_until_max_run_and_down_after():
    start = STARTED[ID[STUCK]]
    assert _slot_at(STUCK, start + MAX_RUN - timedelta(minutes=1)).ok
    past = _slot_at(STUCK, start + MAX_RUN + timedelta(minutes=1))
    assert (past.ok, past.kind, past.urgency) == (False, Kind.DOWN, Urgency.CRITICAL)
    assert "still running after" in past.title and str(MAX_RUN) in past.title
    assert f"{COLUMNS[0]}={ID[STUCK]}" in past.evidence
    assert f"{COLUMNS[5]}={STATUS['running']}" in past.evidence


def test_a_partial_run_is_quietly_wrong_and_a_warning():
    partial = _slot_at(PARTIAL, READ_AT)
    assert (partial.ok, partial.kind, partial.urgency) == (
        False,
        Kind.QUIETLY_WRONG,
        Urgency.WARNING,
    )
    assert "partial" in partial.title


def test_a_status_the_table_does_not_list_is_a_warning_that_says_unknown():
    """The recorded kind of the run ('timer') stands for a status Atlas does not know."""
    word = ROWS[0]["kind"]
    odd = _slot_at(1, READ_AT, status=word)
    assert (odd.ok, odd.kind, odd.urgency) == (False, Kind.DOWN, Urgency.WARNING)
    assert "unknown status" in odd.title and word in odd.title


def test_a_row_matching_no_slot_that_is_running_is_not_reported_until_max_run():
    watched = [r for r in RUNS if r.run_number != STUCK]
    start = STARTED[ID[STUCK]]
    for now, reported in ((start + MAX_RUN / 2, False), (start + MAX_RUN * 2, True)):
        seen = observe(make(rows_until(now), now, runs=watched))
        assert (f"run:unscheduled:{ID[STUCK]}" in seen) is reported


# Daylight saving: slots and instants meet as UTC. No rows: only the slot arithmetic is read.

FALL_BACK = date(2026, 11, 1)  # 01:30 happens twice (EDT, then EST)
SPRING_FORWARD = date(2026, 3, 8)  # 02:15 does not exist: the slot is 03:15 EDT
ZONE = ZoneInfo("America/New_York")


def no_row_check(day, slot_time, wall, fold=0):
    now = datetime.combine(day, wall, tzinfo=ZONE).replace(fold=fold)
    check = make([], now, runs=[ExpectedRun(slot_time, True, 1)])
    return observe(check)[f"run:{slot_time:%H:%M}"]


def test_on_the_fall_back_day_a_slot_in_the_repeated_hour_is_due_after_its_second_reading():
    slot = dtime(1, 30)
    # 01:45 EDT is before the second 01:30 (EST) plus the grace: not due yet
    assert no_row_check(FALL_BACK, slot, dtime(1, 45), fold=0).ok
    # 01:45 EST is past it: missed
    late = no_row_check(FALL_BACK, slot, dtime(1, 45), fold=1)
    assert not late.ok and "missed" in late.title
    # and 01:30 EST plus half the grace is still inside the grace
    assert no_row_check(FALL_BACK, slot, dtime(1, 30), fold=1).ok


def test_on_the_spring_forward_day_the_missing_0215_is_0315():
    slot = dtime(2, 15)
    assert no_row_check(SPRING_FORWARD, slot, dtime(3, 5)).ok  # before 03:15 EDT
    inside = no_row_check(SPRING_FORWARD, slot, dtime(3, 15))
    assert inside.ok  # 03:15 EDT plus the grace has not passed
    after = no_row_check(SPRING_FORWARD, slot, dtime(3, 25))
    assert not after.ok and "missed" in after.title


# The names the check puts into a query.


@pytest.mark.parametrize(
    "field, name",
    [("name", "audit; drop table x"), ("name", "a.b.c"), ("status", "status desc"), ("id", "")],
)
def test_a_table_or_column_name_must_be_a_plain_sql_name(field, name):
    with pytest.raises(ValueError, match="plain SQL name"):
        RunsTable(**{**asdict(TABLE), field: name})


def test_what_a_plain_name_is():
    assert is_plain_table(SETTINGS["table"]) and is_plain_table(COLUMNS[0])
    assert all(is_plain_name(part) for part in SETTINGS["table"].split("."))
    for bad in ("", "1runs", "ops.", 'ops."runs"', "a.b.c", "runs --", ".runs"):
        assert not is_plain_table(bad), bad
    assert not is_plain_name("ops.runs") and not is_plain_name("a b")
