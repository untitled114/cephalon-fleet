"""Alerts grouped into sets: those that start and end together, under one tag. Pure."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote

from amir.worldstate.official import OfficialAlert

# How much of a tag a set's key holds; keys are logged.
_KEY_TAG_CHARS = 80
# The tags whose keys are not in lower case. Nothing is ever added: that would change the keys of
# its stored sets, and post them again.
_SPELLINGS = {"lotusgift": "LotusGift"}


@dataclass(frozen=True)
class AlertSet:
    """Alerts with one tag (None: untagged) and one run, in the feed's order. `unknown`: the
    settings do not name the tag."""

    key: str
    tag: str | None
    activation: datetime
    expiry: datetime
    alerts: tuple[OfficialAlert, ...]
    unknown: bool = False

    @property
    def run(self) -> timedelta:
        return self.expiry - self.activation

    @property
    def is_limited(self) -> bool:
        """Whether only so many sets of its tag are posted: no tag that is known to be a gift's."""
        return self.unknown or self.tag is None


def _fold(tag: str | None) -> str:
    """What two spellings of a tag share; "" for an untagged alert: no tag and a blank one are
    the same."""
    return (tag or "").strip().casefold()


def _folded(tags: Iterable[str]) -> set[str]:
    return {_fold(tag) for tag in tags} - {""}


def _tag(alert: OfficialAlert) -> str | None:
    """The tag a set is known by. Not as the settings spell it: a set's key must not change when
    they do, or the set would be posted again."""
    folded = _fold(alert.tag)
    return _SPELLINGS.get(folded, folded) or None


def _run(alert: OfficialAlert) -> timedelta:
    return alert.expiry - alert.activation


def _key(alert: OfficialAlert) -> str:
    start, end = int(alert.activation.timestamp()), int(alert.expiry.timestamp())
    tag = quote(_tag(alert) or "", errors="replace")[:_KEY_TAG_CHARS]
    return f"{tag}:{start}:{end}"


def unknown_tags(
    alerts: Iterable[OfficialAlert], *, tags: Iterable[str], event_tags: Iterable[str]
) -> dict[str, OfficialAlert]:
    """The tags the settings do not name, each with the first alert that has it."""
    known = _folded(tags) | _folded(event_tags) | {""}
    found: dict[str, OfficialAlert] = {}
    for alert in alerts:
        if _fold(alert.tag) not in known:
            found.setdefault(_fold(alert.tag), alert)
    return found


def long_events(
    alerts: Iterable[OfficialAlert],
    *,
    tags: Iterable[str],
    event_tags: Iterable[str],
    at_least: timedelta,
) -> dict[str, OfficialAlert]:
    """The tags of known events that are not posted but run as long as a gift would, each with the
    first alert that does."""
    events = _folded(event_tags) - _folded(tags)
    found: dict[str, OfficialAlert] = {}
    for alert in alerts:
        if _fold(alert.tag) in events and _run(alert) >= at_least:
            found.setdefault(_fold(alert.tag), alert)
    return found


def first_short_untagged(
    alerts: Iterable[OfficialAlert], *, less_than: timedelta
) -> OfficialAlert | None:
    """The first untagged alert that does not run long enough to be posted, if there is one."""
    return next((a for a in alerts if not _fold(a.tag) and _run(a) < less_than), None)


def group(
    alerts: Iterable[OfficialAlert],
    now: datetime,
    *,
    tags: Sequence[str],
    include_untagged: bool,
    event_tags: Sequence[str] = (),
    unknown_min_run: timedelta | None = None,
) -> list[AlertSet]:
    """The sets that have not ended, oldest first, of the alerts that are to be posted: those
    whose tag is in `tags`; untagged ones if `include_untagged`, and only then, and those whose
    tag is in neither list, both only if they run at least `unknown_min_run` (None: the first
    however short, the second not at all). Every flood of alerts ever seen was of short ones.
    Alerts of a known event stay out. Case and the blanks around a tag do not matter."""
    wanted, events = _folded(tags), _folded(event_tags)

    def is_in(alert: OfficialAlert) -> bool:
        tag = _fold(alert.tag)
        if tag in wanted or tag in events:
            return tag in wanted
        if not tag and (unknown_min_run is None or not include_untagged):
            return include_untagged
        return unknown_min_run is not None and _run(alert) >= unknown_min_run

    found: dict[str, list[OfficialAlert]] = {}
    for alert in alerts:
        if alert.expiry > now and is_in(alert):
            found.setdefault(_key(alert), []).append(alert)
    sets = [
        AlertSet(
            key,
            _tag(first),
            first.activation,
            first.expiry,
            (first, *rest),
            unknown=_fold(first.tag) not in wanted | {""},
        )
        for key, (first, *rest) in found.items()
    ]
    return sorted(sets, key=lambda s: (s.activation, s.expiry, s.key))
