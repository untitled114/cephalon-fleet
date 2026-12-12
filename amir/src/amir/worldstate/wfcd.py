"""Parsers for the WFCD world-state API and item database (pure, no I/O)."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from amir.worldstate.official import (
    WorldStateParseError,
    dict_of,
    list_of,
    load_json,
    number_of,
    text_of,
)

_CYCLE_KEYS = {
    "cetus": "cetusCycle",
    "vallis": "vallisCycle",
    "cambion": "cambionCycle",
    "duviri": "duviriCycle",
}


@dataclass(frozen=True)
class CycleSnapshot:
    world: str
    state: str
    expiry: datetime


def _iso(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (AttributeError, ValueError, OverflowError) as exc:
        raise WorldStateParseError(f"bad timestamp: {value!r}") from exc


def _doc(data: bytes) -> dict:
    doc = load_json(data)
    if not isinstance(doc, dict):
        raise WorldStateParseError("document is not an object")
    return doc


def parse_cycles(
    data: bytes, worlds: Iterable[str] | None = None
) -> tuple[dict[str, CycleSnapshot], list[str]]:
    """Each world on its own: the snapshots that parse, and one error per world that does not.

    `worlds` limits the reading to the worlds a card is kept for; None reads every known one.
    A body that is not a JSON object still raises: nothing in it can be told apart.
    """
    doc = _doc(data)
    wanted = _CYCLE_KEYS.keys() if worlds is None else worlds
    result: dict[str, CycleSnapshot] = {}
    errors: list[str] = []
    for world in wanted:
        key = _CYCLE_KEYS[world]
        entry = doc.get(key)
        try:
            if not isinstance(entry, dict) or not isinstance(entry.get("state"), str):
                raise WorldStateParseError(f"{key} missing or malformed")
            result[world] = CycleSnapshot(world, entry["state"], _iso(entry.get("expiry")))
        except WorldStateParseError as exc:
            text = str(exc)
            errors.append(text if text.startswith(key) else f"{key}: {text}")
    return result, errors


def _trader(data: bytes) -> dict | None:
    trader = _doc(data).get("voidTrader")
    return trader if isinstance(trader, dict) else None


def parse_baro_location(data: bytes) -> tuple[datetime, str] | None:
    trader = _trader(data)
    if not trader or not trader.get("activation") or not trader.get("location"):
        return None
    return _iso(trader["activation"]), str(trader["location"])


def parse_inventory_names(data: bytes) -> dict[str, str]:
    trader = _trader(data)
    inventory = trader.get("inventory") if trader else None
    if not isinstance(inventory, list):
        return {}
    return {
        e["uniqueName"]: e["item"]
        for e in inventory
        if isinstance(e, dict) and e.get("uniqueName") and e.get("item")
    }


def parse_item_names(data: bytes) -> dict[str, str]:
    items = load_json(data)
    if not isinstance(items, list):
        raise WorldStateParseError("item database is not a list")
    names = {}
    for entry in map(dict_of, items):
        path, name = text_of(entry.get("uniqueName")), text_of(entry.get("name"))
        if path and name:
            names[path] = name
    return names


@dataclass(frozen=True)
class AlertText:
    """What the community feed calls an alert's parts; "" for a part it does not give."""

    place: str
    mission: str
    rewards: dict[str, str]


@dataclass(frozen=True)
class SteelPath:
    """Teshin's week. A cost that cannot be read is None; an entry of his list that cannot be
    read has no name, and keeps its place."""

    activation: datetime
    name: str
    cost: int | None
    rotation: tuple[tuple[str, int | None], ...]


def _reward_texts(reward: dict[str, Any]) -> dict[str, str]:
    texts: dict[str, str] = {}
    for key in ("countedItems", "items"):
        for entry in map(dict_of, list_of(reward.get(key))):
            path = text_of(entry.get("uniqueName"))
            name = text_of(entry.get("type")) or text_of(entry.get("key"))
            if path and name:
                texts[path] = name
    return texts


def parse_alert_texts(data: bytes) -> dict[str, AlertText]:
    """By alert id. Whatever cannot be read costs only that part; an alert with no part left is
    as good as not listed."""
    alerts = _doc(data).get("alerts")
    if not isinstance(alerts, list):
        raise WorldStateParseError("alerts missing")
    result = {}
    for entry in map(dict_of, alerts):
        alert_id, mission = text_of(entry.get("id")), dict_of(entry.get("mission"))
        text = AlertText(
            text_of(mission.get("node")),
            text_of(mission.get("type")),
            _reward_texts(dict_of(mission.get("reward"))),
        )
        if alert_id and (text.place or text.mission or text.rewards):
            result[alert_id] = text
    return result


def _offer(entry: Any) -> tuple[str, int | None]:
    """One of Teshin's offers: its name, and its cost if that is one."""
    cost = number_of(dict_of(entry).get("cost"), 0)
    return text_of(dict_of(entry).get("name")), cost if cost > 0 else None


def parse_steel_path(data: bytes) -> SteelPath | None:
    steel = _doc(data).get("steelPath")
    if not isinstance(steel, dict):
        return None
    name, cost = _offer(steel.get("currentReward"))
    if not name:
        raise WorldStateParseError("malformed steelPath")
    rotation = tuple(map(_offer, list_of(steel.get("rotation"))))
    return SteelPath(_iso(steel.get("activation")), name, cost, rotation)


def next_reward(steel: SteelPath) -> tuple[str, int | None] | None:
    names = [name for name, _ in steel.rotation]
    if steel.name not in names:
        return None
    return steel.rotation[(names.index(steel.name) + 1) % len(names)]


@dataclass(frozen=True)
class ArchonPlaces:
    """The community feed's names of the Archon Hunt's places, planet included ("Elara (Jupiter)"),
    in the order of its missions."""

    activation: datetime
    places: tuple[str, ...]


def parse_archon_places(data: bytes) -> ArchonPlaces | None:
    hunt = _doc(data).get("archonHunt")
    if not isinstance(hunt, dict):
        return None
    places = tuple(text_of(dict_of(m).get("node")).strip() for m in list_of(hunt.get("missions")))
    return ArchonPlaces(_iso(hunt.get("activation")), places)
