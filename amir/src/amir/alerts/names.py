"""Names for alert rewards, places and missions: never a path, never a garbled code. "" is the
answer for what cannot be named; the cards say what there is to say then."""

import re
from collections.abc import Mapping

from amir.baro.names import ItemNameIndex
from amir.worldstate.official import AlertReward
from amir.worldstate.wfcd import AlertText

_STORE = "/StoreItems"
# ItemNameIndex's last step: no entry, the code split into words.
_FROM_CODE = 4
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# How nodes are coded and no place is called: a digit at a word, an underscore or a capital inside
# one ("SolNode706", "DeimosHub"). The community feed shows the code of a node it does not know.
_CODE = re.compile(r"[A-Za-z]{2}\d|_|[a-z][A-Z]")
_MISSION_PREFIX = re.compile(r"^[A-Z]{2}_", re.IGNORECASE)
# What the feeds say instead of nothing.
_NO_NAMES = {"unknown", "undefined"}

# The community feed's published table of mission codes (WFCD warframe-worldstate-data,
# data/missionTypes.json, fetched 2026-11-30; its licence is in THIRD_PARTY.md); a test holds this
# dict equal to the captured file.
MISSION_NAMES = {
    "MT_ARENA": "Rathuum",
    "MT_ARTIFACT": "Disruption",
    "MT_ASSAULT": "Assault",
    "MT_ASSASSINATION": "Assassination",
    "MT_CAPTURE": "Capture",
    "MT_CORRUPTION": "Void Flood",
    "MT_DEFENSE": "Defense",
    "MT_DISRUPTION": "Disruption",
    "MT_EVACUATION": "Defection",
    "MT_EXCAVATE": "Excavation",
    "MT_EXTERMINATION": "Extermination",
    "MT_HIVE": "Hive",
    "MT_INTEL": "Spy",
    "MT_LANDSCAPE": "Free Roam",
    "MT_MOBILE_DEFENSE": "Mobile Defense",
    "MT_PURIFY": "Infested Salvage",
    "MT_PVP": "Conclave",
    "MT_RESCUE": "Rescue",
    "MT_RETRIEVAL": "Hijack",
    "MT_SABOTAGE": "Sabotage",
    "MT_SECTOR": "Dark Sector",
    "MT_SURVIVAL": "Survival",
    "MT_TERRITORY": "Interception",
    "MT_DEFAULT": "Unknown",
    "MT_VOID_CASCADE": "Void Cascade",
    "MT_ASCENSION": "Ascension",
    "MT_ALCHEMY": "Alchemy",
    "MT_ENDLESS_CAPTURE": "Legacyte Harvest",
}

# Code words the game shows differently, by where the item lives. Data, not a guess per item:
# Warframe part codes say Helmet where the game says Neuroptics.
_WORD_FIXES = (("/WarframeRecipes/", {"Helmet": "Neuroptics"}),)


def _tail(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def code_words(code: str) -> str:
    """The last part of a code, as words."""
    return tidy(_CAMEL.sub(" ", _tail(code).replace("_", " ")))


def is_garbled(name: str, item_type: str) -> bool:
    # One known wrong rejection: "Railjack" (of the 17,941 real names); no alert reward uses it.
    """True when the name is just the code's last part run together (or empty)."""
    if not name.strip():
        return True
    words = code_words(item_type)
    return " " in words and " " not in name and name.lower() == _tail(item_type).lower()


def tidy(name: str | None) -> str:
    """One line of what can be seen."""
    seen = "".join(c for c in name or "" if c.isprintable() or c.isspace())
    return " ".join(seen.split())


def is_name(name: str) -> bool:
    """Whether a tidy text says anything."""
    return any(c.isalpha() for c in name) and "/" not in name and name.casefold() not in _NO_NAMES


def _usable(name: str | None, item_type: str) -> bool:
    name = tidy(name)
    if _CAMEL.search(name):
        return False  # a code: no real name has a capital inside a word
    return is_name(name) and not is_garbled(name, item_type)


def _fix_words(name: str, item_type: str) -> str:
    for where, table in _WORD_FIXES:
        if where in item_type:
            return " ".join(table.get(w, w) for w in name.split(" "))
    return name


def _said(text: AlertText, item_type: str) -> str | None:
    """The community feed's name for a reward, unless it is only the code split into words: it
    does that for items it does not know (2026-12-11: "Sentient Systems Component" for Caliban
    Systems), and that is no name."""
    for key in (item_type, item_type.replace(_STORE, "", 1)):
        said = text.rewards.get(key)
        if _usable(said, item_type) and _flat(said or "") != _flat(_tail(item_type)):
            return said
    return None


def _flat(name: str) -> str:
    return re.sub(r"[^0-9a-z]", "", name.casefold())


def _name(item_type: str, text: AlertText | None, index: ItemNameIndex) -> str:
    said = _said(text, item_type) if text is not None else None
    if said is not None:
        return tidy(said)
    resolved = tidy(index.resolve(item_type, {}))
    if _usable(resolved, item_type):
        return resolved
    return code_words(item_type)


def reward_text(reward: AlertReward, text: AlertText | None, index: ItemNameIndex) -> str:
    """What a reward is called: by the community feed, by the item list, else by its code."""
    name = _fix_words(_name(reward.item_type, text, index), reward.item_type)
    if not is_name(name):
        return ""
    return name if reward.count <= 1 else f"{reward.count}x {name}"


def reward_named(reward: AlertReward, text: AlertText | None, index: ItemNameIndex) -> bool:
    """Whether the community feed (`text`: its entry for the alert, None if it lists none) or the
    item list names a reward. A name made from its code is a guess: the code of content the game
    just added is often not its name ("TwelveResourceCurrencyItem" is Marks of Valiance)."""
    item_type = reward.item_type
    if text is not None and _said(text, item_type) is not None:
        return True
    if index.resolve_step(item_type, {}) == _FROM_CODE:  # the list split the code into words
        return False
    return _usable(tidy(index.resolve(item_type, {})), item_type)


# Mission types the community table lacks, named from Warframe's patch notes on release day
# ([worldstate] mission_names, so that no alert waits on the community for them).
_MORE_MISSIONS: dict[str, str] = {}


def set_mission_names(names: Mapping[str, str]) -> None:
    """The mission names Amir's settings add to the table (one process, one table)."""
    _MORE_MISSIONS.clear()
    _MORE_MISSIONS.update(names)


def mission_names() -> dict[str, str]:
    return {**MISSION_NAMES, **_MORE_MISSIONS}


def mission_named(code: str, text: AlertText | None) -> bool:
    """Whether the table or the community feed names a mission. A name made from a code the table
    lacks is a guess: a new mission's code is often not its name (MT_CONVOY_DEFENSE is Convoy)."""
    table = mission_names()
    if code in table:
        return True
    said = tidy(text.mission) if text is not None else ""
    if "_" in said:
        return said.replace(" ", "") in table
    return is_name(said)


def place_named(node: str, text: AlertText | None, index: ItemNameIndex) -> bool:
    """Whether the community feed or the item list names a place (the community feed shows the
    code of a node it does not know: "TauNode124")."""
    return bool(node_text(node, text, index))


def node_text(node: str, text: AlertText | None, index: ItemNameIndex) -> str:
    """What a place is called by either feed. Its code says nothing to a player."""
    place = tidy(text.place) if text is not None else ""
    if _is_place(place):
        return place
    code = _tail(node)
    # The list's own entry for the node: another item's name may end like it.
    place = tidy(index.resolve(code, {})) if index.resolve_step(code, {}) == 1 else ""
    return place if _is_place(place) else ""


def _is_place(name: str) -> bool:
    place = name.partition("(")[0].strip()  # the planet comes after it: "Cinxia (Ceres)"
    return is_name(place) and "/" not in name and not _CODE.search(name)


def mission_text(code: str, text: AlertText | None) -> str:
    """What a mission is called: by the names Amir's settings give from the patch notes (they
    are the game's), by the community feed, by its table, else by its code."""
    if code in _MORE_MISSIONS:
        return _MORE_MISSIONS[code]
    said = _mission(text.mission) if text is not None else ""
    return said or _mission(code)


def _mission(name: str) -> str:
    """The name of a mission, or of its code; the community feed may give either."""
    name = tidy(name)
    if "_" in name:
        name = name.replace(" ", "")  # really so: "D T_ A L C H E M Y"
    table = mission_names()
    if name in table:
        name = table[name]
    elif " " not in name and "/" not in name:
        words = code_words(_MISSION_PREFIX.sub("", name)).split()
        name = " ".join(w.capitalize() if w.isupper() or w.islower() else w for w in words)
    return name if is_name(name) else ""
