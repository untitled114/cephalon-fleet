"""What Atlas says: the critical DM, the recovery DM and the morning digest.

Times are Eastern, 12-hour, with the weekday and date added when not today. Every text begins
"[shadow] " while Atlas is in shadow mode.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from atlas.checks.host import DISK_KEY_PREFIX, HostCheck
from atlas.checks.units import UnitsCheck
from atlas.findings import Finding, Urgency
from atlas.runner import SLOT_SUFFIX, check_slot
from atlas.store import Store

EST = ZoneInfo("America/New_York")
SHADOW = "[shadow] "
NOTHING = "All quiet. Nothing new, nothing open."
GIB = 1024**3
WEEK = timedelta(days=7)
MONDAY = 0
UTC = timezone.utc
NO_SCHEDULE = "Schedule unavailable."


@dataclass(frozen=True)
class FleetLine:
    name: str
    state: str

    @classmethod
    def from_store(
        cls,
        store: Store,
        check: str,
        key: str,
        name: str,
        now: datetime,
        interval: timedelta,
        blind_since: datetime | None = None,
        *,
        stale_intervals: int,
    ) -> "FleetLine":
        """One bot or service from what Atlas last knew of it, never "ok" for what he could not
        see: down since when (an open finding); accepted; unknown since when, while the check
        cannot read (its own finding open) or its last clean run could not see this part
        (`blind_since`); no reading since when, once the last is older than `stale_intervals`
        of the check's `interval`; else ok."""
        found = store.find(check, key)
        if found is not None and found.status == "open":
            return cls(name, f"down since {_when(found.first_seen, now)}")
        if found is not None and found.status == "accepted":
            return cls(name, "accepted")
        slot = store.find(check, check_slot(check))
        if slot is not None and slot.status in ("open", "accepted"):
            blind_since = slot.first_seen
        if blind_since is not None:
            return cls(name, f"unknown since {_when(blind_since, now)}, check {check} cannot read")
        last = store.latest(check, key)
        if last is None:
            return cls(name, "no reading yet")
        if now.astimezone(UTC) - last[0].astimezone(UTC) > stale_intervals * interval:
            return cls(name, f"no reading since {_when(last[0], now)}")
        return cls(name, "ok")


@dataclass(frozen=True)
class Today:
    games: int
    first_tip: datetime | None
    window_ends: datetime | None

    @classmethod
    def from_scoreboard(cls, body: dict, today: date, window_before_tip: timedelta) -> "Today":
        """The games whose tip-off falls on this Eastern date, from ESPN's scoreboard."""
        tips = []
        for event in body.get("events", []):
            tip = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(EST)
            if tip.date() == today:
                tips.append(tip)
        if not tips:
            return cls(0, None, None)
        first = min(tips)
        return cls(len(tips), first, first - window_before_tip)


@dataclass(frozen=True)
class Weekly:
    disk_growth_gib: dict[str, float]
    uptime_pct: dict[str, float]

    @classmethod
    def from_store(
        cls, store: Store, now: datetime, unit_keys: Iterable[str] | None = None
    ) -> "Weekly | None":
        """The week's trends from the store; None unless `now` is a Monday.

        Disk growth is the last reading minus the first in the week, per mount. Uptime is, per
        unit, the share of the time from its first observation in the week until `now` during
        which its latest observation read ok: time Atlas was not running counts as the state
        he last saw."""
        if now.astimezone(EST).weekday() != MONDAY:
            return None
        since = now - WEEK
        growth = {}
        for key in store.reading_keys(HostCheck.name):
            values = [v for _, v in store.readings(HostCheck.name, key, since)]
            if values:
                growth[key.removeprefix(DISK_KEY_PREFIX)] = (values[-1] - values[0]) / GIB
        uptime = {}
        keys = store.keys(UnitsCheck.name) if unit_keys is None else unit_keys
        for key in keys:
            seen = store.history(UnitsCheck.name, since, key=key)
            span = now - seen[0][0] if seen else timedelta(0)
            if span > timedelta(0):
                ends = [t for t, _ in seen[1:]] + [now]
                up = sum(
                    (end - t for (t, ok), end in zip(seen, ends, strict=True) if ok), timedelta(0)
                )
                uptime[_subject(key)] = 100 * up / span
        return cls(growth, uptime)


def _subject(key: str) -> str:
    """What a finding is about: its key after the first ":"; a check's own cannot-read
    finding is "the <name> check"."""
    if key.endswith(SLOT_SUFFIX):
        return f"the {key.removesuffix(SLOT_SUFFIX)} check"
    return key.partition(":")[2] if ":" in key else key


def _clock(at: datetime) -> str:
    return at.strftime("%I:%M %p").lstrip("0")


def _when(at: datetime, now: datetime) -> str:
    at, now = at.astimezone(EST), now.astimezone(EST)
    if at.date() == now.date():
        return _clock(at)
    return f"{at:%a %b} {at.day}, {_clock(at)}"


def _range(start: datetime, end: datetime, now: datetime) -> str:
    start, end = start.astimezone(EST), end.astimezone(EST)
    if start.date() == end.date() and start.strftime("%p") == end.strftime("%p"):
        first = _clock(start).rsplit(" ", 1)[0]
        if start.date() != now.astimezone(EST).date():
            first = f"{start:%a %b} {start.day}, {first}"
        return f"{first} to {_clock(end)}"
    return f"{_when(start, now)} to {_when(end, now)}"


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def _age(found: Finding, now: datetime) -> str:
    age = now - found.first_seen
    if age >= timedelta(days=1):
        return _plural(age.days, "day")
    if age >= timedelta(hours=1):
        return _plural(age // timedelta(hours=1), "hour")
    return "under an hour"


def _owner(f: Finding, owners: Mapping[str, str]) -> str:
    """The finding's owner by its display name (the watch list's owners); a label with none
    (taken off the watch list since the finding was written) prints as itself."""
    return owners.get(f.owner, f.owner)


def _prefixed(text: str, shadow: bool) -> str:
    return SHADOW + text if shadow else text


def critical_text(f: Finding, *, now: datetime, shadow: bool, owners: Mapping[str, str]) -> str:
    text = (
        f"{f.title}. Since {_when(f.first_seen, now)}. Affects {f.affects}. "
        f"Owner: {_owner(f, owners)}. First check: {f.first_check}. Finding #{f.id}."
    )
    return _prefixed(text, shadow)


def recovery_text(f: Finding, duration: timedelta, *, shadow: bool) -> str:
    minutes = int(duration.total_seconds() // 60)
    if minutes < 120:
        down = _plural(minutes, "minute")
    else:
        hours, rest = divmod(minutes, 60)
        down = _plural(hours, "hour") + (f" {_plural(rest, 'minute')}" if rest else "")
    return _prefixed(f"{_subject(f.key)} is back, down {down}.", shadow)


def _new_line(f: Finding, now: datetime, owners: Mapping[str, str]) -> str:
    subject = _subject(f.key)
    if f.urgency == Urgency.CRITICAL:
        if f.recovered_at is not None:
            return f"#{f.id} {subject} down {_range(f.first_seen, f.recovered_at, now)}, recovered"
        return f"#{f.id} {subject} down since {_when(f.first_seen, now)}, still open"
    if f.recovered_at is not None:
        return f"#{f.id} {f.title}, recovered at {_when(f.recovered_at, now)}"
    return f"#{f.id} {f.title}, {_owner(f, owners)}"


def _today_line(today: Today | None, now: datetime) -> str:
    if today is None:
        return NO_SCHEDULE
    if not today.games:
        return "No games."
    return (
        f"{_plural(today.games, 'game')}, first tip {_when(today.first_tip, now)}; "
        f"safe window until {_when(today.window_ends, now)}."
    )


def digest_text(
    open: list[Finding],
    new: list[Finding],
    wall: list[Finding],
    fleet: list[FleetLine],
    today: Today | None,
    weekly: Weekly | None,
    *,
    now: datetime,
    shadow: bool,
    owners: Mapping[str, str],
) -> str:
    """The morning digest; `owners` gives each owner label its display name."""
    local = now.astimezone(EST)
    header = f"Morning digest, {local:%A %B} {local.day}"
    week = []
    if weekly is not None:
        week = [f"Disk {mount}: {gib:+.1f} GiB" for mount, gib in weekly.disk_growth_gib.items()]
        week += [f"Uptime {name}: {pct:.1f}%" for name, pct in weekly.uptime_pct.items()]
    today_line = _today_line(today, now)
    if not (new or open or wall):
        # "All quiet" speaks of findings only: FLEET still says what Atlas could not see.
        fleet_lines = [f"{line.name}: {line.state}" for line in fleet]
        sections = [("TODAY", [today_line]), ("FLEET", fleet_lines), ("WEEK", week)]
        blocks = [[name, *body] for name, body in sections if body]
        return _prefixed(
            "\n\n".join(["\n".join([header, NOTHING])] + ["\n".join(b) for b in blocks]), shadow
        )
    sections = [
        ("NEW", [_new_line(f, now, owners) for f in new]),
        (
            "STILL OPEN",
            [f"#{f.id} {f.title}, open {_age(f, now)}, {_owner(f, owners)}" for f in open],
        ),
        ("HEADING FOR A WALL", [f"#{f.id} {f.title}, {_owner(f, owners)}" for f in wall]),
        ("TODAY", [today_line]),
        ("FLEET", [f"{line.name}: {line.state}" for line in fleet]),
        ("WEEK", week),
    ]
    blocks = [[name, *body] for name, body in sections if body]
    return _prefixed("\n\n".join(["\n".join(b) for b in [[header]] + blocks]), shadow)
