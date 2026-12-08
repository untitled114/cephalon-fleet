"""The snapshot check (the containers, flapping and the journal) on the recorded snapshots,
with failure injection."""

import asyncio
import copy
import json
import os
import threading
import time
from datetime import datetime, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo

import pytest

from atlas.checks.snapshot import FLAPPING, Flapping, Section, SnapshotCheck
from atlas.findings import Kind, Urgency
from atlas.runner import CheckFailed, Confirm, Runner, confirm_for
from atlas.store import Store

from .helpers import CONTAINERS, MAX_AGE, SNAPSHOT, TAKEN, over_the_cap
from .recorded import FIXTURES, RUNNER, pace, watch

EASTERN = ZoneInfo("America/New_York")
SERIES = [
    json.loads((FIXTURES / "snapshots" / f"{n}.json").read_text()) for n in range(1, 14)
]  # 30 seconds apart
CAP_PCT = watch()["snapshot"]["journal_over_cap_pct"]
_RULE = watch()["container_flapping"]
RULE = Flapping(Fraction(_RULE["down_share"]), timedelta(minutes=_RULE["within_min"]))
OWNERS = {c.name: c.owner for c in CONTAINERS}
PRODUCTION = [c.name for c in CONTAINERS if c.production]
OTHERS = [c.name for c in CONTAINERS if not c.production]
UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def make(tmp_path, data, now=None, **over):
    """The snapshot check on `data` (settings overridable as `over`)."""
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(data))
    args = dict(
        path=path,
        max_age=MAX_AGE,
        containers=CONTAINERS,
        journal_over_cap_pct=CAP_PCT,
        clock=lambda: now or TAKEN + timedelta(minutes=1),
        **pace("snapshot"),
    )
    args.update(over)
    return SnapshotCheck(**args)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "atlas.db")


def real():
    return copy.deepcopy(SNAPSHOT)


def by_key(observations):
    return {o.key: o for o in observations}


def container(data: dict, name: str) -> dict:
    return next(c for c in data["docker"]["containers"] if c["name"] == name)


async def test_the_recorded_snapshot_has_one_true_finding_the_exited_container(tmp_path):
    """The journal sits at its cap by design; the recording's one container that is down is the
    one that exited."""
    check = make(tmp_path, real())
    observations = await check.run()
    assert [o.key for o in observations if not o.ok] == ["container:batch"]
    assert check.name == "snapshot"
    assert check.interval == pace("snapshot")["interval"]
    assert check.confirm == pace("snapshot")["confirm"]


async def test_a_stale_snapshot_fails_every_section(tmp_path):
    check = make(tmp_path, real(), now=TAKEN + MAX_AGE + timedelta(seconds=1))
    with pytest.raises(CheckFailed) as caught:
        await check.run()
    assert "stale" in str(caught.value)


async def test_a_snapshot_at_the_max_age_is_not_stale(tmp_path):
    seen = by_key(await make(tmp_path, real(), now=TAKEN + MAX_AGE).run())
    assert seen["section:docker"].ok


async def test_a_snapshot_dated_in_the_future_is_stale(tmp_path):
    """The recording read a minute before its own taken_at (the clock failure-injected): a
    file that claims a later time than now says nothing about now."""
    check = make(tmp_path, real(), now=TAKEN - timedelta(minutes=1))
    with pytest.raises(CheckFailed) as caught:
        await check.run()
    assert "stale" in str(caught.value) and "in the future" in str(caught.value)
    assert caught.value.fingerprint == f"the snapshot file {tmp_path / 'snapshot.json'} (stale)"


async def test_a_missing_or_unreadable_snapshot_is_a_check_failure(tmp_path):
    check = make(tmp_path, real())
    (tmp_path / "snapshot.json").unlink()
    with pytest.raises(CheckFailed):
        await check.run()
    (tmp_path / "snapshot.json").write_text("{half a file")
    with pytest.raises(CheckFailed):
        await check.run()


async def test_a_snapshot_without_a_time_is_a_check_failure(tmp_path):
    data = real()
    del data["taken_at"]
    with pytest.raises(CheckFailed):
        await make(tmp_path, data).run()


async def test_a_hung_snapshot_read_leaves_the_event_loop_free(tmp_path):
    """The snapshot path is a named pipe with no writer yet, so opening it hangs as a stuck
    mount does: the read waits off the event loop, and the run answers once the recorded
    snapshot is written into the pipe."""
    check = make(tmp_path, real())
    path = tmp_path / "snapshot.json"
    path.unlink()
    os.mkfifo(path)
    text = json.dumps(real())

    def write():
        with open(path, "w") as pipe:
            pipe.write(text)

    late = threading.Timer(5, write)  # never left hanging, whatever the code under test does
    late.start()
    try:
        running = asyncio.ensure_future(check.run())
        started = time.monotonic()
        await asyncio.sleep(0.05)
        stalled = time.monotonic() - started
        assert not running.done()
        late.cancel()
        threading.Thread(target=write).start()
        seen = by_key(await running)
    finally:
        late.cancel()
    assert stalled < 1
    assert seen["section:docker"].ok and seen["container:cache"].ok


async def test_a_failed_section_is_a_check_failure_not_a_clean_bill(tmp_path):
    data = real()
    data["docker"] = {"ok": False, "error": "docker: docker exited 1"}
    seen = by_key(await make(tmp_path, data).run())
    bad = seen["section:docker"]
    assert not bad.ok
    assert (bad.kind, bad.urgency, bad.owner) == (Kind.DOWN, Urgency.WARNING, "bots")
    assert "docker exited 1" in bad.evidence
    assert not any(k.startswith("container:") for k in seen)  # nothing read from a broken section
    assert seen["section:journal"].ok


async def test_a_missing_section_is_not_a_clean_bill(tmp_path):
    data = real()
    del data["journal"]
    seen = by_key(await make(tmp_path, data).run())
    assert not seen["section:journal"].ok
    assert seen["section:journal"].evidence == "section missing from the snapshot"
    assert "journal" not in seen


async def test_an_unhealthy_container_is_down(tmp_path):
    data = real()
    container(data, PRODUCTION[0])["health"] = "unhealthy"
    seen = by_key(await make(tmp_path, data).run())
    down = seen[f"container:{PRODUCTION[0]}"]
    assert not down.ok
    assert (down.kind, down.urgency, down.owner) == (
        Kind.DOWN,
        Urgency.CRITICAL,
        OWNERS[PRODUCTION[0]],
    )
    assert down.first_check == f"docker logs {PRODUCTION[0]}"
    assert "unhealthy" in down.evidence and "running" in down.evidence
    assert seen["container:cache"].ok


async def test_an_exited_non_production_container_is_a_warning(tmp_path):
    data = real()
    container(data, "cache")["state"] = "exited"
    seen = by_key(await make(tmp_path, data).run())
    assert seen["container:cache"].urgency == Urgency.WARNING
    assert not seen["container:cache"].ok
    assert seen["container:cache"].evidence == "state=exited health=None"


async def test_the_recorded_exited_container_is_a_warning_naming_what_it_serves(tmp_path):
    seen = by_key(await make(tmp_path, real()).run())
    batch = seen["container:batch"]
    assert not batch.ok and batch.urgency == Urgency.WARNING
    assert batch.title == "container batch is not running well"
    assert batch.evidence == "state=exited health=None"
    assert batch.affects == "what batch serves"
    assert seen[f"container:{PRODUCTION[0]}"].affects == "production"


async def test_a_watched_container_missing_from_docker_is_down(tmp_path):
    data = real()
    data["docker"]["containers"] = [c for c in data["docker"]["containers"] if c["name"] != "cache"]
    seen = by_key(await make(tmp_path, data).run())
    assert not seen["container:cache"].ok
    assert "not listed" in seen["container:cache"].evidence


async def test_a_container_that_is_not_watched_is_not_read(tmp_path):
    seen = by_key(await make(tmp_path, real(), containers=CONTAINERS[:1]).run())
    assert [k for k in seen if k.startswith("container:")] == [
        SnapshotCheck.container_key(CONTAINERS[0].name)
    ]


# ---- the journal -------------------------------------------------------------------------


def cap_bytes(data: dict) -> int:
    cap = data["journal"]["cap"]
    return int(cap[:-1]) * UNITS[cap[-1]]


async def test_the_recorded_journal_at_its_cap_is_ok(tmp_path):
    data = real()
    assert data["journal"]["bytes"] == cap_bytes(data)
    seen = by_key(await make(tmp_path, data).run())
    assert seen["journal"].ok
    used, cap = data["journal"]["bytes"], data["journal"]["cap"]
    percent = round(100 * used / cap_bytes(data))
    assert seen["journal"].evidence == f"{used} bytes used of cap {cap} ({percent} percent)"
    assert seen["journal"].fingerprint == f"journal below {CAP_PCT} percent of its cap {cap}"


async def test_a_journal_past_its_cap_by_the_margin_is_heading_for_a_wall(tmp_path):
    seen = by_key(await make(tmp_path, over_the_cap(real())).run())
    j = seen["journal"]
    assert not j.ok
    assert (j.kind, j.urgency, j.owner) == (Kind.HEADING_FOR_A_WALL, Urgency.WARNING, "bots")
    assert j.title == "the journal is past its size cap (rotation is not keeping up)"
    data = over_the_cap(real())
    cap = data["journal"]["cap"]
    assert (
        cap in j.evidence
        and f"{round(100 * data['journal']['bytes'] / cap_bytes(data))} percent" in j.evidence
    )
    assert j.fingerprint == f"journal at or above {CAP_PCT} percent of its cap {cap}"


async def test_a_journal_between_its_cap_and_the_margin_or_with_no_cap_is_fine(tmp_path):
    between = 1 + (CAP_PCT / 100 - 1) / 2
    assert by_key(await make(tmp_path, over_the_cap(real(), between)).run())["journal"].ok
    data = over_the_cap(real(), 1.15)
    data["journal"]["cap"] = None
    seen = by_key(await make(tmp_path, data).run())["journal"]
    assert seen.ok and "no SystemMaxUse set" in seen.evidence
    assert seen.fingerprint == "journal no cap"


async def test_a_journal_at_the_margin_is_a_finding_and_one_byte_under_is_not(tmp_path):
    data = real()
    data["journal"].update({"cap": "2000", "bytes": 2000 * CAP_PCT // 100})
    assert not by_key(await make(tmp_path, data).run())["journal"].ok
    data["journal"]["bytes"] -= 1
    assert by_key(await make(tmp_path, data).run())["journal"].ok


@pytest.mark.parametrize("suffix", sorted(UNITS))
async def test_a_journal_cap_in_any_unit_is_understood(tmp_path, suffix):
    data = real()
    data["journal"].update({"cap": f"100{suffix}", "bytes": int(1.15 * 100 * UNITS[suffix])})
    assert not by_key(await make(tmp_path, data).run())["journal"].ok
    data["journal"]["bytes"] = int(1.04 * 100 * UNITS[suffix])  # inside the margin
    assert by_key(await make(tmp_path, data).run())["journal"].ok


async def test_a_journal_cap_with_a_fraction_and_one_without_a_unit_are_understood(tmp_path):
    data = real()
    data["journal"].update({"cap": "1.5M", "bytes": int(1.15 * 1.5 * UNITS["M"])})
    assert not by_key(await make(tmp_path, data).run())["journal"].ok
    data["journal"].update({"cap": "1000", "bytes": 1200})
    assert not by_key(await make(tmp_path, data).run())["journal"].ok


async def test_a_journal_cap_it_cannot_read_is_a_down_section(tmp_path):
    data = real()
    data["journal"]["cap"] = "lots"
    check = make(tmp_path, data)
    seen = by_key(await check.run())
    assert not seen["section:journal"].ok
    assert "unreadable (ValueError)" in seen["section:journal"].evidence
    assert "journal" not in seen and "journal" in check.unknown_prefixes


async def test_the_journal_margin_comes_from_the_constructor(tmp_path):
    data = over_the_cap(real(), 1.15)
    assert not by_key(await make(tmp_path, data).run())["journal"].ok
    assert by_key(await make(tmp_path, data, journal_over_cap_pct=120).run())["journal"].ok


async def test_every_observation_is_complete(tmp_path):
    data = over_the_cap(real())
    container(data, "cache")["state"] = "exited"
    for o in await make(tmp_path, data).run():
        assert o.check == "snapshot"
        assert o.first_check and o.affects and o.title


# ---- through the runner and the sections ------------------------------------------------


async def test_a_watched_container_removed_stays_down_through_the_runner(tmp_path, store):
    """Absence clears what a check stops listing, but a watched container is reported explicitly."""
    data = real()
    data["docker"]["containers"] = [
        c for c in data["docker"]["containers"] if c["name"] != PRODUCTION[0]
    ]
    check = make(tmp_path, data)
    assert check.absence_means_ok is True
    runner = Runner(store, [check], clock=lambda: TAKEN, **RUNNER)
    runner.checks[0].confirm = Confirm(1, timedelta(0))  # one reading is enough for this test
    await runner.tick(TAKEN)
    key = f"container:{PRODUCTION[0]}"
    found = store.find("snapshot", key)
    assert found is not None and found.status == "open"
    await runner.tick(TAKEN + check.interval)
    assert store.find("snapshot", key).status == "open"


async def test_a_bad_section_marks_its_key_prefixes_unknown(tmp_path):
    data = real()
    check = make(tmp_path, data)
    await check.run()
    assert check.unknown_prefixes == set()
    data["docker"]["ok"] = False
    data["journal"]["ok"] = False
    check = make(tmp_path, data)
    await check.run()
    assert check.unknown_prefixes == {"container:", "journal"}


async def test_a_failed_docker_section_leaves_an_open_container_finding_open(tmp_path, store):
    """The recorded exited container opens its finding; the next run's docker section is not
    ok: the finding stays open, nothing recovers."""
    check = make(tmp_path, real())
    check.confirm = Confirm(1, timedelta(0))
    runner = Runner(store, [check], clock=lambda: TAKEN, **RUNNER)
    await runner.tick(TAKEN)
    assert store.find("snapshot", "container:batch").status == "open"
    broken = real()
    broken["docker"] = {"ok": False, "error": "docker: exited 1"}
    (tmp_path / "snapshot.json").write_text(json.dumps(broken))
    changes = await runner.tick(TAKEN + check.interval)
    assert store.find("snapshot", "container:batch").status == "open"
    assert "recovered" not in changes


async def test_without_further_sections_the_check_reads_the_containers_and_the_journal(tmp_path):
    check = make(tmp_path, real())
    keys = sorted(o.key for o in await check.run())
    assert keys == sorted(
        ["section:docker", "section:journal", "journal"]
        + [SnapshotCheck.container_key(c.name) for c in CONTAINERS]
    )


async def test_a_further_section_is_read_between_the_containers_and_the_journal(tmp_path):
    """Collected, not judged: with no reader it gives only its own could-not-be-read reading,
    in the order the store records them in."""
    data = real()
    data["extra"] = {"ok": True}
    check = make(tmp_path, data, sections=[Section("extra", ("extra:",))])
    observations = await check.run()
    assert [o.key for o in observations if o.key.startswith("section:")] == [
        "section:docker",
        "section:extra",
        "section:journal",
    ]
    assert all(o.ok for o in observations if o.key == "section:extra")


async def test_a_further_section_that_cannot_be_read_is_unknown_and_never_clean(tmp_path):
    data = real()
    data["extra"] = {"ok": True}

    def observe(section):
        return [section["absent"]]

    check = make(tmp_path, data, sections=[Section("extra", ("extra:",), observe)])
    seen = by_key(await check.run())
    assert not seen["section:extra"].ok
    assert seen["section:extra"].evidence == "extra: unreadable (KeyError)"
    assert "extra:" in check.unknown_prefixes
    missing = by_key(await make(tmp_path, real(), sections=[Section("extra", ("extra:",))]).run())
    assert missing["section:extra"].evidence == "section missing from the snapshot"


async def test_a_good_section_names_the_keys_it_still_could_not_see(tmp_path):
    data = real()
    data["extra"] = {"ok": True}
    section = Section(
        "extra", ("extra:",), lambda s: [], unseen=lambda s: {"extra:one", "extra:two"}
    )
    check = make(tmp_path, data, sections=[section])
    seen = by_key(await check.run())
    assert seen["section:extra"].ok
    assert check.unknown_prefixes == {"extra:one", "extra:two"}


# ---- container flapping ------------------------------------------------------------------


def taken(n: int) -> datetime:
    """The recorded time of the series' reading n: the clock a reading is made at."""
    return datetime.fromisoformat(SERIES[n]["taken_at"])


# The recordings are 30 seconds apart, shorter than the watch list's window: the window is the
# recorded span (moved configuration), with the watch list's share.
SPAN = Flapping(RULE.share, taken(len(SERIES) - 1) - taken(0))


def window_of(name: str) -> tuple[int, int, int]:
    """(down, readings, spells) of one container in the readings inside the span's window ending
    at the last reading, from the recorded states."""
    last = taken(len(SERIES) - 1)
    kept = [
        container(SERIES[n], name)["state"] == "running"
        for n in range(len(SERIES))
        if taken(n) > last - SPAN.within
    ]
    spells = sum(1 for n, up in enumerate(kept) if not up and (n == 0 or kept[n - 1]))
    return kept.count(False), len(kept), spells


async def read_series(tmp_path, rule):
    """The check reading the recorded series, each reading at its own recorded time; yields the
    check, the file and what each reading made of the containers, by key."""
    clock = [taken(0)]
    check = make(tmp_path, SERIES[0], clock=lambda: clock[0], flapping=rule)
    path = tmp_path / "snapshot.json"
    out = []
    for n in range(len(SERIES)):
        clock[0] = taken(n)
        path.write_text(json.dumps(SERIES[n]))
        out.append(by_key(await check.run()))
    return check, path, clock, out


def states(name: str) -> str:
    return "".join("R" if container(s, name)["state"] == "running" else "d" for s in SERIES)


def test_the_series_is_the_recorded_blinker():
    assert states("blinker") == "RRRdddddRdddd"
    assert states("batch") == "d" * 13
    assert states("web") == states("cache") == "R" * 13


async def test_the_flap_rule_reads_the_share_of_down_readings_in_the_window(tmp_path):
    """The recorded blinker series, each reading at its recorded time. Until the readings span
    the window a down reading is a plain down and a running one is unknown (never clean); then,
    down in the share of the readings within it in 2 or more spells, the container keeps going
    down on its own key."""
    check, _, _, readings = await read_series(tmp_path, SPAN)
    for n, seen in enumerate(readings[:-1]):  # the readings do not span the window yet
        if states("blinker")[n] == "d":
            plain = seen["container:blinker"]
            assert not plain.ok and plain.title == "container blinker is not running well"
            assert (plain.evidence, plain.fingerprint) == ("state=restarting health=None", "")
        else:
            assert "container:blinker" not in seen
    seen = readings[-1]
    downs, total, spells = window_of("blinker")
    assert spells >= 2 and Fraction(downs, total) >= SPAN.share
    judged = seen["container:blinker"]
    assert not judged.ok
    assert (judged.kind, judged.urgency, judged.owner) == (
        Kind.DOWN,
        Urgency.WARNING,
        OWNERS["blinker"],
    )
    assert judged.title == "container blinker keeps going down"
    assert judged.evidence == (
        f"state=restarting health=None; down in {downs} of {total} readings within "
        f"{SPAN.within}, in {spells} separate spells"
    )
    assert judged.fingerprint == FLAPPING
    # the exited container is down the whole window, in one spell: the plain down it always was
    batch = seen["container:batch"]
    assert not batch.ok and batch.title == "container batch is not running well"
    assert batch.fingerprint == ""
    assert window_of("batch")[2] == 1
    assert seen["container:web"].ok and seen["container:cache"].ok
    assert check.unknown_prefixes == set()
    assert not any(k.startswith("container-flap") for k in seen)


async def test_a_container_that_keeps_going_down_stays_down_on_a_running_reading(tmp_path):
    """The recorded blinker series, then one more reading (the last recorded time, the clock
    one interval on): its state failure-injected to running, inside the window it still keeps
    going down."""
    check, path, clock, _ = await read_series(tmp_path, SPAN)
    clock[0] += check.interval
    data = copy.deepcopy(SERIES[-1])
    container(data, "blinker")["state"] = "running"
    path.write_text(json.dumps(data))
    seen = by_key(await check.run())
    running = seen["container:blinker"]
    assert not running.ok and running.fingerprint == FLAPPING
    assert running.evidence.startswith("state=running health=None; down in ")


async def test_a_failed_docker_section_is_unknown_as_it_always_was(tmp_path):
    data = real()
    data["docker"]["ok"] = False
    with_rule = make(tmp_path, data, flapping=RULE)
    await with_rule.run()
    without = make(tmp_path, data)
    await without.run()
    assert with_rule.unknown_prefixes == without.unknown_prefixes
    assert "container:" in with_rule.unknown_prefixes


def test_the_containers_key_keeps_the_checks_own_confirm(tmp_path):
    """No key of the flap's own and no Confirm of its own: the container's finding keeps the
    snapshot check's Confirm, so a plain outage is what it always was."""
    check = make(tmp_path, real(), flapping=RULE)
    assert (
        confirm_for(check, "container:blinker", RUNNER["fact_read"]) == pace("snapshot")["confirm"]
    )
    assert not hasattr(check, "confirm_for_key")


async def test_without_a_rule_no_container_is_judged_flapping(tmp_path):
    check = make(tmp_path, real(), flapping=None)
    seen = by_key(await check.run())
    assert seen["container:blinker"].ok and check.unknown_prefixes == set()


async def test_a_container_down_in_fewer_than_the_share_of_its_readings_is_not_flapping(tmp_path):
    """A share above the blinker's share of down readings in the window reads it as a plain
    reading."""
    downs, total, _ = window_of("blinker")
    strict = Flapping(Fraction(downs + 1, total), SPAN.within)
    _, _, _, readings = await read_series(tmp_path, strict)
    seen = readings[-1]
    assert seen["container:blinker"].title == "container blinker is not running well"
    assert seen["container:blinker"].fingerprint == ""


async def test_a_container_down_in_exactly_the_share_of_its_readings_is_flapping(tmp_path):
    downs, total, _ = window_of("blinker")
    exact = Flapping(Fraction(downs, total), SPAN.within)
    _, _, _, readings = await read_series(tmp_path, exact)
    assert readings[-1]["container:blinker"].fingerprint == FLAPPING
