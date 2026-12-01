import json
from pathlib import Path

import pytest

from amir.alerts.names import MISSION_NAMES, is_garbled, mission_text, node_text, reward_text
from amir.baro.names import ItemNameIndex
from amir.worldstate.official import AlertReward, parse_alerts
from amir.worldstate.wfcd import AlertText, parse_alert_texts, parse_item_names

CAPTURED = Path(__file__).parent.parent / "fixtures" / "captured" / "2026-11-30"
STORE = "/Lotus/StoreItems"

# Every reward path of every alert in the archived history, and the name a player knows it by.
EXPECTED = {
    "/Lotus/Types/Gameplay/Duviri/Resource/DuviriFractalItem": "Rune Marrow",
    "/Lotus/Types/Items/MiscItems/Forma": "Forma",
    "/Lotus/Types/Items/MiscItems/FormaUmbra": "Umbra Forma",
    "/Lotus/Types/Recipes/WarframeRecipes/NyxSystemsBlueprint": "Nyx Systems Blueprint",
    "/Lotus/Types/Recipes/WarframeRecipes/NyxHelmetBlueprint": "Nyx Neuroptics Blueprint",
    "/Lotus/Types/Recipes/WarframeRecipes/NyxBlueprint": "Nyx Blueprint",
    "/Lotus/Types/Recipes/WarframeRecipes/NyxChassisBlueprint": "Nyx Chassis Blueprint",
    f"{STORE}/Upgrades/Mods/Pistol/DualStat/CorruptedFireRateDamagePistol": "Anemic Agility",
    f"{STORE}/Types/StoreItems/AvatarImages/Seasonal/AvatarImageCNY2025SnakeGlyphA": (
        "Giving Snake Glyph"
    ),
    f"{STORE}/Upgrades/Mods/Pistol/DualStat/CorruptedCritChanceFireRatePistol": (
        "Creeping Bullseye"
    ),
    f"{STORE}/Upgrades/Mods/Pistol/DualStat/CorruptedCritDamagePistol": "Hollow Point",
    f"{STORE}/Upgrades/Mods/Randomized/RawRifleRandomMod": "Rifle Riven Mod",
    "/Lotus/Types/Items/MiscItems/RivenIdentifier": "Veiled Riven Cipher",
    f"{STORE}/Upgrades/Mods/Pistol/DualStat/CorruptedDamageRecoilPistol": "Magnum Force",
    "/Lotus/Types/Gameplay/JadeShadows/Resources/AscensionEventResourceItem": "Volatile Motes",
    "/Lotus/Types/Items/SyndicateDogTags/UniversalSyndicateDogTag": "Universal Medallion",
    "/Lotus/Types/Items/MiscItems/OrokinCatalyst": "Orokin Catalyst",
    "/Lotus/Types/Items/MiscItems/OrokinReactor": "Orokin Reactor",
    f"{STORE}/Types/Recipes/Components/OrokinReactorBlueprint": "Orokin Reactor Blueprint",
    f"{STORE}/Types/Recipes/Components/OrokinCatalystBlueprint": "Orokin Catalyst Blueprint",
    f"{STORE}/Upgrades/Mods/Randomized/RawMeleeRandomMod": "Melee Riven Mod",
    "/Lotus/Types/Items/MiscItems/WaterFightBucks": "Nakak Pearls",
    f"{STORE}/Types/Items/ShipDecos/Plushies/Plushy2021QTCC": "Conquera Kuaka Floof",
    f"{STORE}/Types/Items/ShipDecos/Plushies/Plushy2022QTCC": "Conquera Sawgaw Floof",
    f"{STORE}/Types/Items/ShipDecos/Plushies/PlushyVirminkQTCC": "Conquera Virmink Floof",
    f"{STORE}/Types/Recipes/WarframeRecipes/DagathBlueprint": "Dagath Blueprint",
    "/Lotus/Types/Gameplay/Events/RoadToTauEvent/RoadToTauEventResource": "Moonflesh",
}


@pytest.fixture(scope="module")
def index():
    data = (CAPTURED / "items_alert_names.json").read_bytes()
    return ItemNameIndex(parse_item_names(data))


@pytest.fixture(scope="module")
def history():
    alerts, skipped = parse_alerts((CAPTURED / "official_alerts_reward_types.json").read_bytes())
    assert skipped == ()
    return alerts


def test_history_holds_every_expected_reward_type(history):
    seen = {r.item_type for a in history for r in a.rewards}
    assert seen == set(EXPECTED)


@pytest.mark.parametrize("path,shown", EXPECTED.items(), ids=lambda v: v.rsplit("/", 1)[-1])
def test_each_reward_type_gets_its_name(index, path, shown):
    assert reward_text(AlertReward(path, 1), None, index) == shown


def test_no_reward_in_history_is_garbled_or_a_path(index, history):
    for alert in history:
        for reward in alert.rewards:
            shown = reward_text(reward, None, index)
            assert not is_garbled(shown, reward.item_type), shown
            assert "/" not in shown
            expected = EXPECTED[reward.item_type]
            assert shown == (expected if reward.count == 1 else f"{reward.count}x {expected}")


def test_counts(index):
    forma = "/Lotus/Types/Items/MiscItems/Forma"
    assert reward_text(AlertReward(forma, 3), None, index) == "3x Forma"
    assert reward_text(AlertReward(forma, 1), None, index) == "Forma"
    nyx = "/Lotus/Types/Recipes/WarframeRecipes/NyxHelmetBlueprint"
    assert reward_text(AlertReward(nyx, 2), None, index) == "2x Nyx Neuroptics Blueprint"


def test_two_item_alert_from_history(index, history):
    two = [a for a in history if len(a.rewards) > 1]
    assert two
    for alert in two:
        names = [reward_text(r, None, index) for r in alert.rewards]
        assert len(set(names)) == len(names)
        assert all(names)


def test_community_name_comes_first(index):
    wfcd = parse_alert_texts((CAPTURED / "wfcd_alerts_today.json").read_bytes())
    text = wfcd["6ae391d00626089aa60f1071"]
    path = next(iter(text.rewards))
    reward = AlertReward(path, 2)
    assert reward_text(reward, text, index) == f"2x {text.rewards[path]}"
    odd = AlertText(text.place, text.mission, {path: "Community Wording"})
    assert reward_text(AlertReward(path, 1), odd, index) == "Community Wording"
    store = AlertReward(path.replace("/Lotus/", f"{STORE}/", 1), 1)
    assert reward_text(store, odd, index) == "Community Wording"


def test_community_name_that_is_garbled_or_a_path_is_not_shown(index):
    path = f"{STORE}/Types/Recipes/Components/OrokinReactorBlueprint"
    for bad in ("Orokinreactorblueprint", "/Lotus/Types/Foo", ""):
        text = AlertText("", "", {path: bad})
        assert reward_text(AlertReward(path, 1), text, index) == "Orokin Reactor Blueprint"


def test_missing_from_everywhere_falls_back_to_words(index):
    path = "/Lotus/Types/Items/MiscItems/SomethingNeverSeenBefore"
    assert reward_text(AlertReward(path, 1), None, index) == "Something Never Seen Before"
    # Nothing to name it by: the card says so in its own words.
    assert reward_text(AlertReward("", 1), None, index) == ""


def test_helmet_becomes_neuroptics_only_in_warframe_parts(index):
    plain = "/Lotus/Types/Items/MiscItems/HelmetCrate"
    assert reward_text(AlertReward(plain, 1), None, index) == "Helmet Crate"
    part = "/Lotus/Types/Recipes/WarframeRecipes/MesaHelmetBlueprint"
    assert reward_text(AlertReward(part, 1), None, index) == "Mesa Neuroptics Blueprint"
    # the item list's own wording for the same part is kept, never re-guessed
    limbo = "/Lotus/Types/Keys/LimboQuest/LimboHelmetTheorem"
    assert reward_text(AlertReward(limbo, 1), None, index) == "Limbo Neuroptics Theorem"


def test_is_garbled():
    code = "/Lotus/Types/Recipes/Components/OrokinReactorBlueprint"
    assert is_garbled("Orokinreactorblueprint", code)
    assert is_garbled("OROKINREACTORBLUEPRINT", code)
    assert not is_garbled("Orokin Reactor Blueprint", code)
    assert not is_garbled("Forma", "/Lotus/Types/Items/MiscItems/Forma")
    assert not is_garbled("Rune Marrow", "/Lotus/Types/Gameplay/Duviri/Resource/DuviriFractalItem")
    assert is_garbled("", code)


def test_nodes_today(index):
    wfcd = parse_alert_texts((CAPTURED / "wfcd_alerts_today.json").read_bytes())
    alerts, _ = parse_alerts((CAPTURED / "official_alerts_today.json").read_bytes())
    shown = [node_text(a.node, wfcd.get(a.id), index) for a in alerts]
    assert shown == [
        "Cinxia (Ceres)",
        "Valefor (Europa)",
        "V Prime (Venus)",
        "Horend (Deimos)",
    ]
    assert node_text("SolNode147", None, index) == "Cinxia"


def test_every_node_in_history_is_named_without_a_path(index, history):
    for alert in history:
        shown = node_text(alert.node, None, index)
        assert shown and "/" not in shown
        assert shown != alert.node, alert.node


def test_a_node_nobody_knows_is_never_shown_as_its_code(index):
    assert node_text("SolNode99999", None, index) == ""
    assert node_text("SolNode147", AlertText("/Lotus/x", "", {}), index) == "Cinxia"


# Names the community feed gave for the codes in today's capture (wfcd_alerts_today.json).
FROM_FEED = {
    "MT_TERRITORY": "Interception",
    "MT_EXCAVATE": "Excavation",
    "MT_SURVIVAL": "Survival",
    "MT_CAPTURE": "Capture",
}
# The other codes of the history, from the community feed's published table.
FROM_GAME = {
    "MT_DEFENSE": "Defense",
    "MT_MOBILE_DEFENSE": "Mobile Defense",
    "MT_EXTERMINATION": "Extermination",
    "MT_SABOTAGE": "Sabotage",
    "MT_RESCUE": "Rescue",
    "MT_ARTIFACT": "Disruption",
    "MT_HIVE": "Hive",
    "MT_INTEL": "Spy",
    "MT_RETRIEVAL": "Hijack",
    "MT_EVACUATION": "Defection",
}


def test_feed_names_match_the_table(history):
    official, _ = parse_alerts((CAPTURED / "official_alerts_today.json").read_bytes())
    texts = parse_alert_texts((CAPTURED / "wfcd_alerts_today.json").read_bytes())
    for alert in official:
        assert FROM_FEED[alert.mission_type] == texts[alert.id].mission
        assert mission_text(alert.mission_type, None) == texts[alert.id].mission


def test_every_mission_code_in_history_is_named(history):
    codes = {a.mission_type for a in history}
    assert codes == set(FROM_FEED) | set(FROM_GAME)
    for code in codes:
        assert mission_text(code, None) == {**FROM_FEED, **FROM_GAME}[code]


def test_mission_feed_wins_then_words():
    assert mission_text("MT_CAPTURE", AlertText("", "Community Capture", {})) == "Community Capture"
    assert mission_text("MT_CAPTURE", AlertText("", "", {})) == "Capture"
    assert mission_text("MT_SOME_NEW_THING", None) == "Some New Thing"
    assert mission_text("", None) == ""
    assert mission_text("MT_CAPTURE", AlertText("", "/Lotus/x", {})) == "Capture"


def test_archived_feed_without_unique_names_still_names_missions():
    texts = parse_alert_texts((CAPTURED / "wfcd_alerts_2024-11-18.json").read_bytes())
    assert {t.mission for t in texts.values()} == {"Interception", "Survival", "Disruption"}


def test_mission_table_equals_the_published_one():
    published = json.loads((CAPTURED / "wfcd_mission_types.json").read_bytes())
    assert len(published) == 28
    assert MISSION_NAMES == {code: entry["value"] for code, entry in published.items()}


def test_count_zero_or_less_shows_the_name_alone(index):
    forma = "/Lotus/Types/Items/MiscItems/Forma"
    assert reward_text(AlertReward(forma, 0), None, index) == "Forma"
    assert reward_text(AlertReward(forma, -2), None, index) == "Forma"


def test_feed_names_are_tidied(index):
    forma = "/Lotus/Types/Items/MiscItems/Forma"
    text = AlertText("Cinxia\n  (Ceres) ", " Inter\tception\n", {forma: "  Odd \n Name "})
    assert reward_text(AlertReward(forma, 1), text, index) == "Odd Name"
    assert node_text("SolNode147", text, index) == "Cinxia (Ceres)"
    assert mission_text("MT_CAPTURE", text) == "Inter ception"
    blank = AlertText(" \n ", "\t", {forma: "  \n"})
    assert reward_text(AlertReward(forma, 1), blank, index) == "Forma"
    assert node_text("SolNode147", blank, index) == "Cinxia"
    assert mission_text("MT_CAPTURE", blank) == "Capture"
