"""Accepting a finding, on findings the real checks build from the recordings.

The evidence of a reopened finding is failure-injected on the same real observation (a unit's
Result, the journal's size); the Discord transport is the same code double the client tests use.
"""

import copy
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from atlas.accept import Accept, apply, handle, parse
from atlas.checks.host import HostCheck
from atlas.checks.units import UnitsCheck
from atlas.checks.web import CertCheck, WatchedDomain
from atlas.outbox import Outbox
from atlas.report import Today, critical_text, digest_text
from atlas.runner import Runner

from .helpers import (
    MEMINFO,
    SNAPSHOT,
    STATVFS,
    TAKEN,
    Channel,
    Msg,
    fake_statvfs,
    over_the_cap,
    snapshot_check,
    used_pct,
    watched_unit,
)
from .recorded import (
    FIXTURES,
    MESSAGE_IDS,
    OUTBOX_BACKOFF,
    OWNER_ID,
    RUNNER,
    STRANGER_ID,
    pace,
    watch,
)
from .test_discord_client import make_client
from .test_report import OWNERS, RESTARTS, SNAPSHOT_FAILURES, UNIT_FAILURES, real_run

EST = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 8, 9, 0, tzinfo=EST)
MIN = timedelta(minutes=1)
NGINX = [watched_unit("nginx")]
FAILED = {"ActiveState": "failed", "SubState": "failed"}
NOGAMES = Today(0, None, None)


def failed_nginx():
    """The overrides a check reads on every run; a test may change them between runs."""
    return {"nginx": dict(FAILED)}


def recorded_journal(share: float = 1.15) -> dict:
    """The recorded snapshot, its journal past its cap (failure-injected)."""
    return over_the_cap(copy.deepcopy(SNAPSHOT), share)


async def confirm_nginx_down(store, injected):
    """The failed readings a minute apart that confirm the recorded unit's (injected) failure."""
    runner = Runner(
        store,
        [UnitsCheck(NGINX, RESTARTS, run=real_run(injected), **pace("units"))],
        lambda: T0,
        **RUNNER,
    )
    changes = []
    for i in range(UNIT_FAILURES):
        changes += await runner.tick(T0 + i * MIN)
    assert changes[-1] == "opened"
    return store.open_findings()[0], runner


# ---- parse and handle ---------------------------------------------------------------


def test_accept_needs_a_reason():
    assert parse("accept 3 the journal cap is on the care list") == Accept(
        3, "the journal cap is on the care list"
    )
    assert parse("Accept #12   known drift  ") == Accept(12, "known drift")
    for text in (
        "accept 3",
        "accept 3   ",
        "accept",
        "accept three because",
        "accept #x y",
        "hello",
    ):
        assert parse(text) is None


def test_the_handler_asks_for_the_missing_reason_and_stays_out_of_other_talk(store):
    usage = "To accept a finding: accept <id> <reason>. The reason is required."
    assert handle(store, "accept 3", T0) == usage
    assert handle(store, "accept", T0) == usage
    assert handle(store, "accept nope because", T0) == usage
    assert handle(store, "how is nginx?", T0) is None
    assert handle(store, "acceptable", T0) is None


async def test_the_handler_names_what_happened(store):
    found, _ = await confirm_nginx_down(store, failed_nginx())
    assert (
        handle(store, f"accept {MESSAGE_IDS[0]} not real", T0) == f"No finding #{MESSAGE_IDS[0]}."
    )
    reply = handle(store, f"accept {found.id} restarting by hand", T0 + 5 * MIN)
    assert reply == (
        f"Accepted #{found.id}: {found.title}. Reason: restarting by hand. "
        "I'll stay quiet about it unless its condition changes, not only a reading in it."
    )
    stored = store.get(found.id)
    assert (stored.status, stored.accepted_reason) == ("accepted", "restarting by hand")
    again = handle(store, f"accept {found.id} twice", T0 + 6 * MIN)
    assert again == f"Finding #{found.id} is accepted; nothing to accept."


async def test_apply_marks_the_finding_accepted(store):
    found, _ = await confirm_nginx_down(store, failed_nginx())
    apply(store, Accept(found.id, "known"), T0 + 5 * MIN)
    assert store.get(found.id).status == "accepted"
    assert store.open_findings() == []


# ---- silence ---------------------------------------------------------------------------


def change_of(changes, key):
    """The change recorded for one key in a tick."""
    return next(c.change for c in changes if c.key == key)


async def test_an_accepted_finding_is_silent_in_alerts_and_digests(store, tmp_path):
    runner = Runner(
        store,
        [snapshot_check(tmp_path / "snapshot.json", recorded_journal())],
        lambda: T0,
        **RUNNER,
    )
    for i in range(SNAPSHOT_FAILURES - 1):
        await runner.tick(T0 + i * MIN)
    assert "opened" in await runner.tick(T0 + (SNAPSHOT_FAILURES - 1) * MIN)
    journal = store.find("snapshot", "journal")
    assert journal.status == "open" and journal.title in digest_text(
        store.open_findings(),
        [],
        [],
        [],
        NOGAMES,
        None,
        now=T0,
        shadow=False,
        owners=OWNERS,
    )
    after = T0 + SNAPSHOT_FAILURES * MIN  # the next reading
    assert handle(store, f"accept {journal.id} on the care list", after).startswith("Accepted")
    later = await runner.tick_changes(after)
    assert change_of(later, "journal") == "none"  # the other problem, the exited container, goes on
    assert journal.id not in [f.id for f in store.open_findings()]
    text = digest_text(
        store.open_findings(),
        [],
        [],
        [],
        NOGAMES,
        None,
        now=T0,
        shadow=False,
        owners=OWNERS,
    )
    assert journal.title not in text and f"#{journal.id}" not in text


# ---- reopening -----------------------------------------------------------------------


async def test_an_accepted_finding_reopens_when_its_evidence_changes(store):
    injected = failed_nginx()
    found, runner = await confirm_nginx_down(store, injected)
    assert handle(store, f"accept {found.id} i am restarting it", T0 + 4 * MIN).startswith(
        "Accepted"
    )
    same = []
    for i in range(UNIT_FAILURES + 1):
        same += await runner.tick(T0 + (5 + i) * MIN)
    assert set(same) == {"none"}
    assert store.open_findings() == [] and store.get(found.id).status == "accepted"

    injected["nginx"]["Result"] = "exit-code"
    changes = []
    for i in range(UNIT_FAILURES + 1):
        changes += await runner.tick(T0 + (9 + i) * MIN)
    assert "reopened" in changes
    reopened = store.open_findings()
    assert [f.id for f in reopened] == [found.id]
    assert "Result=exit-code" in reopened[0].evidence
    text = critical_text(reopened[0], now=T0 + 12 * MIN, shadow=False, owners=OWNERS)
    assert text.endswith(f"Finding #{found.id}.")


async def test_a_new_journal_cap_it_fills_again_reopens_an_accepted_journal_finding(
    store, tmp_path
):
    """The recorded journal (at its 16M cap, injected past it), its cap failure-injected to
    twice the recorded one and its bytes to the same share of it: a new condition, so the
    acceptance lapses (growth inside the same band holds, test_an_accepted_journal_finding_
    holds_while_its_bytes_move)."""
    path = tmp_path / "snapshot.json"
    runner = Runner(store, [snapshot_check(path, recorded_journal())], lambda: T0, **RUNNER)
    for i in range(SNAPSHOT_FAILURES):
        await runner.tick(T0 + i * MIN)
    journal = store.find("snapshot", "journal")
    apply(store, Accept(journal.id, "known"), T0 + 5 * MIN)
    grown = recorded_journal()
    real_cap = grown["journal"]["cap"]
    grown["journal"]["cap"] = f"{2 * int(real_cap[:-1])}{real_cap[-1]}"
    grown["journal"]["bytes"] *= 2
    runner = Runner(store, [snapshot_check(path, grown)], lambda: T0, **RUNNER)
    changes = []
    for i in range(SNAPSHOT_FAILURES):
        changes += await runner.tick(T0 + (6 + i) * MIN)
    assert "reopened" in changes
    assert journal.id in [f.id for f in store.open_findings()]


# ---- the owner only ------------------------------------------------------------------------


async def test_only_the_owner_can_accept(store):
    found, _ = await confirm_nginx_down(store, failed_nginx())
    channel = Channel()

    async def on_command(text):
        return handle(store, text, T0 + 5 * MIN)

    client = make_client(Outbox(store, backoff=OUTBOX_BACKOFF), channel, on_command)
    first, second, third = MESSAGE_IDS[:3]
    await client.on_message(Msg(first, f"accept {found.id} sneaky", STRANGER_ID, channel=channel))
    await client.on_message(
        Msg(second, f"accept {found.id} sneaky", OWNER_ID, guild=object(), channel=channel)
    )
    assert store.get(found.id).status == "open" and channel.sent == []
    await client.on_message(Msg(third, f"accept {found.id} mine", OWNER_ID, channel=channel))
    assert store.get(found.id).status == "accepted"
    assert channel.sent == [handle_reply(found)]


def handle_reply(found):
    return (
        f"Accepted #{found.id}: {found.title}. Reason: mine. "
        "I'll stay quiet about it unless its condition changes, not only a reading in it."
    )


# ---- an accepted finding holds while only a live reading moves ----------------------------
#
# Each check's finding is accepted, then read again with its live reading moved inside the same
# band (a failure injection on the real value): it stays accepted and records no change. Then
# the band changes: it reopens.


async def test_an_accepted_disk_finding_holds_until_it_crosses_into_critical(store):
    real = STATVFS["/"]
    pct = used_pct(real)  # above warn, below crit
    warn, crit = int(pct) - 1, int(pct) + 2
    reading = {"/": {}}
    host = HostCheck(
        ["/"], warn, crit, 99, statvfs=fake_statvfs(reading), meminfo=MEMINFO, **pace("host")
    )
    runner = Runner(store, [host], lambda: T0, **RUNNER)
    interval = host.interval
    for n in range(host.confirm.failures):  # the readings that confirm it
        await runner.tick(T0 + n * interval)
    found = store.find("host", "disk:/")
    assert found is not None and found.status == "open"
    moment = T0 + host.confirm.failures * interval
    store.accept(found.id, "the disk grows with the season", moment)
    used = real["blocks"] - real["bfree"]
    written = (used + real["bavail"]) // 200  # half a percent more used: still above warn
    reading["/"] = {"bfree": real["bfree"] - written, "bavail": real["bavail"] - written}
    moved = (await host.run())[0]
    assert f"{pct:.1f} percent" not in moved.evidence  # the shown reading did move
    assert change_of(await runner.tick_changes(moment + interval), "disk:/") == "none"
    assert store.get(found.id).status == "accepted"
    over = int(crit / 100 * (used + real["bavail"])) - used + 1  # blocks to cross the crit mark
    reading["/"] = {"bfree": real["bfree"] - over, "bavail": real["bavail"] - over}
    assert change_of(await runner.tick_changes(moment + 2 * interval), "disk:/") == "reopened"


async def test_an_accepted_memory_finding_holds_while_mem_available_moves(store, tmp_path):
    """MemAvailable moving by 1 kB must not reopen it: memory has one band."""
    lines = MEMINFO.read_text().splitlines()
    values = {line.split(":")[0]: int(line.split()[1]) for line in lines}
    pct = 100 * (1 - values["MemAvailable"] / values["MemTotal"])
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO.read_text())
    host = HostCheck(
        ["/"], 99, 99, int(pct) - 1, statvfs=fake_statvfs(), meminfo=meminfo, **pace("host")
    )
    runner = Runner(store, [host], lambda: T0, **RUNNER)
    interval = host.interval
    for n in range(host.confirm.failures):
        await runner.tick(T0 + n * interval)
    found = store.find("host", "memory")
    moment = T0 + host.confirm.failures * interval
    store.accept(found.id, "the page cache holds it", moment)
    moved = values["MemAvailable"] - 1
    meminfo.write_text(
        "\n".join(
            f"MemAvailable:   {moved} kB" if line.startswith("MemAvailable:") else line
            for line in lines
        )
    )
    assert change_of(await runner.tick_changes(moment + interval), "memory") == "none"
    assert store.get(found.id).status == "accepted"


async def test_an_accepted_certificate_warning_holds_day_by_day_and_reopens_when_critical(store):
    certs = json.loads((FIXTURES / "certs.json").read_text())
    domain = next(iter(certs))
    not_after = datetime.strptime(certs[domain]["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=ZoneInfo("UTC")
    )
    rule = watch()["certs"]
    warn, crit = rule["warn_days"], rule["crit_days"]
    # inside the warning window: past the warn mark, a few days short of the critical one
    clock = [(not_after - timedelta(days=crit + 5)).astimezone(EST)]
    check = CertCheck(
        [WatchedDomain(domain, "ops")],
        warn,
        crit,
        rule["timeout_s"],
        reader=lambda d, timeout: certs[d]["notAfter"],
        clock=lambda: clock[0],
        **pace("certs"),
    )
    runner = Runner(store, [check], lambda: clock[0], **RUNNER)
    await runner.tick(clock[0])
    found = store.find("certs", f"cert:{domain}")
    store.accept(found.id, "renewal is booked", clock[0])
    clock[0] += timedelta(days=1)  # a day fewer left, still inside the warning window
    assert change_of(await runner.tick_changes(clock[0]), f"cert:{domain}") == "none"
    assert store.get(found.id).status == "accepted"
    clock[0] = (not_after - timedelta(days=crit - 3)).astimezone(EST)  # inside the critical window
    assert change_of(await runner.tick_changes(clock[0]), f"cert:{domain}") == "reopened"


async def test_an_accepted_journal_finding_holds_while_its_bytes_move(store, tmp_path):
    clock = [TAKEN + MIN]
    data = recorded_journal()
    path = tmp_path / "snapshot.json"
    check = snapshot_check(path, data, clock=lambda: clock[0])
    runner = Runner(store, [check], lambda: clock[0], **RUNNER)
    for _ in range(SNAPSHOT_FAILURES):
        await runner.tick(clock[0])
        clock[0] += MIN
    found = store.find("snapshot", "journal")
    store.accept(found.id, "the cap is on the care list", clock[0])
    data["journal"]["bytes"] -= 4096  # a vacuum freed a page: still past the cap's wall
    path.write_text(json.dumps(data))
    assert change_of(await runner.tick_changes(clock[0]), "journal") == "none"
    assert store.get(found.id).status == "accepted"


async def test_an_accepted_failed_unit_holds_while_its_restart_counter_moves(store):
    injected = failed_nginx()
    found, runner = await confirm_nginx_down(store, injected)
    after = T0 + UNIT_FAILURES * MIN  # the next reading
    store.accept(found.id, "being rebuilt", after)
    injected["nginx"]["NRestarts"] = "1"  # systemd tried once more; still failed
    changes = await runner.tick_changes(after)
    assert change_of(changes, "unit:nginx") == "none"
    assert store.get(found.id).status == "accepted"


async def test_an_accepted_stale_snapshot_holds_while_it_ages(store, tmp_path):
    """A check that cannot read: the snapshot's age is a live reading, not a new condition."""
    from .helpers import MAX_AGE

    clock = [TAKEN + MAX_AGE + MIN]
    check = snapshot_check(tmp_path / "snapshot.json", recorded_journal(), clock=lambda: clock[0])
    runner = Runner(store, [check], lambda: clock[0], **RUNNER)
    for _ in range(SNAPSHOT_FAILURES):
        await runner.tick(clock[0])
        clock[0] += MIN
    found = store.find("snapshot", "snapshot::check")
    store.accept(found.id, "the snapshot timer is being rebuilt", clock[0])
    assert change_of(await runner.tick_changes(clock[0]), "snapshot::check") == "none"
    assert store.get(found.id).status == "accepted"


# ---- an id beyond SQLite's range, and a reason too long to read back ----------------------

# SQLite's INTEGER is a signed 64-bit number: this is the largest id a finding can have.
SQLITE_MAX = 2**63 - 1


async def test_an_id_beyond_sqlites_integer_range_is_no_such_finding(store):
    """An id past SQLite's range cannot be bound to a query: it is no finding, never a crash
    (before, the owner got "I could not do that")."""
    found, _ = await confirm_nginx_down(store, failed_nginx())
    for typed in (str(SQLITE_MAX + 1), "9" * 400, "0" * 30 + str(SQLITE_MAX + 1)):
        assert handle(store, f"accept {typed} {found.title}", T0) == f"No finding #{typed}."
    assert handle(store, f"accept {SQLITE_MAX} {found.title}", T0) == f"No finding #{SQLITE_MAX}."
    leading = "0" * 30 + str(found.id)  # inside the range: the finding itself
    assert handle(store, f"accept {leading} known", T0 + 5 * MIN).startswith(
        f"Accepted #{found.id}: "
    )


async def test_a_reason_over_the_limit_gets_the_usage_reply_and_accepts_nothing(store):
    """The reason is stored and shown back: one over MAX_REASON characters is refused with the
    usage reply. The reasons are the real finding's own evidence, cut to the lengths."""
    import atlas.accept as accept

    limit = accept.MAX_REASON  # the longest reason the reply reads back
    found, _ = await confirm_nginx_down(store, failed_nginx())
    words = (found.evidence + " ") * (limit // len(found.evidence) + 2)
    over, at_limit = words[: limit + 1].strip() + "x", words[:limit].strip()
    assert len(over) > limit >= len(at_limit)
    assert handle(store, f"accept {found.id} {over}", T0 + 5 * MIN) == accept.USAGE
    assert store.get(found.id).status == "open"
    reply = handle(store, f"accept {found.id} {at_limit}", T0 + 6 * MIN)
    assert reply.startswith(f"Accepted #{found.id}: ")
    assert store.get(found.id).accepted_reason == at_limit
