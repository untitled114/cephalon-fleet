"""Names from Warframe's official English export (content.warframe.com/PublicExport).

After Tau the community item list went days without the new items, while
the export had their names within a day. The index (an LZMA text, one manifest per line, each
name followed by "!" and a hash) changes when the export does; each manifest is JSON whose lists
hold entries with a uniqueName and a name. These names only fill what the community list lacks.
"""

import asyncio
import hashlib
import json
import logging
import lzma
import re
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from amir.clock import Clock
from amir.config.settings import WorldStateSettings
from amir.storage.repos import ExportNameRepo
from amir.worldstate.official import WorldStateParseError

__all__ = [
    "ExportNames",
    "manifest_names",
    "parse_export_index",
    "parse_export_names",
    "parse_export_recipes",
    "with_blueprints",
]

_RECIPES = "ExportRecipes"

log = logging.getLogger(__name__)

_SPACES = re.compile(r"\s+")


def parse_export_index(data: bytes) -> list[str]:
    """The manifests the index lists ("ExportWarframes_en.json!00_..."), in its order."""
    try:
        text = lzma.decompress(data).decode("utf-8")
    except (lzma.LZMAError, UnicodeDecodeError) as exc:
        raise WorldStateParseError("the export index is not an LZMA text") from exc
    names = [line.strip() for line in text.splitlines() if line.strip()]
    if not names or not all(name.startswith("Export") and "!" in name for name in names):
        raise WorldStateParseError("the export index lists no manifests")
    return names


def manifest_names(index: Sequence[str], wanted: Iterable[str]) -> list[str]:
    """The index's entries for the manifests named in `wanted` ("ExportWarframes", ...)."""
    keep = set(wanted)
    return [name for name in index if name.split("_", 1)[0] in keep]


def _name(raw: str) -> str:
    """A name as the export gives it, tidied: spaces collapsed and trimmed ("Coral "), and one
    written all in capitals ("VOID CASCADE", a node named for its mission) given capitals only at
    the start of each word."""
    name = _SPACES.sub(" ", raw).strip()
    letters = [c for c in name if c.isalpha()]
    if len(letters) > 1 and all(c.isupper() for c in letters):
        name = " ".join(word.capitalize() for word in name.split(" "))
    return name


def parse_export_names(data: bytes) -> dict[str, str]:
    """uniqueName -> name from every list of one manifest."""
    try:
        doc = json.loads(data.decode("utf-8", errors="replace"), strict=False)
    except ValueError as exc:
        raise WorldStateParseError("an export manifest is not JSON") from exc
    if not isinstance(doc, dict):
        raise WorldStateParseError("an export manifest is not an object")
    names: dict[str, str] = {}
    for rows in doc.values():
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict):
                continue
            unique, raw = row.get("uniqueName"), row.get("name")
            if isinstance(unique, str) and isinstance(raw, str) and unique and (name := _name(raw)):
                names[unique] = name
    return names


def parse_export_recipes(data: bytes) -> dict[str, str]:
    """The recipes manifest: each recipe's uniqueName -> the uniqueName of what it builds. It
    names nothing itself."""
    try:
        doc = json.loads(data.decode("utf-8", errors="replace"), strict=False)
    except ValueError as exc:
        raise WorldStateParseError("the export's recipes are not JSON") from exc
    recipes: dict[str, str] = {}
    for rows in doc.values() if isinstance(doc, dict) else ():
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, dict):
                unique, result = row.get("uniqueName"), row.get("resultType")
                if isinstance(unique, str) and isinstance(result, str) and unique and result:
                    recipes[unique] = result
    return recipes


def with_blueprints(names: dict[str, str], recipes: dict[str, str]) -> dict[str, str]:
    """`names` with each recipe the export does not name called "<what it builds> Blueprint",
    as the game calls it (Caliban's: Caliban Blueprint), when what it builds has a name."""
    out = dict(names)
    for recipe, result in recipes.items():
        if recipe not in out and result in names:
            out[recipe] = f"{names[result]} Blueprint"
    return out


class ExportNames:
    """Checks the export's index every `export_check_minutes`; when it changed, reads the wanted
    manifests and stores their names. A failure is raised (the poll lists it) and the stored
    names stand; the next check is an interval later either way."""

    def __init__(
        self,
        fetcher: Any,
        repo: ExportNameRepo,
        settings: WorldStateSettings,
        clock: Clock,
        *,
        deadline: float,
    ) -> None:
        self._fetcher = fetcher
        self._repo = repo
        self._settings = settings
        self._clock = clock
        self._deadline = deadline
        self._checked_at: datetime | None = None

    def due(self) -> bool:
        if self._checked_at is None:
            return True
        return self._clock.now() - self._checked_at >= timedelta(
            minutes=self._settings.export_check_minutes
        )

    async def refresh(self) -> bool:
        """True if new names were stored."""
        self._checked_at = self._clock.now()
        index = parse_export_index(await self._body(self._settings.export_index_url))
        digest = hashlib.sha256("\n".join(index).encode()).hexdigest()
        if digest == await self._repo.index_hash():
            return False
        names: dict[str, str] = {}
        recipes: dict[str, str] = {}
        for entry in manifest_names(index, self._settings.export_manifests):
            body = await self._body(self._settings.export_manifest_url + entry)
            if entry.split("_", 1)[0] == _RECIPES:
                recipes |= parse_export_recipes(body)
            else:
                names |= parse_export_names(body)
        names = with_blueprints(names, recipes)
        if not names:
            raise WorldStateParseError("the export's manifests name nothing")
        await self._repo.replace_all(names, digest)
        log.info("export names refreshed count=%d", len(names))
        return True

    async def _body(self, url: str) -> bytes:
        try:
            result = await asyncio.wait_for(self._fetcher.fetch(url), self._deadline)
        except TimeoutError:
            raise TimeoutError(f"no answer within {self._deadline:g} s") from None
        return result.body or b""
