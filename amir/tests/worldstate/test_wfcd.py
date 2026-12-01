import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from amir.worldstate.official import WorldStateParseError
from amir.worldstate.wfcd import (
    CycleSnapshot,
    parse_baro_location,
    parse_cycles,
    parse_inventory_names,
    parse_item_names,
)

CAPTURE = "wfcd_pc_baro_present.json"
DUVIRI_FIXTURE = (
    Path(__file__).parent.parent / "fixtures" / "captured" / "2026-11-30" / "wfcd_duviri_live.json"
)
_KEYS = {"cetus": "cetusCycle", "vallis": "vallisCycle", "cambion": "cambionCycle"}


def test_cycles_from_capture(captured):
    cycles = parse_cycles(captured(CAPTURE))[0]
    assert set(cycles) == {"cetus", "vallis", "cambion", "duviri"}
    assert cycles["duviri"] == CycleSnapshot("duviri", "joy", datetime(2026, 10, 25, 2, tzinfo=UTC))
    assert cycles["cetus"] == CycleSnapshot(
        "cetus", "night", datetime(2026, 10, 25, 1, 42, tzinfo=UTC)
    )
    assert cycles["vallis"].state == "cold"
    assert cycles["vallis"].expiry == datetime(2026, 10, 25, 1, 33, 28, tzinfo=UTC)
    assert cycles["cambion"].state == "vome"
    assert cycles["cambion"].expiry == datetime(2026, 10, 25, 1, 42, tzinfo=UTC)


def test_cycles_errors(captured):
    doc = json.loads(captured(CAPTURE))
    with pytest.raises(WorldStateParseError):
        parse_cycles(b"<html>")
    # A broken world is listed and never costs the others (it used to fail the whole parse).
    cases = {
        "vallisCycle": lambda d: d.pop("vallisCycle"),
        "cetusCycle": lambda d: d["cetusCycle"].pop("state"),
        "cambionCycle": lambda d: d["cambionCycle"].update(expiry="soon"),
        # Timestamps the platform cannot represent in UTC.
        "vallisCycle ": lambda d: d["vallisCycle"].update(expiry="0001-01-01T00:00:00+14:00"),
        "cetusCycle ": lambda d: d["cetusCycle"].update(expiry="9999-12-31T23:59:59-14:00"),
    }
    for label, damage in cases.items():
        key = label.strip()
        broken = json.loads(json.dumps(doc))
        damage(broken)
        cycles, errors = parse_cycles(json.dumps(broken).encode(), worlds=list(_KEYS))
        world = next(w for w, k in _KEYS.items() if k == key)
        assert set(cycles) == set(_KEYS) - {world}, label
        assert len(errors) == 1 and errors[0].startswith(key), errors
        assert cycles == {
            w: s
            for w, s in parse_cycles(captured(CAPTURE), worlds=list(_KEYS))[0].items()
            if w != world
        }


def test_every_world_is_read_unless_a_list_is_given(captured):
    cycles, errors = parse_cycles(captured(CAPTURE))
    assert set(cycles) == set(_KEYS) | {"duviri"} and errors == []
    only, none = parse_cycles(captured(CAPTURE), worlds=["vallis"])
    assert only == {"vallis": cycles["vallis"]} and none == []
    # A feed without Duviri (as a copy from before it) lists it, nothing else is lost.
    doc = json.loads(captured(CAPTURE))
    del doc["duviriCycle"]
    rest, errors = parse_cycles(json.dumps(doc).encode())
    assert set(rest) == set(_KEYS)
    assert errors == ["duviriCycle missing or malformed"]


def test_duviri_moods_from_the_recording(captured):
    records = json.loads(DUVIRI_FIXTURE.read_bytes())["records"]
    assert [r["mood"] for r in records] == ["joy", "anger", "envy", "sorrow", "fear"]
    for record in records:
        body = json.dumps({"duviriCycle": record["duviriCycle"]}).encode()
        cycles, errors = parse_cycles(body, worlds=["duviri"])
        assert errors == []
        assert cycles["duviri"].state == record["mood"]
        assert cycles["duviri"].expiry == datetime.fromisoformat(
            record["duviriCycle"]["expiry"].replace("Z", "+00:00")
        )


def test_location_and_names(captured):
    data = captured(CAPTURE)
    assert parse_baro_location(data) == (
        datetime(2026, 10, 23, 13, 0, tzinfo=UTC),
        "Strata Relay (Earth)",
    )
    names = parse_inventory_names(data)
    assert len(names) == 56
    assert (
        names["/Lotus/StoreItems/Upgrades/Skins/Armor/EvilBaroArmour/EvilBaroArmourA"]
        == "Evil Baro Armour A"
    )
    assert len(parse_item_names(captured("wfcd_items_names.json"))) == 17_934


def test_baro_away_and_missing(captured):
    doc = json.loads(captured(CAPTURE))
    del doc["voidTrader"]["inventory"]
    assert parse_inventory_names(json.dumps(doc).encode()) == {}
    assert parse_baro_location(json.dumps(doc).encode()) is not None
    del doc["voidTrader"]["location"]
    assert parse_baro_location(json.dumps(doc).encode()) is None
    del doc["voidTrader"]
    assert parse_baro_location(json.dumps(doc).encode()) is None
    assert parse_inventory_names(json.dumps(doc).encode()) == {}


def test_item_names_skips_incomplete_and_rejects_non_list(captured):
    raw = captured("wfcd_items_names.json")
    baseline = parse_item_names(raw)
    items = json.loads(raw)
    no_name = {k: v for k, v in items[0].items() if k != "name"}
    no_unique = {k: v for k, v in items[1].items() if k != "uniqueName"}
    polluted = [*items, no_name, no_unique, items[2]["name"]]
    assert parse_item_names(json.dumps(polluted).encode()) == baseline
    assert len(baseline) == 17_934
    with pytest.raises(WorldStateParseError):
        parse_item_names(captured("wfcd_pc_baro_present.json"))
    with pytest.raises(WorldStateParseError):
        parse_item_names(b"<html>")


def test_non_object_top_level_raises(captured):
    real_list = captured("wfcd_items_names.json")
    for parser in (parse_cycles, parse_baro_location, parse_inventory_names):
        with pytest.raises(WorldStateParseError):
            parser(real_list)
