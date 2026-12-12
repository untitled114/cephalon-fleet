"""Parser for the official Warframe world-state (pure, no I/O).

Alerts and the Circuit are read leniently: what an update adds or changes costs the field it is in,
never the alert or the week. Only an alert's id, start and end, and a week's start and end, are
required.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NamedTuple


class WorldStateParseError(Exception):
    """The body is not a usable world-state document."""


@dataclass(frozen=True)
class StockEntry:
    item_type: str
    ducats: int
    credits: int


@dataclass(frozen=True)
class BaroVisit:
    activation: datetime
    expiry: datetime
    node: str
    manifest: tuple[StockEntry, ...]


def load_json(data: bytes) -> Any:
    try:
        return json.loads(data)
    except (ValueError, UnicodeDecodeError) as exc:
        raise WorldStateParseError("body is not JSON") from exc


# Beyond what the game could count, so no count or price at all.
_NUMBER_LIMIT = 2**63


def text_of(value: Any) -> str:
    """A feed's text, without what could not be stored or sent; "" for anything else."""
    return value.encode("utf-8", "ignore").decode() if isinstance(value, str) else ""


def number_of[T](value: Any, otherwise: T) -> int | T:
    """A feed's whole number, as itself, as text or as MongoDB wraps one, or `otherwise`."""
    if isinstance(value, dict):
        value = value.get("$numberLong")
    if isinstance(value, bool):
        return otherwise
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return otherwise
    return number if abs(number) < _NUMBER_LIMIT else otherwise


def dict_of(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def list_of(value: Any) -> list[Any]:
    """A feed's list. One thing in the place of a list is a list of that thing."""
    if isinstance(value, list):
        return value
    return [value] if isinstance(value, str | dict) and value else []


def _date(value: Any) -> datetime:
    try:
        ms = int(value["$date"]["$numberLong"])
        return datetime.fromtimestamp(ms / 1000, tz=UTC)
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise WorldStateParseError(f"bad $date value: {value!r}") from exc


def parse_void_trader(data: bytes) -> BaroVisit | None:
    doc = load_json(data)
    if not isinstance(doc, dict) or not isinstance(doc.get("VoidTraders"), list):
        raise WorldStateParseError("VoidTraders missing")
    if not doc["VoidTraders"]:
        return None
    trader = doc["VoidTraders"][0]
    try:
        node = trader["Node"]
        manifest = tuple(
            StockEntry(str(e["ItemType"]), int(e["PrimePrice"]), int(e["RegularPrice"]))
            for e in trader.get("Manifest", [])
        )
        activation = _date(trader["Activation"])
        expiry = _date(trader["Expiry"])
    except (KeyError, TypeError, ValueError) as exc:
        raise WorldStateParseError("malformed VoidTraders[0]") from exc
    return BaroVisit(activation, expiry, str(node), manifest)


@dataclass(frozen=True)
class AlertReward:
    item_type: str
    count: int


@dataclass(frozen=True)
class OfficialAlert:
    id: str
    tag: str | None
    activation: datetime
    expiry: datetime
    mission_type: str
    node: str
    credits: int
    rewards: tuple[AlertReward, ...]


@dataclass(frozen=True)
class CircuitWeek:
    """`unknown` holds the names of the categories that are neither of the two."""

    activation: datetime
    expiry: datetime
    normal: tuple[str, ...]
    hard: tuple[str, ...]
    unknown: tuple[str, ...] = ()


def _id(value: Any) -> str:
    """An entry's id: MongoDB's object that holds it, or the plain text."""
    found = text_of(value.get("$oid") if isinstance(value, dict) else value)
    if not found.strip():
        raise WorldStateParseError("bad _id")
    return found


def _tag(value: Any) -> str | None:
    """A tag that cannot be read is still a tag, and one nobody knows: it is called by its type."""
    if value is None:
        return None
    readable = isinstance(value, str) and (text_of(value).strip() or not value.strip())
    return text_of(value) if readable else f"({type(value).__name__})"


def _rewards(reward: dict[str, Any]) -> tuple[AlertReward, ...]:
    """Every reward there is; one that cannot be read has no `item_type`."""
    found = []
    for entry in [*list_of(reward.get("countedItems")), *list_of(reward.get("items"))]:
        if isinstance(entry, dict) and entry:
            found.append(
                AlertReward(text_of(entry.get("ItemType")), number_of(entry.get("ItemCount"), 1))
            )
        elif entry:
            found.append(AlertReward(text_of(entry), 1))
    return tuple(found)


def _alert(entry: Any) -> OfficialAlert:
    alert_id = _id(entry["_id"])
    activation, expiry = _date(entry["Activation"]), _date(entry["Expiry"])
    info = dict_of(entry.get("MissionInfo"))
    reward = dict_of(info.get("missionReward"))
    return OfficialAlert(
        id=alert_id,
        tag=_tag(entry.get("Tag")),
        activation=activation,
        expiry=expiry,
        mission_type=text_of(info.get("missionType")),
        node=text_of(info.get("location")),
        credits=number_of(reward.get("credits"), 0),
        rewards=_rewards(reward),
    )


class ParsedAlerts(NamedTuple):
    alerts: tuple[OfficialAlert, ...]
    skipped: tuple[str, ...]


def _skip_reason(entry: Any, exc: Exception) -> str:
    try:
        who = _id(entry["_id"])
    except (KeyError, TypeError, IndexError, WorldStateParseError):
        who = "entry"
    if isinstance(exc, KeyError):
        return f"{who}: no {exc.args[0]}"
    return f"{who}: malformed ({type(exc).__name__})"


def parse_alerts(data: bytes) -> ParsedAlerts:
    doc = load_json(data)
    if not isinstance(doc, dict) or not isinstance(doc.get("Alerts"), list):
        raise WorldStateParseError("Alerts missing")
    alerts = []
    skipped = []
    for entry in doc["Alerts"]:
        try:
            alerts.append(_alert(entry))
        except Exception as exc:  # whatever is in one entry, the others are read
            skipped.append(_skip_reason(entry, exc))
    return ParsedAlerts(tuple(alerts), tuple(skipped))


_NORMAL, _HARD = "EXC_NORMAL", "EXC_HARD"


def _circuit_week(entry: Any) -> CircuitWeek:
    """A week with the lists that can be read, possibly none."""
    try:
        activation, expiry = _date(entry["Activation"]), _date(entry["Expiry"])
    except (KeyError, TypeError) as exc:
        raise WorldStateParseError("malformed EndlessXpSchedule entry") from exc
    lists: dict[str, tuple[str, ...]] = {}
    unknown = []
    for choice in map(dict_of, list_of(entry.get("CategoryChoices"))):
        category = text_of(choice.get("Category")).strip()
        names = tuple(map(text_of, list_of(choice.get("Choices"))))
        if category.upper() in (_NORMAL, _HARD):
            lists[category.upper()] = names
        elif category:
            unknown.append(category)
    return CircuitWeek(
        activation, expiry, lists.get(_NORMAL, ()), lists.get(_HARD, ()), tuple(unknown)
    )


def parse_circuit(data: bytes, now: datetime) -> CircuitWeek | None:
    """The newest week that has started, else the first.

    The week may already have expired when the feed lags; callers check its expiry.
    Unusable entries are skipped; it raises only when there are entries and none is usable.
    """
    doc = load_json(data)
    if not isinstance(doc, dict) or not isinstance(doc.get("EndlessXpSchedule"), list):
        raise WorldStateParseError("EndlessXpSchedule missing")
    entries = doc["EndlessXpSchedule"]
    weeks = []
    for entry in entries:
        try:
            weeks.append(_circuit_week(entry))
        except WorldStateParseError:
            continue
    if not weeks:
        if entries:
            raise WorldStateParseError("no usable EndlessXpSchedule entry")
        return None
    started = [w for w in weeks if w.activation <= now]
    return max(started, key=lambda w: w.activation) if started else weeks[0]


@dataclass(frozen=True)
class ArchonWeek:
    """The week's Archon Hunt (LiteSorties): its boss code, and its missions as (type, node)."""

    activation: datetime
    expiry: datetime
    boss: str
    missions: tuple[tuple[str, str], ...]


def parse_archon(data: bytes) -> ArchonWeek | None:
    """The newest Archon Hunt the feed lists, None without one; an entry that cannot be read
    raises."""
    doc = load_json(data)
    entries = list_of(doc.get("LiteSorties")) if isinstance(doc, dict) else []
    if not entries:
        return None
    try:
        weeks = [
            ArchonWeek(
                _date(entry["Activation"]),
                _date(entry["Expiry"]),
                text_of(entry.get("Boss")).strip(),
                tuple(
                    (text_of(m.get("missionType")).strip(), text_of(m.get("node")).strip())
                    for m in map(dict_of, list_of(entry.get("Missions")))
                ),
            )
            for entry in map(dict_of, entries)
        ]
    except (KeyError, TypeError) as exc:
        raise WorldStateParseError("malformed LiteSorties entry") from exc
    return max(weeks, key=lambda w: w.activation)
