import json
from datetime import UTC, datetime

import pytest

from amir.worldstate.official import (
    AlertReward,
    OfficialAlert,
    WorldStateParseError,
    parse_alerts,
)
from amir.worldstate.wfcd import AlertText, parse_alert_texts, parse_item_names

TODAY = "../2026-11-30/official_alerts_today.json"
OLD_WFCD = "../2026-11-30/wfcd_alerts_2024-11-18.json"
TODAY_WFCD = "../2026-11-30/wfcd_alerts_today.json"
NYX = "../2026-11-30/official_alerts_2024-12-12_nyx.json"
DAGATH = "../2026-11-30/official_alerts_2026-01-14_dagath.json"
UNTAGGED = "../2026-11-30/official_alerts_2025-01_untagged.json"
GIFT = "/Lotus/Types/Items/MiscItems/"


def test_today_four_alerts(captured):
    alerts, skipped = parse_alerts(captured(TODAY))
    assert skipped == ()
    assert [a.id for a in alerts] == [
        "6ae391d00626089aa60f1071",
        "6ae3922e1fd7fa768c07b109",
        "6b07efcb98f2dd94c70e60d1",
        "6b07f0276712bc27000ecd4b",
    ]
    assert {a.tag for a in alerts} == {"LotusGift"}
    assert alerts[0] == OfficialAlert(
        id="6ae391d00626089aa60f1071",
        tag="LotusGift",
        activation=datetime(2026, 11, 16, 19, 0, tzinfo=UTC),
        expiry=datetime(2026, 11, 30, 19, 0, tzinfo=UTC),
        mission_type="MT_TERRITORY",
        node="SolNode147",
        credits=10000,
        rewards=(AlertReward(GIFT + "UtilityUnlocker", 1),),
    )
    assert alerts[1].rewards == (AlertReward(GIFT + "WeaponUtilityUnlocker", 2),)
    assert alerts[2].rewards == (AlertReward(GIFT + "Forma", 1),)
    assert alerts[2].mission_type == "MT_SURVIVAL"
    assert alerts[2].expiry == datetime(2026, 11, 30, 20, 0, tzinfo=UTC)
    assert alerts[3].node == "SolNode706"


def test_nyx_four_alerts(captured):
    alerts, _ = parse_alerts(captured(NYX))
    assert len(alerts) == 4
    assert all(a.credits == 10000 and len(a.rewards) == 1 for a in alerts)
    assert alerts[0].rewards == (
        AlertReward("/Lotus/Types/Recipes/WarframeRecipes/NyxSystemsBlueprint", 1),
    )


def test_dagath_items_count_one(captured):
    (alert,) = parse_alerts(captured(DAGATH)).alerts
    assert alert.expiry - alert.activation == (
        datetime(2026, 2, 18, 19, 0, tzinfo=UTC) - datetime(2026, 1, 14, 19, 0, tzinfo=UTC)
    )
    assert (alert.expiry - alert.activation).total_seconds() == 840 * 3600
    assert alert.rewards == (
        AlertReward("/Lotus/StoreItems/Types/Recipes/WarframeRecipes/DagathBlueprint", 1),
    )


def test_untagged_five(captured):
    alerts, _ = parse_alerts(captured(UNTAGGED))
    assert len(alerts) == 5
    assert {a.tag for a in alerts} == {None}
    assert sorted(a.credits for a in alerts) == [10000, 30000, 30000, 30000, 30000]
    assert all(a.rewards and a.rewards[0].count == 1 for a in alerts)


def test_one_bad_alert_among_nyx_is_reported(captured):
    doc = json.loads(captured(NYX))
    bad = doc["Alerts"][1]["_id"]["$oid"]
    del doc["Alerts"][1]["Expiry"]
    alerts, skipped = parse_alerts(json.dumps(doc).encode())
    assert len(alerts) == 3
    assert skipped == (f"{bad}: no Expiry",)


def test_only_what_an_alert_cannot_do_without_skips_it(captured):
    """Injected faults: without its end one is skipped, with a reason; without its place or a
    reward's count one is read all the same."""
    doc = json.loads(captured(TODAY))
    del doc["Alerts"][0]["MissionInfo"]["location"]
    doc["Alerts"][1]["Expiry"] = {"$date": "nope"}
    doc["Alerts"][2] = "not an alert"
    doc["Alerts"][3]["MissionInfo"]["missionReward"]["countedItems"] = [{"ItemType": "x"}]
    alerts, skipped = parse_alerts(json.dumps(doc).encode())
    assert [a.id for a in alerts] == ["6ae391d00626089aa60f1071", "6b07f0276712bc27000ecd4b"]
    assert alerts[0].node == "" and alerts[0].mission_type == "MT_TERRITORY"
    assert alerts[1].rewards == (AlertReward("x", 1),)
    assert skipped == (
        "6ae3922e1fd7fa768c07b109: malformed (WorldStateParseError)",
        "entry: malformed (TypeError)",
    )


@pytest.mark.parametrize("what", ["_id", "Activation", "Expiry"])
def test_the_reason_names_what_is_missing(captured, what):
    doc = json.loads(captured(TODAY))
    gone = doc["Alerts"][0].pop(what)
    who = "entry" if what == "_id" else doc["Alerts"][0]["_id"]["$oid"]
    assert parse_alerts(json.dumps(doc).encode()).skipped == (f"{who}: no {what}",)
    assert gone


@pytest.mark.parametrize("extra", ["NewField", "Tau", "missionReward"])
def test_fields_nobody_knows_are_ignored(captured, extra):
    """Injected."""
    plain = parse_alerts(captured(NYX))
    doc = json.loads(captured(NYX))
    for entry in doc["Alerts"]:
        entry[extra] = {"a": [1, {"b": None}]}
        entry["MissionInfo"]["New" + extra] = "x"
        entry["MissionInfo"]["missionReward"]["xp"] = [5]
    assert parse_alerts(json.dumps(doc).encode()) == plain


@pytest.mark.parametrize("entries", [[], [{}], [None, "", {}, 0, []]])
def test_an_entry_with_nothing_in_it_is_no_reward(captured, entries):
    """Injected: only what is there and cannot be read is a reward without a name."""
    doc = json.loads(captured(TODAY))
    doc["Alerts"][0]["MissionInfo"]["missionReward"]["countedItems"] = entries
    assert parse_alerts(json.dumps(doc).encode()).alerts[0].rewards == ()


def test_an_entry_that_cannot_be_read_is_a_reward_without_a_name(captured):
    """Injected."""
    doc = json.loads(captured(TODAY))
    odd = [{"Thing": "/L/Bloom"}, 5, ["/L/Bloom"], {"ItemType": {}, "ItemCount": 3}]
    doc["Alerts"][0]["MissionInfo"]["missionReward"]["countedItems"] = odd
    rewards = parse_alerts(json.dumps(doc).encode()).alerts[0].rewards
    assert rewards == (
        AlertReward("", 1),
        AlertReward("", 1),
        AlertReward("", 1),
        AlertReward("", 3),
    )


def test_an_id_of_plain_text_is_an_id(captured):
    """Injected: today's ids are objects that hold one."""
    doc = json.loads(captured(DAGATH))
    doc["Alerts"][0]["_id"] = "abc"
    ((alert,), skipped) = parse_alerts(json.dumps(doc).encode())
    assert (alert.id, skipped) == ("abc", ())


def test_the_whole_feed_survives_an_entry_that_raises_anything(captured, monkeypatch):
    """A bug that one entry sets off (injected): it is skipped and listed, the rest is read."""
    from amir.worldstate import official

    real = official._alert

    def broken(entry):
        if entry["_id"]["$oid"] == "6ae3922e1fd7fa768c07b109":
            raise RecursionError("bug")
        return real(entry)

    monkeypatch.setattr(official, "_alert", broken)
    alerts, skipped = parse_alerts(captured(TODAY))
    assert len(alerts) == 3
    assert skipped == ("6ae3922e1fd7fa768c07b109: malformed (RecursionError)",)


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"Alerts": 3}', b"{}"])
def test_whole_document_errors(body):
    with pytest.raises(WorldStateParseError):
        parse_alerts(body)


def test_wfcd_texts(captured):
    texts = parse_alert_texts(captured(TODAY_WFCD))
    assert set(texts) == {a.id for a in parse_alerts(captured(TODAY)).alerts}
    assert texts["6b07efcb98f2dd94c70e60d1"] == AlertText(
        place="V Prime (Venus)", mission="Survival", rewards={GIFT + "Forma": "Forma"}
    )
    assert texts["6ae3922e1fd7fa768c07b109"].rewards == {
        GIFT + "WeaponUtilityUnlocker": "Exilus Weapon Adapter"
    }
    assert texts["6ae391d00626089aa60f1071"].place == "Cinxia (Ceres)"


def test_wfcd_texts_skip_bad_and_reject_bad_document(captured):
    doc = json.loads(captured(TODAY_WFCD))
    del doc["alerts"][0]["mission"]["node"]
    doc["alerts"][1] = 5
    doc["alerts"][2]["mission"]["reward"]["items"] = [{"uniqueName": "/p", "type": "Thing"}]
    doc["alerts"][3]["mission"]["reward"]["countedItems"] = [3]
    texts = parse_alert_texts(json.dumps(doc).encode())
    assert set(texts) == {
        "6ae391d00626089aa60f1071",
        "6b07efcb98f2dd94c70e60d1",
        "6b07f0276712bc27000ecd4b",
    }
    assert texts["6ae391d00626089aa60f1071"] == AlertText(
        "", "Interception", {GIFT + "UtilityUnlocker": "Exilus Warframe Adapter"}
    )
    assert texts["6b07f0276712bc27000ecd4b"].rewards == {}
    assert texts["6b07efcb98f2dd94c70e60d1"].rewards["/p"] == "Thing"
    for body in (b"[]", b'{"alerts": {}}', b"{}", b"nope"):
        with pytest.raises(WorldStateParseError):
            parse_alert_texts(body)


def test_wfcd_texts_without_unique_names(captured):
    texts = parse_alert_texts(captured(OLD_WFCD))
    assert len(texts) == 3
    assert texts["67362ecb4fd6df38d002fae9"].place == "Gaia (Earth)"
    assert texts["67362ecb4fd6df38d002fae9"].mission == "Interception"
    assert texts["67362f4e50bcbfed3a0e9b2c"].place == "Elara (Jupiter)"
    assert all(t.rewards == {} for t in texts.values())


def test_wfcd_reward_shapes(captured):
    doc = json.loads(captured(TODAY_WFCD))
    reward = doc["alerts"][0]["mission"]["reward"]
    reward["items"] = [
        "/Lotus/StoreItems/X",
        {"uniqueName": "/Y", "type": "Why"},
        {"uniqueName": "/Z"},
        {"uniqueName": "/W", "type": ""},
        7,
        {"type": "z"},
    ]
    reward["countedItems"] = {"not": "a list"}
    doc["alerts"][1]["mission"]["reward"] = "nope"
    texts = parse_alert_texts(json.dumps(doc).encode())
    assert texts["6ae391d00626089aa60f1071"].rewards == {"/Y": "Why"}
    assert texts["6ae3922e1fd7fa768c07b109"].rewards == {}


def test_wfcd_texts_of_which_nothing_can_be_read_are_not_listed(captured):
    """Injected: an alert without a mission, and one without an id."""
    doc = json.loads(captured(TODAY_WFCD))
    doc["alerts"][0]["mission"] = None
    del doc["alerts"][1]["id"]
    assert set(parse_alert_texts(json.dumps(doc).encode())) == {
        "6b07efcb98f2dd94c70e60d1",
        "6b07f0276712bc27000ecd4b",
    }


def test_wfcd_reward_names_are_taken_from_either_field(captured):
    """The feed gives each name twice; one of them is taken out (injected)."""
    whole = parse_alert_texts(captured(TODAY_WFCD))
    for field in ("type", "key"):
        doc = json.loads(captured(TODAY_WFCD))
        for entry in doc["alerts"]:
            for reward in entry["mission"]["reward"]["countedItems"]:
                del reward[field]
        assert parse_alert_texts(json.dumps(doc).encode()) == whole


@pytest.mark.parametrize("odd", [None, 5, {}, "", [], ["x"], {"a": 1}, "\ud800"])
def test_an_odd_entry_of_the_item_list_costs_only_itself(captured, odd):
    """Injected: whatever is in one entry, every other name is there."""
    whole = json.loads(captured("../2026-11-30/items_alert_names.json"))
    names = parse_item_names(json.dumps(whole).encode())
    doc = [odd, {**whole[0], "name": odd}, {**whole[1], "uniqueName": odd}, *whole[2:]]
    read = parse_item_names(json.dumps(doc).encode())
    assert read == {e["uniqueName"]: names[e["uniqueName"]] for e in whole[2:]}


@pytest.mark.parametrize("name", [TODAY_WFCD, OLD_WFCD])
def test_no_reward_text_is_a_path(captured, name):
    texts = parse_alert_texts(captured(name))
    assert texts
    for text in texts.values():
        assert not any(v.startswith("/Lotus") for v in text.rewards.values())
