"""The Archon Hunt and Descendia in the weekly post: the Archon by the
color of the shard it brings, its missions and places; Descendia's rewards as the settings word
them. Real feeds of 2026-12-09 13:10 EST; derived copies only for faults."""

import json
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from amir.baro.names import ItemNameIndex
from amir.config.settings import RotationsSettings
from amir.persona import ROTATIONS_ACRITHIS, ROTATIONS_ARCHON, ROTATIONS_DESCENDIA, ROTATIONS_TESHIN
from amir.rotations.cards import (
    archon_text,
    extra_cards,
    rotation_card,
    week_message,
    with_acrithis,
)
from amir.worldstate.official import parse_archon, parse_circuit
from amir.worldstate.wfcd import parse_archon_places, parse_steel_path

from .conftest import MINUTE, read

OFFICIAL = read("2026-12-09/official_worldstate_1310.json")
COMMUNITY = read("2026-12-09/wfcd_pc_1310.json")
NOW = datetime(2026, 12, 9, 18, 10, tzinfo=UTC)
WEEK_START = datetime(2026, 12, 7, tzinfo=UTC)  # Sunday 19:00 in New York
NIRA = (
    "Amber Archon Shard.\nSpy on Elara, Disruption on Ananke, Assassination on Themisto (Jupiter)."
)
EXAMPLE = Path(__file__).parents[2] / "config" / "amir.example.toml"
DESCENDIA = RotationsSettings.model_validate(
    tomllib.loads(EXAMPLE.read_text("utf-8"))["rotations"]
).descendia


def edited(data: bytes, change) -> bytes:
    doc = json.loads(data)
    change(doc)
    return json.dumps(doc).encode()


def test_the_official_feed_gives_the_weeks_archon():
    archon = parse_archon(OFFICIAL)
    assert archon is not None
    assert (archon.activation, archon.boss) == (WEEK_START, "SORTIE_BOSS_NIRA")
    assert archon.missions == (
        ("MT_INTEL", "SolNode100"),
        ("MT_ARTIFACT", "SolNode73"),
        ("MT_ASSASSINATION", "SolNode53"),
    )


def test_the_community_feed_gives_the_places_with_their_planet():
    places = parse_archon_places(COMMUNITY)
    assert places is not None
    assert places.activation == WEEK_START
    assert places.places == ("Elara (Jupiter)", "Ananke (Jupiter)", "Themisto (Jupiter)")


def test_the_archon_by_its_shard(index):
    assert archon_text(parse_archon(OFFICIAL), parse_archon_places(COMMUNITY), index) == NIRA


def test_without_the_community_feed_the_planet_is_left_out(index):
    text = archon_text(parse_archon(OFFICIAL), None, index)
    assert (
        text
        == "Amber Archon Shard.\nSpy on Elara, Disruption on Ananke, Assassination on Themisto."
    )


def test_the_community_feeds_other_week_gives_no_planet(index):
    other = replace(parse_archon_places(COMMUNITY), activation=datetime(2026, 11, 30, tzinfo=UTC))
    assert archon_text(parse_archon(OFFICIAL), other, index).endswith("Assassination on Themisto.")


def test_an_archon_whose_shard_is_unknown_is_left_out(index):
    """A boss no list names (injected): no guessed color."""
    archon = replace(parse_archon(OFFICIAL), boss="SORTIE_BOSS_NEWCOMER")
    assert archon_text(archon, parse_archon_places(COMMUNITY), index) is None


def test_a_mission_nobody_names_leaves_the_archon_out(index):
    archon = parse_archon(OFFICIAL)
    odd = replace(archon, missions=(("MT_SOMETHING_NEW", "SolNode100"), *archon.missions[1:]))
    assert archon_text(odd, parse_archon_places(COMMUNITY), index) is None


def test_a_place_nobody_names_leaves_the_archon_out():
    assert archon_text(parse_archon(OFFICIAL), None, ItemNameIndex({})) is None


def test_no_archon_in_the_feed_is_none():
    assert parse_archon(edited(OFFICIAL, lambda d: d.pop("LiteSorties"))) is None
    assert parse_archon_places(edited(COMMUNITY, lambda d: d.pop("archonHunt"))) is None


def test_the_message_is_the_weeks_card_then_the_archon_and_descendia_boxes(index):
    card = rotation_card(parse_circuit(OFFICIAL, NOW), parse_steel_path(COMMUNITY), index)
    archon = archon_text(parse_archon(OFFICIAL), parse_archon_places(COMMUNITY), index)
    week, hunt, descendia = week_message(card, extra_cards(archon, DESCENDIA))
    assert [f.name for f in week.fields][-1] == ROTATIONS_TESHIN
    assert (week.title, week.timestamp) == (card.title, card.timestamp)  # how it is found again
    assert (hunt.title, hunt.description) == (ROTATIONS_ARCHON, NIRA)
    assert (descendia.title, descendia.description) == (ROTATIONS_DESCENDIA, "\n".join(DESCENDIA))
    assert (week.footer, hunt.footer, descendia.footer) == (None, None, card.footer)
    assert ROTATIONS_DESCENDIA == "Descendia: The Precipice"
    assert ROTATIONS_ARCHON == "Archon Hunt"
    # Acrithis still goes into the week's card.
    later = with_acrithis(week, ["Forma"], "https://wiki.warframe.com/w/Acrithis/Current_Offerings")
    assert [f.name for f in later.fields][-2:] == [ROTATIONS_TESHIN, ROTATIONS_ACRITHIS]


def test_the_example_descendia_text():
    assert DESCENDIA == [
        "**Normal:** 3x 10,000 credits, 2,500 Endo, 50 Vosfor, 25 Ignia, 5 Maphica, Arcanes; 1 "
        "Forma, 1 Arcane Adapter.",
        "",
        "**Steel Path:** 75 Ignia, 15 Maphica, Arcanes, 25 Steel Essence, Forma, Riven Mod, "
        "Arcane Adapter, 3-day booster, 1 Catalyst, 1 Reactor, 1 Omni Forma, 1 Eidolon Lens, 1 "
        "Archon Shard (Crimson, Azure or Amber)",
    ]
    assert "\n\n**Steel Path:**" in "\n".join(DESCENDIA)  # a blank line between the two


def test_without_an_archon_or_descendia_lines_the_card_is_alone(index):
    card = rotation_card(parse_circuit(OFFICIAL, NOW), None, index)
    assert extra_cards(None, []) == []
    assert week_message(card, []) == [card]


async def test_this_weeks_post_carries_the_archon_and_descendia(rig):
    """The week of 2026-12-07 as the feeds gave it at 13:10 EST, posted by the real service."""
    settings = RotationsSettings(enabled=True, descendia=DESCENDIA)
    r = rig(NOW, settings=settings)
    await r.service.tick(
        parse_circuit(OFFICIAL, NOW),
        parse_steel_path(COMMUNITY),
        r.index,
        archon=parse_archon(OFFICIAL),
        places=parse_archon_places(COMMUNITY),
    )
    await r.worker.drain_once()

    ((_, (week, hunt, descendia)),) = r.channel.messages
    assert [f.name for f in week.fields] == ["Circuit", "Steel Path Circuit", ROTATIONS_TESHIN]
    assert (hunt.title, hunt.description) == (ROTATIONS_ARCHON, NIRA)
    assert (descendia.title, descendia.description) == (ROTATIONS_DESCENDIA, "\n".join(DESCENDIA))
    assert descendia.footer == "Amir Beckett · Weekly rotations" and week.footer is None


async def test_teshin_coming_late_keeps_the_boxes(rig):
    """Teshin not known at first: the post goes out without him after the wait, and the edit that
    adds him sends the two boxes again as they were."""
    settings = RotationsSettings(enabled=True, descendia=DESCENDIA)
    start = parse_circuit(OFFICIAL, NOW).activation
    r = rig(start + MINUTE, settings=settings)
    feeds = dict(archon=parse_archon(OFFICIAL), places=parse_archon_places(COMMUNITY))
    while not r.channel.messages:
        await r.service.tick(parse_circuit(OFFICIAL, NOW), None, r.index, **feeds)
        await r.worker.drain_once()
        r.clock.advance(300)
    ((message_id, sent),) = r.channel.messages
    assert ROTATIONS_TESHIN not in [f.name for f in sent[0].fields]

    await r.service.tick(
        parse_circuit(OFFICIAL, NOW), parse_steel_path(COMMUNITY), r.index, **feeds
    )
    ((edited_id, (week, hunt, descendia)),) = r.channel.edited
    assert edited_id == message_id
    assert [f.name for f in week.fields][-1] == ROTATIONS_TESHIN
    assert (hunt, descendia) == (sent[1], sent[2])


async def test_last_weeks_archon_is_not_shown_on_this_weeks_post(rig, caplog):
    settings = RotationsSettings(enabled=True)
    r = rig(NOW, settings=settings)
    stale = replace(parse_archon(OFFICIAL), activation=datetime(2026, 11, 30, tzinfo=UTC))
    await r.service.tick(
        parse_circuit(OFFICIAL, NOW), parse_steel_path(COMMUNITY), r.index, archon=stale
    )
    await r.worker.drain_once()
    ((_, cards),) = r.channel.messages
    assert ROTATIONS_ARCHON not in [card.title for card in cards]
