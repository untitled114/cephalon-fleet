"""Faults for real feed documents: any field of a real entry taken out, emptied or turned into
something else. All of it is injected: no real feed has shown any of these."""

import copy
import json
from collections.abc import Iterator
from typing import Any

GONE = object()

# By name, what is put in a field's place.
FAULTS: dict[str, Any] = {
    "gone": GONE,
    "null": None,
    "empty text": "",
    "blank text": " \n\t",
    "a number": 7,
    "a negative number": -1,
    "a huge number": 10**30,
    "a fraction": 2.5,
    "not a number": float("nan"),
    "endless": float("inf"),
    "true": True,
    "an empty list": [],
    "an odd list": [None, 5, "", {}, ["x"], {"ItemType": None}],
    "an empty object": {},
    "a nested object": {"a": {"b": [1, None, {"c": "d"}]}},
    "a long text": "x" * 5000,
    "a long path": "/Lotus/" + "TauPart" * 700,
    "a long number": "9" * 5000,
    "nothing to see": "\u200b\u202e\x00\u00ad",
    "half a character": "\ud800",
    "hidden characters": "Lashali\u202e\u200bBloom \x00X",
    "markdown": "**@everyone** <@&7> ||x|| `y` # z",
    "an unseen node": "SolNode999",
    "another unseen node": "PeritaHub2",
    "an unseen mission": "MT_CONVOY_DEFENSE",
    "an unseen item": "/Lotus/Types/Items/Tau/LashaliBloom",
    "an unseen store item": "/Lotus/StoreItems/Types/Gameplay/Tau/TauSteelEssence",
    "an unseen tag": "TauSteelEssenceAlert",
}

Path = tuple[str | int, ...]


def paths(value: Any, path: Path = ()) -> Iterator[Path]:
    """The path to every field and list item within `value`, at any depth."""
    if isinstance(value, dict):
        below = list(value.items())
    elif isinstance(value, list):
        below = list(enumerate(value))
    else:
        below = []
    for key, inner in below:
        yield (*path, key)
        yield from paths(inner, (*path, key))


def with_fault(doc: Any, path: Path, fault: Any) -> Any:
    """A copy of `doc` with `fault` at `path`."""
    changed = copy.deepcopy(doc)
    *above, last = path
    spot = changed
    for key in above:
        spot = spot[key]
    if fault is GONE:
        del spot[last]
    else:
        spot[last] = copy.deepcopy(fault)
    return changed


def body(doc: Any) -> bytes:
    return json.dumps(doc).encode()
