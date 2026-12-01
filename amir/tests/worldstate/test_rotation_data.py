import json
from datetime import UTC, datetime

import pytest

from amir.worldstate.official import CircuitWeek, WorldStateParseError, parse_circuit
from amir.worldstate.wfcd import SteelPath, next_reward, parse_steel_path

CIRCUIT = "../2026-11-30/circuit_2026-11-30.json"
STEEL = "../2026-11-30/wfcd_steelpath_2026-11-30.json"
START = datetime(2026, 11, 30, tzinfo=UTC)
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def test_circuit_today(captured):
    week = parse_circuit(captured(CIRCUIT), NOW)
    assert week == CircuitWeek(
        activation=START,
        expiry=datetime(2026, 12, 7, tzinfo=UTC),
        normal=("Excalibur", "Trinity", "Ember"),
        hard=("Torid", "DualToxocyst", "DualIchor", "Miter", "Atomos"),
    )


def _two_weeks(captured) -> dict:
    doc = json.loads(captured(CIRCUIT))
    old = json.loads(json.dumps(doc["EndlessXpSchedule"][0]))
    for key in ("Activation", "Expiry"):
        old[key]["$date"]["$numberLong"] = str(int(old[key]["$date"]["$numberLong"]) - 604_800_000)
    old["CategoryChoices"][0]["Choices"] = ["Mag"]
    doc["EndlessXpSchedule"].insert(0, old)
    return doc


def test_circuit_picks_newest_started_else_first(captured):
    doc = _two_weeks(captured)
    body = json.dumps(doc).encode()
    assert parse_circuit(body, NOW).normal == ("Excalibur", "Trinity", "Ember")
    assert parse_circuit(body, datetime(2026, 11, 30, tzinfo=UTC)).activation == START
    assert parse_circuit(body, datetime(2026, 11, 25, tzinfo=UTC)).normal == ("Mag",)
    before = datetime(2020, 1, 1, tzinfo=UTC)
    assert parse_circuit(body, before).normal == ("Mag",)


def test_circuit_skips_a_bad_entry_and_keeps_the_good(captured):
    doc = _two_weeks(captured)
    doc["EndlessXpSchedule"].append({"Activation": 5})
    doc["EndlessXpSchedule"].insert(0, "junk")
    assert parse_circuit(json.dumps(doc).encode(), NOW).normal == ("Excalibur", "Trinity", "Ember")


def test_circuit_empty_and_errors(captured):
    assert parse_circuit(b'{"EndlessXpSchedule": []}', NOW) is None
    for body in (b"nope", b"[]", b"{}", b'{"EndlessXpSchedule": 1}'):
        with pytest.raises(WorldStateParseError):
            parse_circuit(body, NOW)
    doc = json.loads(captured(CIRCUIT))
    doc["EndlessXpSchedule"][0]["CategoryChoices"] = [{"Category": "EXC_NORMAL"}]
    week = parse_circuit(json.dumps(doc).encode(), NOW)  # a week that lists nothing
    assert (week.activation, week.normal, week.hard, week.unknown) == (START, (), (), ())
    doc["EndlessXpSchedule"][0] = 3
    with pytest.raises(WorldStateParseError):
        parse_circuit(json.dumps(doc).encode(), NOW)


def test_steel_path_today(captured):
    steel = parse_steel_path(captured(STEEL))
    assert isinstance(steel, SteelPath)
    assert steel.activation == START
    assert (steel.name, steel.cost) == ("3x Forma", 75)
    assert len(steel.rotation) == 8
    assert steel.rotation[0] == ("Umbra Forma Blueprint", 150)
    assert next_reward(steel) == ("Zaw Riven Mod", 75)


def test_steel_path_next_wraps_and_misses(captured):
    steel = parse_steel_path(captured(STEEL))
    last = steel.rotation[-1]
    wrapped = SteelPath(steel.activation, last[0], last[1], steel.rotation)
    assert next_reward(wrapped) == steel.rotation[0]
    assert next_reward(SteelPath(steel.activation, "Nothing", 1, steel.rotation)) is None
    assert next_reward(SteelPath(steel.activation, "x", 1, ())) is None


def test_steel_path_absent_and_errors(captured):
    assert parse_steel_path(b"{}") is None
    assert parse_steel_path(b'{"steelPath": null}') is None
    doc = json.loads(captured(STEEL))
    doc["steelPath"]["currentReward"] = {"cost": 75}
    for bad in (doc, {"steelPath": {"currentReward": {"name": "a", "cost": 1}, "activation": "?"}}):
        with pytest.raises(WorldStateParseError):
            parse_steel_path(json.dumps(bad).encode())
    doc = json.loads(captured(STEEL))
    doc["steelPath"]["rotation"] = [{"name": "a", "cost": 1}, 5, {"name": "b"}]
    # Whatever cannot be read keeps its place, so "next" is never the one after.
    assert parse_steel_path(json.dumps(doc).encode()).rotation == (
        ("a", 1),
        ("", None),
        ("b", None),
    )
    for body in (b"nope", b"[]"):
        with pytest.raises(WorldStateParseError):
            parse_steel_path(body)
