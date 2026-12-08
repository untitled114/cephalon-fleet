"""The root snapshot: the containers and the journal, and any further section it is given.

Only root can see these, so a root timer writes them to a file and this check reads it. Each
section gives its own observations: this check judges the containers ("docker") and the journal
itself, and reads any other section it is built with (Section) between the two. A section that
failed or is missing is itself a finding, never a clean bill, and a stale file (older than the
watch list's max age, or dated in the future) fails the check.

A container that keeps going down can read running at most readings, so each reading of it is
kept for the watch list's flapping window. Down in at least its share of them, in two or more
separate spells, it reads down on its own finding ("keeps going down", as a unit restarting
repeatedly does) until a whole window has passed with no down reading: one outage, one finding,
one DM. One spell, however long, is the plain down it always was. Until the check's readings
span a window (after every start) a running reading cannot say the container is clean, so its
key is unknown then.
"""

import asyncio
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from atlas.findings import Kind, Observation, Owner, Urgency
from atlas.runner import CheckFailed, Confirm

EASTERN = ZoneInfo("America/New_York")
_UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
# A flapping container's condition: an accepted one holds while its readings alternate.
FLAPPING = "keeps going down"


@dataclass(frozen=True)
class WatchedContainer:
    name: str
    owner: str  # a label of the watch list's owners
    production: bool


@dataclass(frozen=True)
class Flapping:
    """A container down in at least `share` of its readings within `within` (the window ending
    now), in two or more separate spells, keeps going down (from the watch list)."""

    share: Fraction
    within: timedelta


@dataclass(frozen=True)
class Section:
    """One section of the snapshot file and what judges it. `observe` reads the section (a
    mapping, its "ok" true) into observations, or raises KeyError, TypeError or ValueError when
    it cannot; their keys start with one of `prefixes`, which nothing clears unseen while the
    section is not good. With no `observe` the section is collected, not judged: it gives only
    its own "could not be read" reading. `unseen` names the keys a good section still could not
    see: nothing clears under them either."""

    name: str
    prefixes: tuple[str, ...] = ()
    observe: Callable[[dict], list[Observation]] | None = None
    unseen: Callable[[dict], set[str]] | None = None


def _bytes(cap: str) -> int:
    found = re.fullmatch(r"([\d.]+)([BKMGT]?)", cap.strip())
    if not found:
        raise ValueError(f"unrecognised journal cap: {cap}")
    return int(float(found.group(1)) * _UNITS[found.group(2) or "B"])


class SnapshotCheck:
    name = "snapshot"
    absence_means_ok = True  # its keys list what exists now; a watched container is explicit
    # The production containers and what else it reads: a blind snapshot pages.
    watches_production = True

    def __init__(
        self,
        path: Path | str,
        max_age: timedelta,
        containers: list[WatchedContainer],
        journal_over_cap_pct: float,
        clock=lambda: datetime.now(EASTERN),
        flapping: Flapping | None = None,
        *,
        sections: Sequence[Section] = (),
        interval: timedelta,
        confirm: Confirm,
    ):
        """`flapping` None judges no flapping (the watch list always gives the rule). `sections`:
        the further sections this check reads, in order, after the containers and before the
        journal."""
        self.interval, self.confirm = interval, confirm
        self.path = Path(path)
        self.max_age = max_age
        self.containers = containers
        self.sections = [
            Section("docker", ("container:",), self._docker),
            *sections,
            Section("journal", ("journal",), self._journal),
        ]
        self.journal_over_cap_pct = journal_over_cap_pct
        self.unknown_prefixes: set[str] = set()
        self.clock = clock
        self.flapping = flapping
        # Per container: its readings (when, running well) inside the flapping window, and
        # since when this check has read it (a share needs a whole window of readings); the
        # containers that keep going down (until a window passes with no down reading).
        self._readings: dict[str, list[tuple[datetime, bool]]] = {}
        self._first_read: dict[str, datetime] = {}
        self._flapping: set[str] = set()

    @staticmethod
    def container_key(name: str) -> str:
        """The finding key of one watched container."""
        return f"container:{name}"

    def _obs(
        self, key, ok, kind, urgency, owner, title, evidence, affects, first_check, fingerprint=""
    ):
        return Observation(
            self.name,
            key,
            ok,
            kind,
            urgency,
            owner,
            title,
            evidence,
            affects,
            first_check,
            fingerprint=fingerprint,
        )

    async def _load(self, now: datetime) -> dict:
        """The snapshot file, read in a thread: a mount that hangs holds that thread, never the
        event loop, and the runner cuts the run off at its time limit like any other."""
        try:
            data = json.loads(await asyncio.to_thread(self.path.read_text))
            taken = datetime.fromisoformat(data["taken_at"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CheckFailed(f"the snapshot file {self.path}") from exc
        age = now - taken
        stale = f"the snapshot file {self.path} (stale)"
        if age > self.max_age:
            raise CheckFailed(f"the snapshot file {self.path} (stale: taken {age} ago)", stale)
        if age < timedelta(0):  # a file dated later than now says nothing about now
            raise CheckFailed(
                f"the snapshot file {self.path} (stale: dated {-age} in the future)", stale
            )
        return data

    async def run(self) -> list[Observation]:
        self._now = self.clock()
        data = await self._load(self._now)
        out: list[Observation] = []
        self.unknown_prefixes = set()
        for reader in self.sections:
            name = reader.name
            section = data.get(name)
            good = isinstance(section, dict) and section.get("ok") is True
            if good and reader.observe is not None:
                try:
                    out += reader.observe(section)
                    if reader.unseen is not None:
                        self.unknown_prefixes.update(reader.unseen(section))
                except (KeyError, TypeError, ValueError) as exc:
                    good, section = False, {"error": f"{name}: unreadable ({type(exc).__name__})"}
            if not good:
                self.unknown_prefixes.update(reader.prefixes)
            out.append(self._section_obs(name, good, section))
        return out

    def _section_obs(self, name: str, good: bool, section) -> Observation:
        error = "section missing from the snapshot"
        if isinstance(section, dict):
            error = str(section.get("error", "reported not ok"))
        return self._obs(
            f"section:{name}",
            good,
            Kind.DOWN,
            Urgency.WARNING,
            Owner.BOTS,
            f"snapshot section {name} could not be read",
            "ok" if good else error,
            "the checks that read this section",
            "read the log of the job that writes the snapshot file",
        )

    def _docker(self, section: dict) -> list[Observation]:
        seen = {c["name"]: c for c in section["containers"]}
        out = []
        for watched in self.containers:
            found = seen.get(watched.name)
            if found is None:
                ok, evidence = False, f"{watched.name} is not listed by docker ps -a"
            else:
                ok = found["state"] == "running" and found["health"] != "unhealthy"
                evidence = f"state={found['state']} health={found['health']}"
            out.append(
                self._obs(
                    self.container_key(watched.name),
                    ok,
                    Kind.DOWN,
                    Urgency.CRITICAL if watched.production else Urgency.WARNING,
                    watched.owner,
                    f"container {watched.name} is not running well",
                    evidence,
                    "production" if watched.production else f"what {watched.name} serves",
                    f"docker logs {watched.name}",
                )
            )
        if self.flapping is None:
            return out
        # Only once the whole section read: one reading each, then each container's verdict.
        flapped = [
            self._flap(w, obs, self._now) for w, obs in zip(self.containers, out, strict=True)
        ]
        return [obs for obs in flapped if obs is not None]

    def _flap(
        self, watched: WatchedContainer, obs: Observation, now: datetime
    ) -> Observation | None:
        """The container's reading `obs` with its window (now - within, now] behind it: down
        when it keeps going down (down in at least the share of the window's readings, in two or
        more spells) until a window passes with no down reading; else `obs` as it is. None for a
        running reading while this check's readings do not span a window yet: it may be
        flapping, so its key is unknown (never clean) then."""
        rule, name = self.flapping, watched.name
        instant = now.astimezone(timezone.utc)  # windows in instants: a clock change moves none
        kept = [(t, up) for t, up in self._readings.get(name, []) if t > instant - rule.within]
        kept.append((instant, obs.ok))
        self._readings[name] = kept
        if instant - self._first_read.setdefault(name, instant) < rule.within:
            if obs.ok:
                self.unknown_prefixes.add(obs.key)
                return None
            return obs
        downs = sum(1 for _, up in kept if not up)
        spells = sum(1 for n, (_, up) in enumerate(kept) if not up and (n == 0 or kept[n - 1][1]))
        if spells >= 2 and Fraction(downs, len(kept)) >= rule.share:
            self._flapping.add(name)
        elif downs == 0:
            self._flapping.discard(name)
        if name not in self._flapping:
            return obs
        return replace(
            obs,
            ok=False,
            title=f"container {name} {FLAPPING}",
            evidence=f"{obs.evidence}; down in {downs} of {len(kept)} readings within "
            f"{rule.within}, in {spells} separate spell{'' if spells == 1 else 's'}",
            fingerprint=FLAPPING,
        )

    def _journal(self, section: dict) -> list[Observation]:
        cap = section["cap"]
        used = section["bytes"]
        if cap is None:
            ok, evidence = True, f"{used} bytes used, no SystemMaxUse set"
            band = "no cap"
        else:
            limit = _bytes(cap)
            # journald holds itself at its cap by design: only usage past it is a finding.
            ok = used < self.journal_over_cap_pct / 100 * limit
            evidence = f"{used} bytes used of cap {cap} ({100 * used / limit:.0f} percent)"
            side = "below" if ok else "at or above"
            band = f"{side} {self.journal_over_cap_pct} percent of its cap {cap}"
        return [
            self._obs(
                "journal",
                ok,
                Kind.HEADING_FOR_A_WALL,
                Urgency.WARNING,
                Owner.BOTS,
                "the journal is past its size cap (rotation is not keeping up)",
                evidence,
                "log history, and the services that log heavily",
                "journalctl --disk-usage",
                fingerprint=f"journal {band}",
            )
        ]
