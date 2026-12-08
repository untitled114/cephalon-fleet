"""Units: is each watched systemd unit in the state it should be in, and not crash-looping?

A unit that systemd restarts over and over can read "active" at every reading. So the check
also follows each unit's restart counter (NRestarts): a rise of the watch list's count or more
within its window is the unit down ("restarting repeatedly"), on the unit's own finding.
"""

import asyncio
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from atlas.findings import Kind, Observation, Urgency
from atlas.runner import CheckFailed, Confirm

NY = ZoneInfo("America/New_York")

SYSTEMCTL_TIMEOUT = 20  # seconds; a hung systemctl must fail the check, not stall it
PROPERTIES = [
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "NRestarts",
    "ActiveEnterTimestamp",
    "ExecMainStatus",
    "UnitFileState",
]
# What a unit's condition is, for an accepted finding: its state, without the live counters
# (NRestarts, when it last entered active) that move while the condition stays.
CONDITION = ["LoadState", "ActiveState", "SubState", "Result", "ExecMainStatus", "UnitFileState"]


@dataclass(frozen=True)
class Restarts:
    """A unit restarted `count` times or more within `within` is down (from the watch list)."""

    count: int
    within: timedelta


@dataclass(frozen=True)
class WatchedUnit:
    name: str
    owner: str  # a label of the watch list's owners
    expect_active: bool  # False: the unit may be inactive on purpose, so inactive is ok too
    production: bool


def parse_show(text: str) -> dict[str, str]:
    """`systemctl show` output: one Key=Value per line, split on the first '='."""
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


class UnitsCheck:
    name = "units"

    def __init__(
        self,
        units: list[WatchedUnit],
        restarts: Restarts,
        run=subprocess.run,
        clock: Callable[[], datetime] | None = None,
        *,
        interval: timedelta,
        confirm: Confirm,
    ):
        self.interval, self.confirm = interval, confirm
        if restarts.within < self.confirm.within:
            raise ValueError(
                f"a restart window of {restarts.within} is shorter than the units check's "
                f"confirm window ({self.confirm.within}): a crash loop could never confirm"
            )
        self.units = units
        self.watches_production = any(unit.production for unit in units)
        self.restarts = restarts
        self.run_command = run
        self.clock = clock or (lambda: datetime.now(NY))
        # Per unit: (when, NRestarts) readings inside the restart window, oldest first.
        self._counts: dict[str, list[tuple[datetime, int]]] = {}

    @staticmethod
    def key_for(unit: str) -> str:
        """The finding key of one watched unit."""
        return f"unit:{unit}"

    async def run(self) -> list[Observation]:
        now = self.clock()
        return [await self._one(unit, now) for unit in self.units]

    def _rise(self, unit: str, value: str, now: datetime) -> int | None:
        """How far the unit's restart counter rose within the window, or None for a unit with
        no counter (a timer). A counter that falls (a manual restart resets it) starts over.
        The window is counted in instants, so the nights the clocks change move nothing."""
        if not value.isdigit():
            return None
        count = int(value)
        instant = now.astimezone(timezone.utc)
        within = self.restarts.within
        seen = [(t, n) for t, n in self._counts.get(unit, []) if t >= instant - within]
        if seen and count < seen[-1][1]:
            seen = []
        seen.append((instant, count))
        self._counts[unit] = seen
        return count - seen[0][1]

    async def _one(self, unit: WatchedUnit, now: datetime) -> Observation:
        argv = ["systemctl", "show", unit.name]
        for prop in PROPERTIES:
            argv += ["-p", prop]
        try:
            done = await asyncio.to_thread(
                self.run_command, argv, capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT
            )
        except subprocess.TimeoutExpired as exc:
            raise CheckFailed(f"systemctl show {unit.name} (timed out)") from exc
        if done.returncode != 0:
            raise CheckFailed(f"systemctl show {unit.name}")
        state = parse_show(done.stdout)
        load, active = state.get("LoadState", ""), state.get("ActiveState", "")
        if unit.expect_active:
            in_state = load != "not-found" and active == "active"
        else:
            in_state = active in ("inactive", "active") or load == "not-found"
        rise = self._rise(unit.name, state.get("NRestarts", ""), now)
        looping = rise is not None and rise >= self.restarts.count
        evidence = (
            f"LoadState={load} ActiveState={active} SubState={state.get('SubState', '')} "
            f"Result={state.get('Result', '')} NRestarts={state.get('NRestarts', '')} "
            f"ExecMainStatus={state.get('ExecMainStatus', '')} "
            f"UnitFileState={state.get('UnitFileState', '')} "
            f"ActiveEnterTimestamp={state.get('ActiveEnterTimestamp', '')}"
        )
        condition = " ".join(f"{name}={state.get(name, '')}" for name in CONDITION)
        title = f"unit {unit.name} is {active or 'unknown'}"
        if looping:
            # A loop alternates its phases (active, activating, auto-restart, exit codes): while
            # it loops, the loop alone is the condition, so an accepted one holds.
            condition = "restarting repeatedly"
            evidence += f"; NRestarts rose by {rise} within {self.restarts.within}"
            if in_state:
                title = f"unit {unit.name} is restarting repeatedly"
        return Observation(
            check=self.name,
            key=self.key_for(unit.name),
            ok=in_state and not looping,
            kind=Kind.DOWN,
            urgency=Urgency.CRITICAL if unit.production else Urgency.WARNING,
            owner=unit.owner,
            title=title,
            evidence=evidence,
            affects="production" if unit.production else f"what {unit.name} serves",
            first_check=f"journalctl -u {unit.name} -n 50",
            fingerprint=condition,
        )
