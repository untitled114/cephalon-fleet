"""Disk and memory against their thresholds, from the recorded statvfs and meminfo."""

import asyncio
import threading
import time

from atlas.checks.host import HostCheck
from atlas.findings import Kind, Owner, Urgency

from .helpers import MEMINFO, STATVFS, fake_statvfs, used_pct
from .recorded import pace, watch

_HOST = watch()["host"]
MOUNTS = _HOST["mounts"]
ROOT, BOOT = MOUNTS[0], MOUNTS[1]  # "/" and "/boot" in the recordings


def meminfo_pct() -> float:
    """The recorded memory use, read from meminfo.txt's two figures."""
    figures = {}
    for line in MEMINFO.read_text().splitlines():
        key, _, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            figures[key] = int(rest.split()[0])
    return 100 * (1 - figures["MemAvailable"] / figures["MemTotal"])


def make(overrides=None, meminfo=MEMINFO, mem_warn=None, warn=None, crit=None):
    """The check on the recording with the test watch list's thresholds, unless given."""
    return HostCheck(
        MOUNTS,
        _HOST["disk_warn_pct"] if warn is None else warn,
        _HOST["disk_crit_pct"] if crit is None else crit,
        _HOST["mem_warn_pct"] if mem_warn is None else mem_warn,
        statvfs=fake_statvfs(overrides),
        meminfo=meminfo,
        **pace("host"),
    )


def by_key(observations):
    return {o.key: o for o in observations}


def clean(overrides=None):
    """The check with disk thresholds just above the recorded use of every mount."""
    above = int(max(used_pct(STATVFS[m]) for m in MOUNTS)) + 2
    return make(overrides, warn=above, crit=above + 5)


async def test_the_recorded_host_is_clean_against_thresholds_above_its_use():
    check = clean()
    seen = by_key(await check.run())
    assert set(seen) == {f"disk:{m}" for m in MOUNTS} | {"memory"}
    assert all(o.ok for o in seen.values())
    assert check.name == "host"
    assert check.interval == pace("host")["interval"]
    assert check.confirm == pace("host")["confirm"]


async def test_the_watch_lists_thresholds_read_the_recorded_root_disk_as_above_warn():
    """The root disk of the recording is fuller than the watch list's warn mark and below its
    critical mark: warning, not critical; /boot and memory are fine."""
    assert _HOST["disk_warn_pct"] <= used_pct(STATVFS[ROOT]) < _HOST["disk_crit_pct"]
    seen = by_key(await make().run())
    assert not seen[f"disk:{ROOT}"].ok
    assert seen[f"disk:{ROOT}"].urgency == Urgency.WARNING
    assert seen[f"disk:{ROOT}"].fingerprint == f"disk {ROOT} above warn"
    assert seen[f"disk:{BOOT}"].ok and seen["memory"].ok
    assert seen[f"disk:{BOOT}"].fingerprint == f"disk {BOOT} below warn"


async def test_disk_and_memory_against_their_thresholds():
    real_pct = used_pct(STATVFS[ROOT])
    warn = make(warn=int(real_pct) - 1, crit=99)
    obs = by_key(await warn.run())[f"disk:{ROOT}"]
    assert not obs.ok
    assert (obs.kind, obs.urgency, obs.owner) == (
        Kind.HEADING_FOR_A_WALL,
        Urgency.WARNING,
        Owner.BOTS,
    )
    assert obs.first_check == f"the largest directories under {ROOT}"
    assert f"{real_pct:.1f}" in obs.evidence

    crit = by_key(await make(warn=int(real_pct) - 2, crit=int(real_pct) - 1).run())[f"disk:{ROOT}"]
    assert crit.urgency == Urgency.CRITICAL
    assert crit.fingerprint == f"disk {ROOT} above crit"

    mem_pct = meminfo_pct()
    low = by_key(await make(mem_warn=int(mem_pct) - 1).run())["memory"]
    assert not low.ok
    assert low.urgency == Urgency.WARNING
    assert "MemAvailable" in low.evidence and f"{mem_pct:.1f}" in low.evidence
    assert low.fingerprint == "memory above warn"
    ok = by_key(await make(mem_warn=int(mem_pct) + 1).run())["memory"]
    assert ok.ok and ok.fingerprint == "memory below warn"


async def test_a_disk_that_fills_is_caught_by_injection():
    full = {ROOT: {"bfree": 100, "bavail": 50}}
    seen = by_key(await clean(full).run())
    assert seen[f"disk:{ROOT}"].urgency == Urgency.CRITICAL and not seen[f"disk:{ROOT}"].ok
    assert seen[f"disk:{BOOT}"].ok


async def test_an_empty_filesystem_is_not_a_division_by_zero():
    nothing = {ROOT: {"blocks": 0, "bfree": 0, "bavail": 0}}
    assert by_key(await make(nothing).run())[f"disk:{ROOT}"].ok


async def test_the_readings_are_the_bytes_used_per_mount():
    check = make()
    await check.run()
    assert check.readings == {
        f"disk:{m}": (STATVFS[m]["blocks"] - STATVFS[m]["bfree"]) * STATVFS[m]["bsize"]
        for m in MOUNTS
    }


async def test_a_hung_mount_leaves_the_event_loop_free():
    """statvfs on a mount that hangs (injected: the recording's answer, held back until the
    test lets it go) waits off the event loop: other work goes on, and the run answers once the
    mount does. On the loop, every other check would wait with it."""
    release, real = threading.Event(), fake_statvfs()

    def hung(mount):
        release.wait(5)
        return real(mount)

    above = int(max(used_pct(STATVFS[m]) for m in MOUNTS)) + 2
    check = HostCheck(MOUNTS, above, above + 5, 99, statvfs=hung, meminfo=MEMINFO, **pace("host"))
    running = asyncio.ensure_future(check.run())
    started = time.monotonic()
    await asyncio.sleep(0.05)
    stalled = time.monotonic() - started
    assert not running.done()
    release.set()
    seen = by_key(await running)
    assert stalled < 1
    assert all(o.ok for o in seen.values()) and set(check.readings) == {f"disk:{m}" for m in MOUNTS}
