"""Host: disk and memory against their thresholds.

statvfs and /proc/meminfo are read in a thread: a mount that hangs holds that thread, never the
event loop, and the runner cuts the run off at its time limit like any other.
"""

import asyncio
import os
from datetime import timedelta
from pathlib import Path

from atlas.findings import Kind, Observation, Owner, Urgency
from atlas.runner import Confirm

# The key prefix of a mount's finding and of its kept readings: "disk:<mount>".
DISK_KEY_PREFIX = "disk:"


class HostCheck:
    name = "host"
    # The production host's disk and memory: a disk at its critical mark pages, so not seeing
    # it must page too.
    watches_production = True

    def __init__(
        self,
        mounts: list[str],
        disk_warn_pct: float,
        disk_crit_pct: float,
        mem_warn_pct: float,
        statvfs=os.statvfs,
        meminfo: Path | str = "/proc/meminfo",
        *,
        interval: timedelta,
        confirm: Confirm,
    ):
        self.interval, self.confirm = interval, confirm
        self.mounts = mounts
        self.disk_warn_pct = disk_warn_pct
        self.disk_crit_pct = disk_crit_pct
        self.mem_warn_pct = mem_warn_pct
        self.statvfs = statvfs
        self.meminfo = Path(meminfo)
        # Bytes used per mount ("disk:<mount>") from the last run, kept by the runner for WEEK.
        self.readings: dict[str, float] = {}

    async def run(self) -> list[Observation]:
        observations, readings = await asyncio.to_thread(self._read)
        self.readings = readings
        return observations

    def _read(self) -> tuple[list[Observation], dict[str, float]]:
        readings: dict[str, float] = {}
        disks = [self._disk(mount, readings) for mount in self.mounts]
        return disks + [self._memory()], readings

    def _disk(self, mount: str, readings: dict[str, float]) -> Observation:
        st = self.statvfs(mount)
        used = st.f_blocks - st.f_bfree
        total = used + st.f_bavail  # as df counts it: space a non-root user can still use
        pct = 100 * used / total if total else 0.0
        critical = pct >= self.disk_crit_pct
        ok = pct < self.disk_warn_pct
        band = "below warn" if ok else "above crit" if critical else "above warn"
        readings[f"{DISK_KEY_PREFIX}{mount}"] = used * st.f_frsize
        return Observation(
            check=self.name,
            key=f"{DISK_KEY_PREFIX}{mount}",
            ok=ok,
            kind=Kind.HEADING_FOR_A_WALL,
            urgency=Urgency.CRITICAL if critical else Urgency.WARNING,
            owner=Owner.BOTS,
            title=f"disk {mount} is {pct:.0f} percent full",
            evidence=(
                f"{pct:.1f} percent used of {total * st.f_frsize} bytes; warn at "
                f"{self.disk_warn_pct}, critical at {self.disk_crit_pct}"
            ),
            affects="everything that writes to this disk",
            first_check=f"the largest directories under {mount}",
            fingerprint=f"disk {mount} {band}",
        )

    def _memory(self) -> Observation:
        values = {}
        for line in self.meminfo.read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                values[key] = int(rest.split()[0])
        pct = 100 * (1 - values["MemAvailable"] / values["MemTotal"])
        ok = pct < self.mem_warn_pct
        return Observation(
            check=self.name,
            key="memory",
            ok=ok,
            kind=Kind.HEADING_FOR_A_WALL,
            urgency=Urgency.WARNING,
            owner=Owner.BOTS,
            title=f"memory is {pct:.0f} percent used",
            evidence=(
                f"{pct:.1f} percent used by MemAvailable {values['MemAvailable']} kB against "
                f"MemTotal {values['MemTotal']} kB; warn at {self.mem_warn_pct}"
            ),
            affects="every service on the host",
            first_check="the processes using the most memory (ps aux --sort=-rss)",
            fingerprint="memory below warn" if ok else "memory above warn",
        )
