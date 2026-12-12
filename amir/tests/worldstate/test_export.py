"""Names from Warframe's official English export: its index and five of
its manifests as they stood on 2026-12-11, after Tau. Derived copies only for faults."""

import gzip
import lzma
from pathlib import Path

import pytest

from amir.baro.names import ItemNameIndex
from amir.config.settings import WorldStateSettings
from amir.net.http import FetchError, FetchResult
from amir.storage.repos import ExportNameRepo
from amir.worldstate.export import (
    ExportNames,
    manifest_names,
    parse_export_index,
    parse_export_names,
    parse_export_recipes,
    with_blueprints,
)
from amir.worldstate.official import WorldStateParseError
from amir.worldstate.wfcd import parse_item_names

EXPORT = Path(__file__).parents[1] / "fixtures" / "captured" / "2026-12-11" / "export"
ITEMS = Path(__file__).parents[1] / "fixtures" / "captured" / "2026-10-24" / "wfcd_items_names.json"
INDEX = (EXPORT / "index_en.txt.lzma").read_bytes()


def manifest(name: str) -> bytes:
    return gzip.decompress((EXPORT / f"{name}_en.json.gz").read_bytes())


def test_the_index_lists_the_manifests():
    names = parse_export_index(INDEX)
    assert len(names) == 16
    assert any(n.startswith("ExportWarframes_en.json!") for n in names)
    assert manifest_names(names, ["ExportWarframes", "ExportRegions"]) == [
        n for n in names if n.split("_")[0] in ("ExportWarframes", "ExportRegions")
    ]


def test_an_index_that_is_not_one_is_refused():
    with pytest.raises(WorldStateParseError):
        parse_export_index(b"<html>Access Denied</html>")
    with pytest.raises(WorldStateParseError):
        parse_export_index(lzma.compress(b""))


def test_names_of_taus_items_and_places():
    names = {}
    for name in ("ExportWarframes", "ExportWeapons", "ExportResources", "ExportRegions"):
        names |= parse_export_names(manifest(name))
    assert names["/Lotus/Powersuits/Brysko/Brysko"] == "Brysko"
    assert names["/Lotus/Types/Gameplay/TauPerita/Resources/TauPeritaResourceUncommon"] == (
        "Distilled Lashali"  # its code says nothing of its name
    )
    assert names["/Lotus/Types/Gameplay/TauFornax/Resources/TauFornaxResourceHiveDrownedCore"] == (
        "Hive-Drowned Core"
    )
    assert names["TauNode156"] == "Basalt"
    assert names["TauNode155"] == "Coral"  # "Coral " in the export
    assert names["TauNode102"] == "Assassination"  # "ASSASSINATION": a capitalised name as a name
    assert names["SolNode100"] == "Elara"


def test_a_manifest_that_is_not_json_is_refused():
    with pytest.raises(WorldStateParseError):
        parse_export_names(b"<html>")


def test_the_export_fills_only_the_community_lists_gaps():
    wfcd = parse_item_names(ITEMS.read_bytes())
    export = parse_export_names(manifest("ExportResources")) | parse_export_names(
        manifest("ExportRegions")
    )
    plain, both = ItemNameIndex(wfcd), ItemNameIndex(wfcd, export)
    tau = "/Lotus/Types/Gameplay/TauPerita/Resources/TauPeritaResourceUncommon"
    assert plain.resolve_step(tau, {}) == 4  # the community list has no name: its code split
    assert (both.resolve(tau, {}), both.resolve_step(tau, {})) == ("Distilled Lashali", 1)
    assert both.resolve("TauNode156", {}) == "Basalt"
    # What the community list names, it still names, word for word.
    for code in list(wfcd)[:: max(1, len(wfcd) // 400)] + ["/Lotus/Types/Items/MiscItems/Forma"]:
        assert both.resolve(code, {}) == plain.resolve(code, {}), code


# --- The hourly check (real index and manifests; faults injected) ---------------------------


CAPTURED_MANIFESTS = [
    "ExportWarframes",
    "ExportWeapons",
    "ExportResources",
    "ExportRegions",
    "ExportRecipes",
]
SETTINGS = WorldStateSettings(export_manifests=CAPTURED_MANIFESTS)


class Fetcher:
    def __init__(self) -> None:
        self.answers: dict[str, object] = {SETTINGS.export_index_url: INDEX}
        for entry in manifest_names(parse_export_index(INDEX), CAPTURED_MANIFESTS):
            self.answers[SETTINGS.export_manifest_url + entry] = manifest(entry.split("_")[0])
        self.calls: list[str] = []

    async def fetch(self, url: str, **_: object) -> FetchResult:
        self.calls.append(url)
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        return FetchResult(200, answer, None, None, False)


async def test_the_first_check_stores_the_names(db, clock):
    fetcher, repo = Fetcher(), ExportNameRepo(db)
    source = ExportNames(fetcher, repo, SETTINGS, clock, deadline=60)
    assert source.due()
    assert await source.refresh() is True
    names = await repo.all()
    assert names["/Lotus/Powersuits/Brysko/Brysko"] == "Brysko"
    assert names["TauNode156"] == "Basalt"
    assert names["/Lotus/Types/Recipes/WarframeRecipes/SentientBlueprint"] == "Caliban Blueprint"
    assert len(fetcher.calls) == 1 + len(CAPTURED_MANIFESTS)
    assert await repo.index_hash() is not None


async def test_an_unchanged_index_reads_no_manifest_and_waits_its_interval(db, clock):
    fetcher, repo = Fetcher(), ExportNameRepo(db)
    source = ExportNames(fetcher, repo, SETTINGS, clock, deadline=60)
    await source.refresh()
    assert not source.due()
    clock.advance(SETTINGS.export_check_minutes * 60)
    assert source.due()
    fetcher.calls.clear()
    assert await source.refresh() is False
    assert fetcher.calls == [SETTINGS.export_index_url]


async def test_a_refused_index_keeps_the_names(db, clock):
    """As on Tau's release day, when the English index answered 403 for a while (injected)."""
    fetcher, repo = Fetcher(), ExportNameRepo(db)
    source = ExportNames(fetcher, repo, SETTINGS, clock, deadline=60)
    await source.refresh()
    before = await repo.all()
    clock.advance(SETTINGS.export_check_minutes * 60)
    fetcher.answers[SETTINGS.export_index_url] = FetchError("http", 403)
    with pytest.raises(FetchError):
        await source.refresh()
    assert await repo.all() == before
    assert not source.due()  # tried again an interval later


async def test_manifests_that_name_nothing_store_nothing(db, clock):
    fetcher, repo = Fetcher(), ExportNameRepo(db)
    for url in list(fetcher.answers):
        if url != SETTINGS.export_index_url:
            fetcher.answers[url] = b"{}"
    with pytest.raises(WorldStateParseError):
        await ExportNames(fetcher, repo, SETTINGS, clock, deadline=60).refresh()
    assert await repo.all() == {} and await repo.index_hash() is None


def test_a_blueprint_is_named_for_what_it_builds(db, clock):
    """The recipes manifest has no names, only what each recipe builds: Caliban's blueprint
    builds /Lotus/Powersuits/Sentient/Sentient, which the Warframes manifest names Caliban."""
    names = {}
    for name in ("ExportWarframes", "ExportResources"):
        names |= parse_export_names(manifest(name))
    named = with_blueprints(names, parse_export_recipes(manifest("ExportRecipes")))
    assert named["/Lotus/Types/Recipes/WarframeRecipes/SentientBlueprint"] == "Caliban Blueprint"
    assert named["/Lotus/Types/Recipes/WarframeRecipes/NyxHelmetBlueprint"] == (
        "Nyx Neuroptics Blueprint"
    )
    assert named["/Lotus/Types/Recipes/Components/OrokinCatalystBlueprint"] == (
        "Orokin Catalyst Blueprint"
    )
    assert named["/Lotus/Types/Recipes/WarframeRecipes/SentientHelmetComponent"] == (
        "Caliban Neuroptics"  # a name the export gives stands
    )
