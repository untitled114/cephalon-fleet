"""Atlas's settings: four values from the environment, and the watch list (YAML).

The environment gives the Discord token, the owner's Discord id and the database login
(ATLAS_DISCORD_TOKEN, ATLAS_OWNER_ID, ATLAS_DB_USER, ATLAS_DB_PASSWORD), shadow mode
(ATLAS_SHADOW: on unless exactly "0", "off" or "false"), and where the watch list and Atlas's
own state live (ATLAS_WATCH, ATLAS_STATE). The watch list holds everything Atlas watches, every
threshold, how often each check runs and how many failures confirm a problem (`checks`), and
Atlas's own pace (`timing`); atlas/watch.example.yaml shows its shape. A check is built only
when the watch list has its section (KINDS, and the add-on's); the add-on can require some.
Values the watch list leaves out come from the add-on (ADD_ON) when it is installed: see its
DEFAULTS. Every problem is reported at once, and each names its variable or field, never its
value.
"""

import copy
import importlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import time, timedelta
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from urllib.parse import urlsplit

import yaml

from atlas import checks
from atlas.checks.snapshot import Flapping, Section, SnapshotCheck, WatchedContainer
from atlas.checks.units import Restarts, UnitsCheck, WatchedUnit
from atlas.checks.web import WatchedDomain, WatchedURL
from atlas.findings import Owner
from atlas.report import WEEK
from atlas.runner import Confirm

# Where ATLAS_WATCH left unset reads, unless the add-on names its own (default_watch).
DEFAULT_WATCH = Path("/etc/atlas/watch.yaml")
# Where ATLAS_STATE left unset keeps Atlas's state, unless the add-on names its own (default_state).
DEFAULT_STATE = Path("/srv/atlas")
REQUIRED = ("ATLAS_DISCORD_TOKEN", "ATLAS_OWNER_ID", "ATLAS_DB_USER", "ATLAS_DB_PASSWORD")
SHADOW_OFF = ("0", "off", "false")
_HHMM = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
ADD_ON = "atlas.addon"
# Sections of settings: one the watch list leaves out is the add-on's whole. A field the watch
# list leaves out of any section it has is the add-on's, when the add-on names it.
SETTINGS = ("checks", "timing", "owners")
# An owner label: a lowercase word. The owner himself is one built in, whatever the watch list.
_LABEL = re.compile(r"[a-z][a-z0-9_]*")
BUILT_IN_OWNERS = {Owner.OWNER: "you"}
_DIGITS = re.compile(r"[0-9]+")
_MISSING = object()
_TIMESTAMP = "tag:yaml.org,2002:timestamp"


class _Loader(yaml.SafeLoader):
    """SafeLoader without the implicit timestamp: a date stays text, so the field's own check
    reads it and names the field (PyYAML would raise on 2026-02-30 with no field named)."""


_Loader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != _TIMESTAMP]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


class ConfigError(Exception):
    """Every problem found, each naming its variable or field, never a value."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class CheckPace:
    """How often a check runs, and how many failed readings within how long confirm one."""

    interval: timedelta
    confirm: Confirm

    def as_kwargs(self) -> dict:
        return {"interval": self.interval, "confirm": self.confirm}


@dataclass(frozen=True)
class Timing:
    """Atlas's own pace: the tick, a run's cut-off, the confirm of a fact check's own read
    failures, the outbox's sends and backoff, the supervisor's restarts, FLEET's staleness."""

    tick: timedelta
    cut_off: timedelta
    fact_read: Confirm
    send_every: timedelta
    restart_backoff: tuple[timedelta, ...]
    crash_window: timedelta
    crashes_to_report: int
    outbox_backoff: tuple[timedelta, ...]
    fleet_stale_intervals: int


@dataclass(frozen=True)
class DigestWatch:
    at: time  # Eastern
    safe_window: timedelta  # before the first tip


@dataclass(frozen=True)
class UnitsWatch:
    units: list[WatchedUnit]
    restarts: Restarts


@dataclass(frozen=True)
class SnapshotWatch:
    path: Path
    max_age: timedelta
    journal_over_cap_pct: float
    containers: list[WatchedContainer]
    flapping: Flapping
    sections: list[Section]  # the add-on's, read from its fields of the snapshot section


@dataclass(frozen=True)
class HostWatch:
    mounts: list[str]
    disk_warn_pct: float
    disk_crit_pct: float
    mem_warn_pct: float


@dataclass(frozen=True)
class CertWatch:
    domains: list[WatchedDomain]
    warn_days: int
    crit_days: int
    timeout_s: float


@dataclass(frozen=True)
class EspnWatch:
    season_url: str  # with {year} and {kind}
    scoreboard_url: str
    timeout_s: float


@dataclass(frozen=True)
class RetentionWatch:
    days: int  # observations and readings older than this are pruned each day


@dataclass(frozen=True)
class Kind:
    """A kind of check: its name (its findings' check, and its entry under `checks`), the
    watch-list section whose presence builds it, how its sections are read and how it is built,
    and its place among the checks (the lowest rank first).

    read(root, paces): reads the kind's sections from the watch list's root, recording every
    problem, and returns what it read. build(settings, watched, clock, extras): the check, from
    what was read; `extras` are the readers a test or a caller hands build_checks."""

    name: str
    section: str
    read: Callable
    build: Callable
    rank: int


@dataclass(frozen=True)
class Watch:
    digest: DigestWatch
    espn: EspnWatch
    retention: RetentionWatch
    owners: dict[str, str]  # label -> display name, the owner himself included
    checks: dict[str, CheckPace]  # by check name, for each check the watch list configures
    timing: Timing
    kinds: tuple[Kind, ...]  # the kinds the watch list configures, in rank order
    configured: dict[str, object]  # by check name: what its kind read

    @property
    def units(self) -> list[WatchedUnit]:
        """The watched units (none when the units check is not configured)."""
        watched = self.configured.get(UnitsCheck.name)
        return watched.units if watched is not None else []

    @property
    def containers(self) -> list[WatchedContainer]:
        """The watched containers (none when the snapshot check is not configured)."""
        watched = self.configured.get(SnapshotCheck.name)
        return watched.containers if watched is not None else []


class _Fields:
    """One mapping of the watch list. A getter that finds a problem records it under the
    field's path and returns None; a section that is itself missing reports nothing more."""

    def __init__(
        self,
        data: object,
        where: str,
        problems: list[str],
        quiet: bool = False,
        labels: tuple[str, ...] = (),
    ):
        """`labels`: the owner labels an owner field may name (the watch list's owners)."""
        self.where, self.problems, self.quiet, self.labels = where, problems, quiet, labels
        self.is_mapping = isinstance(data, dict)
        self.data = data if isinstance(data, dict) else {}
        self.seen: set[str] = set()

    def path(self, name: str) -> str:
        return f"{self.where}.{name}" if self.where else name

    def problem(self, name: str, why: str) -> None:
        if not self.quiet:
            self.problems.append(f"watch list: {self.path(name)} {why}")

    def raw(self, name: str) -> object:
        self.seen.add(name)
        if name not in self.data:
            self.problem(name, "is missing")
            return _MISSING
        return self.data[name]

    def done(self) -> None:
        for name in self.data:
            if name not in self.seen:
                self.problem(str(name), "is not a known field")

    def check(self, name: str, value: object, ok: bool, why: str) -> object:
        """`value` when it is there and `ok`, else None (a missing value is already named)."""
        if value is _MISSING:
            return None
        if not ok:
            self.problem(name, why)
            return None
        return value

    # scalars --------------------------------------------------------------------------

    def text(self, name: str) -> str | None:
        value = self.raw(name)
        return self.check(name, value, isinstance(value, str) and value != "", "must be text")

    def boolean(self, name: str) -> bool | None:
        value = self.raw(name)
        return self.check(name, value, isinstance(value, bool), "must be true or false")

    def number(self, name: str) -> float | None:
        value = self.raw(name)
        return self.check(name, value, _is_number(value) and value > 0, "must be a positive number")

    def whole(self, name: str) -> int | None:
        value = self.raw(name)
        good = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        return self.check(name, value, good, "must be a whole number")

    def counting(self, name: str) -> int | None:
        """A whole number of 1 or more."""
        value = self.raw(name)
        good = isinstance(value, int) and not isinstance(value, bool) and value >= 1
        return self.check(name, value, good, "must be a whole number of 1 or more")

    def percent(self, name: str) -> float | None:
        value = self.raw(name)
        good = _is_number(value) and 0 <= value <= 100
        return self.check(name, value, good, "must be a percentage from 0 to 100")

    def above_cap(self, name: str) -> float | None:
        """A share of a cap that counts as past it: a number above 100."""
        value = self.raw(name)
        good = _is_number(value) and value > 100
        return self.check(name, value, good, "must be a number above 100")

    def status(self, name: str) -> int | None:
        value = self.raw(name)
        good = isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599
        return self.check(name, value, good, "must be an HTTP status")

    def minutes(self, name: str) -> timedelta | None:
        value = self.number(name)
        return None if value is None else timedelta(minutes=value)

    def seconds(self, name: str) -> timedelta | None:
        value = self.number(name)
        return None if value is None else timedelta(seconds=value)

    def window(self, name: str) -> timedelta | None:
        """Minutes, 0 allowed (a window of 0 is a fact's: the first failure confirms it)."""
        value = self.raw(name)
        good = _is_number(value) and value >= 0
        value = self.check(name, value, good, "must be a number of 0 or more")
        return None if value is None else timedelta(minutes=value)

    def seconds_list(self, name: str) -> tuple[timedelta, ...] | None:
        """A list of one or more positive numbers of seconds."""
        value = self.raw(name)
        good = isinstance(value, list) and value and all(_is_number(v) and v > 0 for v in value)
        value = self.check(name, value, good, "must be a list of one or more positive numbers")
        return None if value is None else tuple(timedelta(seconds=v) for v in value)

    def hhmm(self, name: str) -> time | None:
        value = self.raw(name)
        found = _HHMM.fullmatch(value) if isinstance(value, str) else None
        good = self.check(name, value, found is not None, "must be a quoted HH:MM time")
        return None if good is None else time(int(found.group(1)), int(found.group(2)))

    def owner(self, name: str) -> str | None:
        """One of the owner labels."""
        value = self.raw(name)
        good = isinstance(value, str) and value in self.labels
        return self.check(name, value, good, f"must be one of: {', '.join(self.labels)}")

    def url(self, name: str) -> str | None:
        value = self.raw(name)
        return self.check(name, value, _is_url(value), "must be an http(s) URL")

    def absolute(self, name: str) -> Path | None:
        value = self.raw(name)
        good = isinstance(value, str) and value.startswith("/")
        value = self.check(name, value, good, "must be an absolute path")
        return None if value is None else Path(value)

    def mapping_or_null(self, name: str) -> dict | None:
        value = self.raw(name)
        good = value is None or (isinstance(value, dict) and all(isinstance(k, str) for k in value))
        return self.check(name, value, good, "must be a mapping or null")

    # structure ------------------------------------------------------------------------

    def section(self, name: str) -> "_Fields":
        value = self.raw(name)
        if value is _MISSING:
            return _Fields({}, self.path(name), self.problems, True, self.labels)
        if not isinstance(value, dict):
            self.problem(name, "must be a mapping")
            return _Fields({}, self.path(name), self.problems, True, self.labels)
        return _Fields(value, self.path(name), self.problems, self.quiet, self.labels)

    def items(self, name: str) -> list["_Fields"]:
        return [
            _Fields(item, f"{self.path(name)}[{n}]", self.problems, self.quiet, self.labels)
            for n, item in self._list(name)
        ]

    def paths(self, name: str) -> list[Path]:
        """A list of absolute paths."""
        found = []
        for n, item in self._list(name):
            if isinstance(item, str) and item.startswith("/"):
                found.append(Path(item))
            elif not self.quiet:
                self.problems.append(f"watch list: {self.path(name)}[{n}] must be an absolute path")
        return found

    def _list(self, name: str) -> list[tuple[int, object]]:
        value = self.raw(name)
        if value is _MISSING:
            return []
        if not isinstance(value, list):
            self.problem(name, "must be a list")
            return []
        return list(enumerate(value))


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_url(value: object) -> bool:
    """An http(s) URL with a host and, when it names a port, a port number from 1 to 65535
    (a typo there would otherwise fail its check on every run)."""
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and port != 0


def _each(fields: list[_Fields], build) -> list:
    """Build one entry per item; an item that is not a mapping is named once."""
    out = []
    for item in fields:
        if not item.is_mapping:
            if not item.quiet:
                item.problems.append(f"watch list: {item.where} must be a mapping")
            continue
        out.append(build(item))
        item.done()
    return out


def _unique(where: str, suffix: str, values: list, problems: list[str]) -> None:
    """Two entries with one name would share one finding key and flap against each other."""
    first: dict = {}
    for n, value in enumerate(values):
        if value is None:
            continue
        if value in first:
            problems.append(
                f"watch list: {where}[{n}]{suffix} repeats {where}[{first[value]}]{suffix}"
            )
        else:
            first[value] = n


def _not_above(f: _Fields, low: str, low_value, high: str, high_value) -> None:
    if low_value is not None and high_value is not None and low_value > high_value:
        f.problem(low, f"must not exceed {f.path(high)}")


def _digest(root: _Fields) -> DigestWatch:
    f = root.section("digest")
    watch = DigestWatch(f.hhmm("at"), f.minutes("safe_window_before_tip_min"))
    f.done()
    return watch


def _units(root: _Fields, paces: dict[str, CheckPace]) -> UnitsWatch:
    units = _each(
        root.items("units"),
        lambda u: WatchedUnit(
            u.text("name"), u.owner("owner"), u.boolean("expect_active"), u.boolean("production")
        ),
    )
    _unique("units", ".name", [u.name for u in units], root.problems)
    return UnitsWatch(units, _unit_restarts(root, paces))


def _confirm_within(checks: dict[str, CheckPace], name: str) -> timedelta | None:
    pace = checks.get(name)
    return None if pace is None else pace.confirm.within


def _unit_restarts(root: _Fields, checks: dict[str, CheckPace]) -> Restarts:
    f = root.section("unit_restarts")
    rule = Restarts(f.counting("count"), f.minutes("within_min"))
    least = _confirm_within(checks, UnitsCheck.name)
    if rule.within is not None and least is not None and rule.within < least:
        f.problem(
            "within_min",
            "must be at least the units check's confirm window (checks.units.within_min)",
        )
    f.done()
    return rule


def _share(value: object) -> Fraction | None:
    """A share above 0 and at most 1, written as a fraction ("1/3") or a decimal (0.4)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        share = Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError):
        return None
    return share if 0 < share <= 1 else None


def _container_flapping(root: _Fields, checks: dict[str, CheckPace]) -> Flapping:
    f = root.section("container_flapping")
    raw = f.raw("down_share")
    share = _share(raw)
    why = 'must be a share above 0 and at most 1 (a fraction such as "1/3", or a decimal)'
    if f.check("down_share", raw, share is not None, why) is None:
        share = None  # missing (named already) or refused just now
    within = f.minutes("within_min")
    least = _confirm_within(checks, SnapshotCheck.name)
    if within is not None and least is not None and within < least:
        f.problem(
            "within_min",
            "must be at least the snapshot check's confirm window (checks.snapshot.within_min)",
        )
    f.done()
    return Flapping(share, within)


def _snapshot(root: _Fields, paces: dict[str, CheckPace]) -> SnapshotWatch:
    """The snapshot section, and its companion container_flapping. The add-on's readers
    (SNAPSHOT_SECTIONS) read their own fields of the section into the sections they add."""
    f = root.section("snapshot")
    containers = _each(
        f.items("containers"),
        lambda c: WatchedContainer(c.text("name"), c.owner("owner"), c.boolean("production")),
    )
    _unique("snapshot.containers", ".name", [c.name for c in containers], root.problems)
    watch = SnapshotWatch(
        path=f.absolute("path"),
        max_age=f.minutes("max_age_min"),
        journal_over_cap_pct=f.above_cap("journal_over_cap_pct"),
        containers=containers,
        flapping=_container_flapping(root, paces),
        sections=[section for read in _snapshot_readers() for section in read(f)],
    )
    f.done()
    return watch


def _host(root: _Fields, paces: dict[str, CheckPace]) -> HostWatch:
    f = root.section("host")
    watch = HostWatch(
        mounts=[str(p) for p in f.paths("mounts")],
        disk_warn_pct=f.percent("disk_warn_pct"),
        disk_crit_pct=f.percent("disk_crit_pct"),
        mem_warn_pct=f.percent("mem_warn_pct"),
    )
    _not_above(f, "disk_warn_pct", watch.disk_warn_pct, "disk_crit_pct", watch.disk_crit_pct)
    f.done()
    return watch


def _urls(root: _Fields, paces: dict[str, CheckPace]) -> list[WatchedURL]:
    urls = _each(
        root.items("urls"),
        lambda u: WatchedURL(
            name=u.text("name"),
            url=u.url("url"),
            owner=u.owner("owner"),
            production=u.boolean("production"),
            expect_status=u.status("expect_status"),
            expect_json=u.mapping_or_null("expect_json"),
            timeout_s=u.number("timeout_s"),
        ),
    )
    _unique("urls", ".name", [u.name for u in urls], root.problems)
    return urls


def _certs(root: _Fields, paces: dict[str, CheckPace]) -> CertWatch:
    f = root.section("certs")
    watch = CertWatch(
        domains=_each(
            f.items("domains"),
            lambda d: WatchedDomain(d.text("domain"), d.owner("owner"), d.boolean("production")),
        ),
        warn_days=f.whole("warn_days"),
        crit_days=f.whole("crit_days"),
        timeout_s=f.number("timeout_s"),
    )
    _not_above(f, "crit_days", watch.crit_days, "warn_days", watch.warn_days)
    _unique("certs.domains", ".domain", [d.domain for d in watch.domains], root.problems)
    f.done()
    return watch


def _espn(root: _Fields) -> EspnWatch:
    f = root.section("espn")
    watch = EspnWatch(f.url("season_url"), f.url("scoreboard_url"), f.number("timeout_s"))
    if watch.season_url is not None and not all(
        part in watch.season_url for part in ("{year}", "{kind}")
    ):
        f.problem("season_url", "must name {year} and {kind}")
    f.done()
    return watch


def _retention(root: _Fields) -> RetentionWatch:
    """How long Atlas keeps his observations and readings: never shorter than the digest's
    WEEK, which reads a week of them."""
    f = root.section("retention")
    value = f.raw("days")
    least = WEEK.days
    good = isinstance(value, int) and not isinstance(value, bool) and value >= least
    days = f.check(
        "days",
        value,
        good,
        f"must be a whole number of at least {least} (the digest's WEEK reads a week)",
    )
    f.done()
    return RetentionWatch(days)


def _deploys(root: _Fields, paces: dict[str, CheckPace]) -> list[Path]:
    f = root.section("deploys")
    trees = f.paths("trees")
    _unique("deploys.trees", "", trees, root.problems)
    f.done()
    return trees


# The checks every Atlas has. An add-on (ADD_ON) may add its own (its KINDS).
KINDS = (
    Kind(UnitsCheck.name, "units", _units, checks.build_units, 10),
    Kind(SnapshotCheck.name, "snapshot", _snapshot, checks.build_snapshot, 20),
    Kind("host", "host", _host, checks.build_host, 30),
    Kind("web", "urls", _urls, checks.build_web, 40),
    Kind("certs", "certs", _certs, checks.build_certs, 60),
    Kind("deploys", "deploys", _deploys, checks.build_deploys, 100),
)


def kinds() -> list[Kind]:
    """Every kind of check Atlas knows, its own and the add-on's, in rank order."""
    return sorted([*KINDS, *getattr(add_on(), "KINDS", ())], key=lambda kind: kind.rank)


def _snapshot_readers() -> list[Callable]:
    """The add-on's readers of further snapshot sections (its SNAPSHOT_SECTIONS): each reads its
    fields of the snapshot section and returns the sections it adds."""
    return list(getattr(add_on(), "SNAPSHOT_SECTIONS", ()))


def _owners(root: _Fields) -> dict[str, str]:
    """The owners: each label with its display name, the owner himself last (built in, though
    the watch list may give him another display name)."""
    f = root.section("owners")
    found: dict[str, str] = {}
    for label in f.data:
        if not isinstance(label, str) or not _LABEL.fullmatch(label):
            f.seen.add(label)
            f.problem(str(label), "must be a label (a lowercase word)")
            continue
        name = f.text(label)
        if name is not None:
            found[label] = name
    f.done()
    others = {label: name for label, name in found.items() if label != Owner.OWNER}
    return {**others, Owner.OWNER: found.get(Owner.OWNER, BUILT_IN_OWNERS[Owner.OWNER])}


def _timing(root: _Fields) -> Timing:
    f = root.section("timing")
    read = f.section("fact_read")
    fact_read = Confirm(read.counting("failures"), read.window("within_min"))
    read.done()
    timing = Timing(
        tick=f.seconds("tick_s"),
        cut_off=f.seconds("cut_off_s"),
        fact_read=fact_read,
        send_every=f.seconds("send_every_s"),
        restart_backoff=f.seconds_list("restart_backoff_s"),
        crash_window=f.minutes("crash_window_min"),
        crashes_to_report=f.counting("crashes_to_report"),
        outbox_backoff=f.seconds_list("outbox_backoff_s"),
        fleet_stale_intervals=f.counting("fleet_stale_intervals"),
    )
    f.done()
    return timing


def _pace(f: _Fields, tick: timedelta | None) -> CheckPace:
    """One check's entry under `checks`: on the tick, and able to confirm at its interval."""
    every, failures, within = f.minutes("every_min"), f.counting("failures"), f.window("within_min")
    if every is not None and tick is not None and every % tick:
        f.problem("every_min", "must be a multiple of timing.tick_s")
    if None not in (every, failures, within) and (failures - 1) * every > within:
        f.problem(
            "within_min", "must be at least (failures - 1) times every_min, or it never confirms"
        )
    f.done()
    return CheckPace(every, Confirm(failures, within))


def _checks(
    root: _Fields, tick: timedelta | None, known: list[str], configured: list[str]
) -> dict[str, CheckPace]:
    """Each check's pace: required for each check the watch list configures, refused for a name
    no kind has."""
    f = root.section("checks")
    paces = {}
    for name in known:
        if name in configured or name in f.data:
            paces[name] = _pace(f.section(name), tick)
    f.done()
    return {name: pace for name, pace in paces.items() if name in configured}


def add_on() -> ModuleType | None:
    """The add-on (ADD_ON): the deployment's own values, or None when it is not installed. Only its
    own absence reads as "not installed"; any other import error is raised."""
    try:
        return importlib.import_module(ADD_ON)
    except ModuleNotFoundError as error:
        if error.name == ADD_ON:
            return None
        raise


def default_watch() -> Path:
    """Where the watch list is read when ATLAS_WATCH is unset: the add-on's DEFAULT_WATCH when it
    is installed and names one, else DEFAULT_WATCH."""
    return getattr(add_on(), "DEFAULT_WATCH", DEFAULT_WATCH)


def default_state() -> Path:
    """Where Atlas keeps his state when ATLAS_STATE is unset: the add-on's DEFAULT_STATE when it
    is installed and names one, else DEFAULT_STATE."""
    return getattr(add_on(), "DEFAULT_STATE", DEFAULT_STATE)


def _with_defaults(data: dict, defaults: dict, top: bool = True) -> dict:
    """`data` with the add-on's DEFAULTS under it: a settings section (SETTINGS) it leaves out is
    the default's whole, and a field it leaves out of a mapping it has is the default's."""
    merged = dict(data)
    for name, value in defaults.items():
        if name not in merged:
            if not isinstance(value, dict) or not top or name in SETTINGS:
                merged[name] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(merged[name], dict):
            merged[name] = _with_defaults(merged[name], value, top=False)
    return merged


def _watch(data: object, problems: list[str]) -> Watch | None:
    """The watch list: its settings, then each check it configures (a kind whose section it
    has), read in rank order. A section of a check it does not configure is not read: named as
    an unknown field when it is there all the same. A section the add-on requires (REQUIRED)
    is missing when left out; without the add-on every check's section is optional."""
    if not isinstance(data, dict):
        problems.append("watch list: the top level must be a mapping")
        return None
    installed = add_on()
    data = _with_defaults(data, getattr(installed, "DEFAULTS", {}))
    root = _Fields(data, "", problems)
    for section in getattr(installed, "REQUIRED", ()):  # the add-on's: the deployment's checks
        if section not in data:
            root.problem(section, "is missing")
    owners = _owners(root)
    root.labels = tuple(owners)
    timing = _timing(root)
    every = kinds()
    configured = [kind for kind in every if kind.section in data]
    names = [kind.name for kind in configured]
    paces = _checks(root, timing.tick, [kind.name for kind in every], names)
    read = {kind.name: kind.read(root, paces) for kind in configured}
    watch = Watch(
        digest=_digest(root),
        espn=_espn(root),
        retention=_retention(root),
        owners=owners,
        checks=paces,
        timing=timing,
        kinds=tuple(configured),
        configured=read,
    )
    root.done()
    return watch


def load_watch(path: Path, problems: list[str]) -> Watch | None:
    """The watch list at `path`; a problem goes into `problems` (named, never echoed)."""
    try:
        text = path.read_text()
    except (OSError, ValueError) as exc:
        problems.append(f"ATLAS_WATCH: the watch list cannot be read ({type(exc).__name__})")
        return None
    try:
        data = yaml.load(text, Loader=_Loader)  # a SafeLoader, less timestamps
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        problems.append(f"ATLAS_WATCH: the watch list is not valid YAML{where}")
        return None
    return _watch(data, problems)


@dataclass(frozen=True)
class Settings:
    discord_token: str = field(repr=False)
    owner_id: int
    db_user: str
    db_password: str = field(repr=False)
    shadow: bool
    watch_path: Path
    state_dir: Path
    watch: Watch

    def db_env(self) -> dict[str, str]:
        """The database login as the pipeline check's reader takes it."""
        return {"ATLAS_DB_USER": self.db_user, "ATLAS_DB_PASSWORD": self.db_password}

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str], watch_path: Path | str | None = None
    ) -> "Settings":
        """Read and check everything; raise ConfigError naming every problem at once."""
        problems: list[str] = []
        values = {name: environ.get(name) or "" for name in REQUIRED}
        problems += [f"{name} is missing" for name, value in values.items() if not value]
        token = values["ATLAS_DISCORD_TOKEN"]
        if any(c.isspace() for c in token):
            problems.append("ATLAS_DISCORD_TOKEN must not contain whitespace")
        owner = values["ATLAS_OWNER_ID"]
        owner_id = int(owner) if _DIGITS.fullmatch(owner) and int(owner) > 0 else None
        if owner and owner_id is None:
            problems.append("ATLAS_OWNER_ID must be a positive integer")
        try:  # the default folder is the add-on's: importing it may fail
            state = Path(environ.get("ATLAS_STATE") or default_state())
        except Exception as exc:  # named like the watch list's, never an unnamed crash
            problems.append(
                f"ATLAS_STATE: the state folder could not be found ({type(exc).__name__})"
            )
            state = None
        if state is not None and not state.is_dir():
            problems.append("ATLAS_STATE must be an existing folder")
        try:  # the default path is the add-on's: importing it may fail like reading the list
            if watch_path is None:
                watch_path = environ.get("ATLAS_WATCH") or default_watch()
            watch = load_watch(Path(watch_path), problems)
        except Exception as exc:  # anything unforeseen is still named, never an unnamed crash
            problems.append(f"ATLAS_WATCH: the watch list could not be read ({type(exc).__name__})")
            watch = None
        if problems:
            raise ConfigError(problems)
        return cls(
            discord_token=token,
            owner_id=owner_id,
            db_user=values["ATLAS_DB_USER"],
            db_password=values["ATLAS_DB_PASSWORD"],
            shadow=environ.get("ATLAS_SHADOW") not in SHADOW_OFF,
            watch_path=Path(watch_path),
            state_dir=state,
            watch=watch,
        )
