"""The store: Atlas's own SQLite file, built from observations of the recorded units."""

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from atlas.findings import Kind, Observation, Owner, Urgency
from atlas.store import Store

from .helpers import STATVFS, freed, used_bytes
from .recorded import FIXTURES, MISSING_FINDING_ID, watch

EST = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 8, 9, 0, tzinfo=EST)
# What a day adds to the root mount's used space in the readings test: the one failure-injected
# reading (a GiB).
GROWTH = 1024**3


def unit_state(unit: str) -> dict:
    text = (FIXTURES / "systemctl_show" / f"{unit}.txt").read_text()
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def unit_obs(unit: str, evidence: str | None = None) -> Observation:
    """An observation of a recorded unit: ok only when its recorded ActiveState is active."""
    state = unit_state(unit)
    return Observation(
        check="unit_active",
        key=unit,
        ok=state["ActiveState"] == "active",
        kind=Kind.DOWN,
        urgency=Urgency.CRITICAL,
        owner=Owner.BOTS,
        title=f"{unit} is {state['ActiveState']}",
        evidence=evidence or f"ActiveState={state['ActiveState']} SubState={state['SubState']}",
        affects="what the unit serves",
        first_check=f"systemctl status {unit}",
    )


# The recorded state of stopped.txt, its recorded value "inactive" failure-injected to "failed".
INJECTED_EVIDENCE = unit_obs("stopped").evidence.replace("inactive", "failed")


def as_ok(obs: Observation) -> Observation:
    return replace(obs, ok=True)


def test_the_recordings_give_both_a_down_and_an_up_case():
    assert unit_obs("stopped").ok is False
    assert unit_obs("nginx").ok is True


def test_a_new_problem_opens_one_finding(tmp_path):
    store = Store(tmp_path / "atlas.db")
    obs = unit_obs("stopped")
    assert store.record(obs, T0) == "opened"
    (found,) = store.open_findings()
    assert found.check == "unit_active" and found.key == "stopped"
    assert found.status == "open" and found.first_seen == T0 == found.last_seen
    assert found.first_seen.tzinfo is not None
    assert found.title == obs.title and found.kind is Kind.DOWN and found.owner == Owner.BOTS
    assert found.urgency is Urgency.CRITICAL and found.accepted_reason is None
    assert found.recovered_at is None


def test_the_same_problem_again_is_still_open_not_new(tmp_path):
    store = Store(tmp_path / "atlas.db")
    obs = unit_obs("stopped")
    store.record(obs, T0)
    later = T0 + timedelta(minutes=5)
    assert store.record(obs, later) == "still_open"
    (found,) = store.open_findings()
    assert found.first_seen == T0 and found.last_seen == later


def test_ok_with_nothing_open_is_none_and_opens_nothing(tmp_path):
    store = Store(tmp_path / "atlas.db")
    assert store.record(unit_obs("nginx"), T0) == "none"
    assert store.open_findings() == []


def test_ok_after_open_is_recovered_with_its_duration(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    back = T0 + timedelta(hours=2, minutes=30)
    assert store.record(as_ok(down), back) == "recovered"
    assert store.open_findings() == []
    done = store.find("unit_active", "stopped")
    assert done.status == "recovered" and done.recovered_at == back
    assert done.recovered_at - done.first_seen == timedelta(hours=2, minutes=30)
    assert store.record(as_ok(down), back + timedelta(minutes=5)) == "none"


def test_an_ok_held_back_from_recovering_is_a_reading_only(tmp_path):
    """The runner's recovery hold: the ok is kept as an observation, the finding stays open."""
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    assert store.record(as_ok(down), T0 + timedelta(minutes=1), recover=False) == "held"
    assert [f.key for f in store.open_findings()] == ["stopped"]
    assert store.latest("unit_active", "stopped") == (T0 + timedelta(minutes=1), True)
    assert store.record(as_ok(unit_obs("nginx")), T0, recover=False) == "none"


def test_a_problem_that_returns_after_recovery_is_a_new_finding(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    store.record(as_ok(down), T0 + timedelta(hours=1))
    assert store.record(down, T0 + timedelta(hours=2)) == "opened"
    (found,) = store.open_findings()
    assert found.first_seen == T0 + timedelta(hours=2)
    first = store.get(1)
    assert first.status == "recovered" and found.id != first.id


def test_findings_are_per_check_and_key(tmp_path):
    store = Store(tmp_path / "atlas.db")
    store.record(unit_obs("stopped"), T0)
    other = unit_obs("stopped")
    assert store.record(replace(other, key="cron"), T0) == "opened"
    assert len(store.open_findings()) == 2


def test_history_is_every_observation_since_oldest_first(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    store.record(as_ok(down), T0 + timedelta(minutes=10))
    store.record(unit_obs("nginx"), T0 + timedelta(minutes=20))
    store.record(down, T0 + timedelta(minutes=30))
    other = unit_obs("nginx")
    store.record(replace(other, check="other_check"), T0 + timedelta(minutes=40))
    rows = store.history("unit_active", T0 + timedelta(minutes=10))
    assert rows == [
        (T0 + timedelta(minutes=10), True),
        (T0 + timedelta(minutes=20), True),
        (T0 + timedelta(minutes=30), False),
    ]
    assert all(t.tzinfo is not None for t, _ in rows)
    assert store.history("nothing", T0) == []


def test_the_store_survives_a_reopen_of_the_file(tmp_path):
    path = tmp_path / "atlas.db"
    down = unit_obs("stopped")
    first = Store(path)
    first.record(down, T0)
    first.record(down, T0 + timedelta(minutes=5))
    (before,) = first.open_findings()
    again = Store(path)  # a fresh Store on the same file is the restart
    (found,) = again.open_findings()
    assert found.id == before.id and found.first_seen == T0
    assert found.last_seen == T0 + timedelta(minutes=5)
    assert again.record(down, T0 + timedelta(minutes=10)) == "still_open"
    assert len(again.history("unit_active", T0)) == 3
    back = T0 + timedelta(hours=1)
    assert again.record(as_ok(down), back) == "recovered"
    done = again.get(before.id)
    assert done.id == before.id and done.first_seen == T0 and done.recovered_at == back


def test_the_file_is_in_wal_mode_and_connect_reaches_it(tmp_path):
    store = Store(tmp_path / "atlas.db")
    conn = store.connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        conn.execute("CREATE TABLE outbox (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    store.record(unit_obs("stopped"), T0)
    assert len(store.open_findings()) == 1


def test_evidence_text_is_kept_as_given_and_hashed(tmp_path):
    snapshot = json.loads((FIXTURES / "snapshots" / "1.json").read_text())
    evidence = json.dumps(snapshot["docker"], sort_keys=True)
    obs = unit_obs("stopped", evidence=evidence)
    store = Store(tmp_path / "atlas.db")
    store.record(obs, T0)
    conn = store.connect()
    try:
        conn.row_factory = sqlite3.Row
        (row,) = conn.execute("SELECT * FROM findings").fetchall()
        stored = dict(row)
    finally:
        conn.close()
    assert stored["evidence"] == evidence
    assert stored["evidence_hash"] == hashlib.sha256(evidence.encode()).hexdigest()
    (found,) = store.open_findings()
    assert found.evidence == evidence
    assert found.evidence_hash == stored["evidence_hash"]


def test_accepting_silences_the_same_evidence(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    (found,) = store.open_findings()
    store.accept(found.id, "stopped on purpose", T0 + timedelta(minutes=1))
    got = store.get(found.id)
    assert got.status == "accepted"
    assert got.accepted_reason == "stopped on purpose"
    assert store.open_findings() == []
    later = T0 + timedelta(hours=1)
    assert store.record(down, later) == "none"
    assert store.get(found.id).last_seen == later


def test_accepted_finding_reopens_when_its_evidence_changes(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    (found,) = store.open_findings()
    store.accept(found.id, "known", T0)
    changed = unit_obs("stopped", evidence=INJECTED_EVIDENCE)
    assert store.record(changed, T0 + timedelta(hours=1)) == "reopened"
    (again,) = store.open_findings()
    assert again.id == found.id and again.status == "open"
    assert again.evidence == INJECTED_EVIDENCE
    assert again.accepted_reason is None


def test_an_observation_with_a_fingerprint_is_hashed_by_it_not_by_its_evidence(tmp_path):
    """The condition is hashed; the live reading in the evidence is only shown."""
    store = Store(tmp_path / "atlas.db")
    down = replace(unit_obs("stopped"), fingerprint="ActiveState=inactive")
    store.record(down, T0)
    (found,) = store.open_findings()
    assert found.evidence_hash == hashlib.sha256(b"ActiveState=inactive").hexdigest()
    store.accept(found.id, "known", T0)
    moved = replace(down, evidence=INJECTED_EVIDENCE)  # the shown text moves, the condition not
    assert store.record(moved, T0 + timedelta(hours=1)) == "none"
    assert store.get(found.id).status == "accepted"
    other = replace(down, fingerprint="ActiveState=failed")
    assert store.record(other, T0 + timedelta(hours=2)) == "reopened"


def test_an_accepted_finding_that_recovers_does_so_silently(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    (found,) = store.open_findings()
    store.accept(found.id, "known", T0)
    back = T0 + timedelta(hours=1)
    assert store.record(as_ok(down), back) == "none"
    got = store.get(found.id)
    assert got.status == "recovered" and got.recovered_at == back


def test_get_and_find_return_none_when_absent(tmp_path):
    store = Store(tmp_path / "atlas.db")
    assert store.get(MISSING_FINDING_ID) is None
    assert store.find("unit_active", "cron") is None  # a recorded unit nothing was recorded for


def test_accept_says_what_happened(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    (found,) = store.open_findings()
    assert found.id != MISSING_FINDING_ID
    with pytest.raises(KeyError):
        store.accept(MISSING_FINDING_ID, "no such finding", T0)
    store.accept(found.id, "known", T0)
    with pytest.raises(ValueError, match="accepted"):
        store.accept(found.id, "again", T0)
    assert store.get(found.id).accepted_reason == "known"
    store.record(as_ok(down), T0 + timedelta(hours=1))
    with pytest.raises(ValueError, match="recovered"):
        store.accept(found.id, "too late", T0 + timedelta(hours=2))


class RecoveryInBetween:
    """Store.accept's connection, its reads passed through; right after accept reads the
    finding's status, a recovery of that finding is tried from a second connection (failure
    injection: the runner's tick and the owner's accept interleave)."""

    def __init__(self, conn: sqlite3.Connection, recover):
        self._conn, self._recover = conn, recover

    def execute(self, sql, *args):
        cursor = self._conn.execute(sql, *args)
        if sql.startswith("SELECT status FROM findings"):
            self._recover()
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)


def test_accept_takes_the_write_lock_before_it_reads_the_status(tmp_path, monkeypatch):
    """The real unit's finding is open when accept reads it, and its recovery comes in right
    then: either the accept is refused (it recovered first) or the recovery waits for it, never
    an accepted finding that also recovered."""
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    store.record(down, T0)
    (found,) = store.open_findings()
    other = Store(tmp_path / "atlas.db")
    monkeypatch.setattr(  # the second writer does not wait 30 seconds for the lock
        other, "connect", lambda: sqlite3.connect(other.path, timeout=0.1)
    )
    tried = []

    def recover():
        try:
            tried.append(other.record(as_ok(down), T0 + timedelta(minutes=5)))
        except sqlite3.OperationalError as exc:
            tried.append(str(exc))

    real_connect = store.connect
    monkeypatch.setattr(store, "connect", lambda: RecoveryInBetween(real_connect(), recover))
    try:
        store.accept(found.id, "known", T0 + timedelta(minutes=4))
        outcome = "accepted"
    except ValueError:
        outcome = "refused"
    after = store.get(found.id)
    assert (outcome, after.status, after.recovered_at, tried) == (
        "accepted",
        "accepted",
        None,
        ["database is locked"],
    )


def test_naive_times_are_refused(tmp_path):
    store = Store(tmp_path / "atlas.db")
    down = unit_obs("stopped")
    naive = T0.replace(tzinfo=None)
    with pytest.raises(ValueError, match="at"):
        store.record(down, naive)
    store.record(down, T0)
    (found,) = store.open_findings()
    with pytest.raises(ValueError, match="at"):
        store.accept(found.id, "known", naive)
    with pytest.raises(ValueError, match="since"):
        store.history("unit_active", naive)
    assert store.get(found.id).status == "open"
    assert len(store.history("unit_active", T0)) == 1


def test_history_can_be_narrowed_to_one_key_and_keys_are_listed(tmp_path):
    store = Store(tmp_path / "atlas.db")
    for name in ("nginx", "cron"):
        store.record(as_ok(unit_obs(name)), T0)
    store.record(as_ok(unit_obs("nginx")), T0 + timedelta(hours=1))
    both = store.history("unit_active", T0)
    assert len(both) == 3
    assert len(store.history("unit_active", T0, key="nginx")) == 2
    assert len(store.history("unit_active", T0 + timedelta(minutes=1), key="nginx")) == 1
    assert store.keys("unit_active") == ["cron", "nginx"]
    assert store.keys("nothing") == []


def test_readings_are_kept_in_order_and_filtered_by_time(tmp_path):
    """The recorded mounts' used bytes; the root's a day later is the same recording with the
    free blocks of GROWTH gone (the one failure-injected reading)."""
    store = Store(tmp_path / "atlas.db")
    root, boot = used_bytes(STATVFS["/"]), used_bytes(STATVFS["/boot"])
    later = used_bytes(freed(STATVFS["/"], -GROWTH))
    assert later > root
    store.add_reading("host", "disk:/", T0 + timedelta(days=1), later)
    store.add_reading("host", "disk:/", T0, root)
    store.add_reading("host", "disk:/boot", T0, boot)
    assert store.readings("host", "disk:/", T0) == [(T0, root), (T0 + timedelta(days=1), later)]
    assert store.readings("host", "disk:/", T0 + timedelta(hours=1)) == [
        (T0 + timedelta(days=1), later)
    ]
    assert store.reading_keys("host") == ["disk:/", "disk:/boot"]
    with pytest.raises(ValueError, match="since"):
        store.readings("host", "disk:/", T0.replace(tzinfo=None))


def test_observations_are_indexed_by_check_key_and_id(tmp_path):
    """latest(), history(key=) and FLEET read one key's newest rows: an index serves them."""
    store = Store(tmp_path / "atlas.db")
    conn = store.connect()
    try:
        names = [
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='observations'"
            )
        ]
        columns = [[c[2] for c in conn.execute(f"PRAGMA index_info({n})")] for n in names]
    finally:
        conn.close()
    assert ["check_name", "key", "id"] in columns


# ---- retention ---------------------------------------------------------------------------


def test_the_prune_compares_instants_on_the_night_the_clocks_go_back(tmp_path):
    """Stored times carry their own offset, so as text an EST time can sort before an EDT one
    it is later than. Real observations of a real unit at moved clocks around 01:30 on
    2026-11-01 (the hour that happens twice): only what is older than the cutoff goes, and
    findings stay whatever their age."""
    from atlas.store import UTC, _iso

    store = Store(tmp_path / "atlas.db")
    cutoff = datetime(2026, 11, 1, 1, 30, tzinfo=EST)  # the first 01:30 (EDT)
    older = datetime(2026, 11, 1, 1, 20, tzinfo=EST)
    newer = datetime(2026, 11, 1, 1, 5, tzinfo=EST, fold=1)  # the second 01:05 (EST)
    assert _iso(newer) < _iso(cutoff) and newer.astimezone(UTC) > cutoff.astimezone(UTC)
    down = unit_obs("stopped")
    store.record(down, older - timedelta(days=1))  # a finding older than everything
    for when in (older, newer):
        store.record(as_ok(unit_obs("nginx")), when)
        store.add_reading(
            "host",
            "disk:/",
            when,
            json.loads((FIXTURES / "statvfs.json").read_text())["/"]["blocks"],
        )
    assert store.prune(cutoff) == (2, 1)  # the finding's observation and the older ok
    assert [
        t.astimezone(UTC) for t, _ in store.history("unit_active", older - timedelta(days=2))
    ] == [newer.astimezone(UTC)]
    assert [
        t.astimezone(UTC) for t, _ in store.readings("host", "disk:/", older - timedelta(days=2))
    ] == [newer.astimezone(UTC)]
    assert [f.key for f in store.open_findings()] == ["stopped"]
    with pytest.raises(ValueError, match="before"):
        store.prune(cutoff.replace(tzinfo=None))


def test_the_prune_finds_its_rows_through_an_index_on_their_time(tmp_path):
    """The daily prune deletes by time: an index on `at` serves it, so it never scans the whole
    table while a tick waits for the write lock."""
    from atlas.store import PRUNE

    store = Store(tmp_path / "atlas.db")
    stamp = T0.isoformat()
    conn = store.connect()
    try:
        for table in ("observations", "readings"):
            plan = conn.execute(
                "EXPLAIN QUERY PLAN " + PRUNE.format(table=table), (stamp, stamp)
            ).fetchall()
            details = " ".join(row[-1] for row in plan)
            assert "USING INDEX" in details and "(at<?)" in details, (table, details)
    finally:
        conn.close()


def test_rows_with_todays_owner_labels_load_and_print_as_they_did(tmp_path):
    """A finding per owner label (the recorded unit's observation, its owner set to the label):
    the code's own labels and the watch list's. Each loads after the store is opened again, with
    its label as it was written, and prints its display name."""
    from atlas.report import critical_text

    path = tmp_path / "atlas.db"
    store = Store(path)
    labels = ["bots", *watch()["owners"], "owner"]
    for n, label in enumerate(labels):
        store.record(replace(unit_obs("stopped"), key=f"u{n}", owner=label), T0)
    again = Store(path)
    found = {f.key: f for f in again.open_findings()}
    assert [found[f"u{n}"].owner for n in range(len(labels))] == labels
    names = {"app": watch()["owners"]["app"], "owner": "you"}
    text = critical_text(found["u2"], now=T0, shadow=False, owners=names)
    assert f"Owner: {names['app']}." in text
    # a label with no display name prints as itself
    assert "Owner: ops." in critical_text(found["u1"], now=T0, shadow=False, owners=names)
