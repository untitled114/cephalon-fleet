"""Baro stock item-name resolution."""

import re
from collections.abc import Mapping
from functools import cached_property

_STORE = "/StoreItems"
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _tail(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _joined(name: str) -> str:
    """What is left of a name in a code such as "DualToxocyst" or "AckAndBrunt" (Ack & Brunt)."""
    return "".join(name.split()).casefold().replace("&", "and")


class ItemNameIndex:
    """Names by uniqueName: the community list (`db_names`) first, exactly or by the last part of
    the path; then the official export's names (`export_names`), exactly, for what the community
    list lacks (new content, until it catches up); then the given names; else the code split into
    words."""

    def __init__(
        self, db_names: Mapping[str, str], export_names: Mapping[str, str] | None = None
    ) -> None:
        self._db = db_names
        self._export = export_names or {}
        seen: dict[str, str] = {}
        ambiguous: set[str] = set()
        for unique_name, name in db_names.items():
            tail = _tail(unique_name)
            if tail in seen:
                ambiguous.add(tail)
            seen[tail] = name
        self._by_tail = {t: n for t, n in seen.items() if t not in ambiguous}

    def _lookup(self, item_type: str, wfcd_names: Mapping[str, str]) -> tuple[int, str]:
        name = self._db.get(item_type.replace(_STORE, "", 1))
        if name is not None:
            return 1, name
        tail = _tail(item_type)
        name = self._by_tail.get(tail)
        if name is not None:
            return 2, name
        name = self._export.get(item_type) or self._export.get(item_type.replace(_STORE, "", 1))
        if name is not None:
            return 1, name
        name = wfcd_names.get(item_type)
        if name is not None:
            return 3, name
        return 4, _CAMEL.sub(" ", tail)

    def resolve(self, item_type: str, wfcd_names: Mapping[str, str]) -> str:
        return self._lookup(item_type, wfcd_names)[1]

    def resolve_step(self, item_type: str, wfcd_names: Mapping[str, str]) -> int:
        return self._lookup(item_type, wfcd_names)[0]

    def resolve_joined(self, code: str) -> str:
        """The one name that reads as a run-together code, whatever the case, else the code split
        into words. A name that is run together itself is no better than the code."""
        tail = _tail(code)
        words = _CAMEL.sub(" ", tail)
        name = self._by_joined.get(_joined(tail))
        return words if name is None or (" " in words and " " not in name) else name

    @cached_property
    def _by_joined(self) -> dict[str, str]:
        seen: dict[str, str] = {}
        ambiguous: set[str] = set()
        for listed in self._db.values():
            name = " ".join(listed.split())
            if seen.setdefault(_joined(name), name) != name:
                ambiguous.add(_joined(name))
        return {joined: name for joined, name in seen.items() if joined not in ambiguous}
