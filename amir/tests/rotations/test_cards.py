"""The weekly card, on the real weeks: exact texts, names, escaping, identity."""

import json
import re
from dataclasses import replace

import pytest

from amir.baro.names import ItemNameIndex
from amir.publishing.cards import FIELD_VALUE, MESSAGE_TOTAL, Card, message_chars
from amir.publishing.sanitize import ZWSP
from amir.rotations.cards import ROTATIONS_COLOR, rotation_card, with_teshin
from amir.worldstate.wfcd import SteelPath, next_reward, parse_steel_path

from .conftest import (
    BEFORE_CIRCUIT,
    BEFORE_STEEL,
    CIRCUIT,
    END,
    HOUR,
    OCT_CIRCUIT,
    OCT_STEEL,
    START,
    STEEL,
    archived,
)

UNTIL = "<t:1796601600:F> (<t:1796601600:R>)"
WEEKS = [(BEFORE_CIRCUIT, BEFORE_STEEL), (OCT_CIRCUIT, OCT_STEEL), (CIRCUIT, STEEL)]


def shown(card: Card) -> list[tuple[str, str]]:
    return [(f.name, f.value) for f in card.fields]


def field(card: Card, name: str) -> str:
    (value,) = (f.value for f in card.fields if f.name == name)
    return value


def test_this_week(index):
    card = rotation_card(CIRCUIT, STEEL, index)

    assert card.title == "This week's rotations"
    assert card.description == (
        f"The week's offerings, for your consideration. They stand until {UNTIL}."
    )
    assert shown(card) == [
        ("Circuit", "Excalibur, Trinity, Ember"),
        ("Steel Path Circuit", "Torid, Dual Toxocyst, Dual Ichor, Miter, Atomos"),
        ("Teshin's Steel Path reward", "3x Forma for 75 Steel Essence\nNext week: Zaw Riven Mod"),
    ]
    assert card.timestamp == START
    assert card.footer == "Amir Beckett · Weekly rotations"
    assert card.color == ROTATIONS_COLOR
    assert card.url is None and card.thumbnail_url is None
    assert not any(f.inline for f in card.fields)


def test_this_week_without_teshin(index):
    whole = rotation_card(CIRCUIT, STEEL, index)

    card = rotation_card(CIRCUIT, None, index)

    assert card == replace(whole, fields=whole.fields[:2])


def test_teshins_part_can_come_later(index):
    posted = Card.from_dict(rotation_card(CIRCUIT, None, index).to_dict())

    assert with_teshin(posted, STEEL) == rotation_card(CIRCUIT, STEEL, index)


def test_two_real_weeks_in_a_row(index):
    before, october = rotation_card(*WEEKS[0], index), rotation_card(*WEEKS[1], index)

    assert shown(before) == [
        ("Circuit", "Hydroid, Mirage, Limbo"),
        ("Steel Path Circuit", "Dera, Cestra, Okina, Sybaris, Sicarus"),
        (
            "Teshin's Steel Path reward",
            "30,000 Endo for 150 Steel Essence\nNext week: Rifle Riven Mod",
        ),
    ]
    assert shown(october) == [
        ("Circuit", "Mesa, Chroma, Atlas"),
        ("Steel Path Circuit", "Vectis, Stug, Ballistica, Destreza, Obex"),
        (
            "Teshin's Steel Path reward",
            "Rifle Riven Mod for 75 Steel Essence\nNext week: Shotgun Riven Mod",
        ),
    ]
    # What was said for next week came true.
    assert next_reward(BEFORE_STEEL)[0] == OCT_STEEL.name


def test_a_post_has_one_identity_and_no_other_week_shares_it(index):
    whole = [rotation_card(c, s, index).identity() for c, s in WEEKS]
    bare = [rotation_card(c, None, index).identity() for c, _ in WEEKS]

    assert whole == bare
    assert len(set(whole)) == 3
    assert {i[0] for i in whole} == {"This week's rotations"}
    assert [i[2] for i in whole] == [
        "2026-10-19T00:00:00+00:00",
        "2026-10-26T00:00:00+00:00",
        "2026-11-30T00:00:00+00:00",
    ]


@pytest.mark.parametrize("circuit,steel", WEEKS)
def test_times_are_discord_timestamps_only_whatever_the_season(index, circuit, steel):
    """In October the week changes at 20:00 in New York, in November at 19:00."""
    card = rotation_card(circuit, steel, index)
    text = "\n".join([card.title, card.description, *(f.value for f in card.fields)])
    stamps = re.findall(r"<t:(\d+):[FR]>", text)

    assert stamps == [str(int(circuit.expiry.timestamp()))] * 2
    rest = re.sub(r"<t:\d+:[FR]>", "", text)
    assert not re.search(r"\d:\d|\b(UTC|ET|EST|EDT|AM|PM|am|pm|o'clock|Monday|Sunday)\b", rest)


@pytest.mark.parametrize("circuit,steel", [*WEEKS, (CIRCUIT, None)])
def test_the_card_is_plain_text(index, circuit, steel):
    card = rotation_card(circuit, steel, index)
    text = "\n".join(
        [card.title, card.description, card.footer, *(n + v for n, v in shown(card))]
    ).replace("·", "")  # the footer's, as on every card of his

    assert text.isascii() and " - " not in text and "--" not in text


# --- Teshin ------------------------------------------------------------------------------------


def test_next_week_starts_the_list_again_after_the_last_one(index):
    """A real week: on 2025-04-24 Teshin was at the end of his list."""
    (copy,) = (c for c in archived() if c["copy"] == "w_20250424032655")
    steel = parse_steel_path(_body(copy))
    assert steel.rotation[-1][0] == steel.name == "Shotgun Riven Mod"

    card = with_teshin(rotation_card(CIRCUIT, None, index), steel)

    assert field(card, "Teshin's Steel Path reward") == (
        "Shotgun Riven Mod for 75 Steel Essence\nNext week: Umbra Forma Blueprint"
    )


@pytest.mark.parametrize("rotation", [(), STEEL.rotation[4:]])
def test_next_week_is_left_out_if_it_is_unknown(index, rotation):
    """No real feed has lacked this week's reward in its list (injected fault)."""
    card = rotation_card(CIRCUIT, replace(STEEL, rotation=rotation), index)

    assert field(card, "Teshin's Steel Path reward") == "3x Forma for 75 Steel Essence"


def test_a_next_week_without_a_name_is_left_out(index):
    """No real feed has shown a blank name (injected fault)."""
    rotation = tuple(
        (" ", 1) if name == "Zaw Riven Mod" else (name, c) for name, c in STEEL.rotation
    )
    card = rotation_card(CIRCUIT, replace(STEEL, rotation=rotation), index)

    assert field(card, "Teshin's Steel Path reward") == "3x Forma for 75 Steel Essence"


def test_a_cost_in_thousands_is_grouped(index):
    """No real reward costs that much (injected fault)."""
    card = rotation_card(CIRCUIT, replace(STEEL, cost=1500), index)

    assert field(card, "Teshin's Steel Path reward").startswith("3x Forma for 1,500 Steel Essence")


# --- Names -------------------------------------------------------------------------------------


def _body(copy) -> bytes:
    return json.dumps({"steelPath": copy["steelPath"]}).encode()


def every_real_code():
    """The Circuit's codes of every captured week, official and archived."""
    codes = [c for week, _ in WEEKS for c in (*week.normal, *week.hard)]
    for copy in archived():
        codes += [c for choice in copy["duviriCycle"]["choices"] for c in choice["choices"]]
    return sorted(set(codes))


def test_every_real_code_is_shown_as_the_item_list_has_it(index):
    codes = every_real_code()
    assert len(codes) == 51
    names = {code: index.resolve_joined(code) for code in codes}

    assert {c: n for c, n in names.items() if c != n} == {
        "AckAndBrunt": "Ack & Brunt",
        "CeramicDagger": "Ceramic Dagger",
        "DualIchor": "Dual Ichor",
        "DualToxocyst": "Dual Toxocyst",
        "NamiSolo": "Nami Solo",
    }
    assert set(names.values()) <= set(index._db.values())


def test_a_code_the_list_lacks_is_split_into_words():
    """The item list was never fetched (injected fault)."""
    card = rotation_card(CIRCUIT, STEEL, ItemNameIndex({}))

    assert field(card, "Steel Path Circuit") == "Torid, Dual Toxocyst, Dual Ichor, Miter, Atomos"


def test_the_archived_bow_gets_its_real_name(index):
    """The archived week of 2024-11-18, read as the official feed's list."""
    (copy,) = (c for c in archived() if c["copy"] == "w_20241118052913")
    normal, hard = (tuple(c["choices"]) for c in copy["duviriCycle"]["choices"])

    card = rotation_card(replace(CIRCUIT, normal=normal, hard=hard), None, index)

    assert shown(card) == [
        ("Circuit", "Nekros, Valkyr, Oberon"),
        ("Steel Path Circuit", "Ack & Brunt, Soma, Vasto, Nami Solo, Burston"),
    ]


@pytest.mark.parametrize(
    "listed,name",
    [
        ("Dual Toxocyst", "Dual Toxocyst"),
        ("DUAL TOXOCYST", "DUAL TOXOCYST"),  # whatever the case
        ("dual  toxocyst\n", "dual toxocyst"),  # spaces tidied
        ("Dualtoxocyst", "Dual Toxocyst"),  # run together: no better than the code
        ("Toxocyst", "Dual Toxocyst"),  # another weapon
    ],
)
def test_only_a_name_that_reads_the_same_is_taken(listed, name):
    """The real list runs names together too ("Orokinreactorblueprint"); these are injected."""
    assert ItemNameIndex({"/Lotus/A": listed}).resolve_joined("DualToxocyst") == name


def test_two_names_that_read_the_same_settle_nothing():
    """No two names of the real list do (injected fault)."""
    index = ItemNameIndex({"/Lotus/A": "Dual Toxocyst", "/Lotus/B": "Dual toxocyst"})

    assert index.resolve_joined("DualToxocyst") == "Dual Toxocyst"  # the code's words
    assert index.resolve_joined("dualtoxocyst") == "dualtoxocyst"


def test_a_name_listed_twice_is_still_a_name(index):
    """Really so: Chroma is a Warframe and an enemy, Lex a pistol and a node."""
    assert index.resolve_joined("Chroma") == "Chroma"
    assert index.resolve_joined("Lex") == "Lex"


def test_a_path_is_never_shown(index):
    """No real feed has named the Circuit's choices by path (injected fault)."""
    hard = ("/Lotus/Weapons/DualIchor", "/Lotus/", "/Lotus/Weapons/AckAndBrunt")
    week = replace(CIRCUIT, normal=("/Lotus/",), hard=hard)

    card = rotation_card(week, None, index)

    assert shown(card) == [("Steel Path Circuit", "Dual Ichor, Ack & Brunt")]


def test_what_the_circuit_does_not_list_is_left_out(index):
    """Discord refuses an empty field. No real week lacked either list (injected fault)."""
    assert shown(rotation_card(replace(CIRCUIT, hard=()), None, index)) == [
        ("Circuit", "Excalibur, Trinity, Ember")
    ]
    assert shown(rotation_card(replace(CIRCUIT, normal=("", " ")), None, index)) == [
        ("Steel Path Circuit", "Torid, Dual Toxocyst, Dual Ichor, Miter, Atomos")
    ]


# --- Feed text ---------------------------------------------------------------------------------

HOSTILE = "**@everyone** <@1> `x` ||y|| Forma"
ESCAPED = rf"\*\*@{ZWSP}everyone\*\* <{ZWSP}@1\> \`x\` \|\|y\|\| Forma"


def test_feed_text_is_escaped_once(index):
    """Hostile feeds (injected faults)."""
    steel = SteelPath(START, HOSTILE, 75, ((HOSTILE, 75), (f"next {HOSTILE}", 75)))
    week = replace(CIRCUIT, normal=(HOSTILE,), hard=("Torid", HOSTILE))

    card = rotation_card(week, steel, index)

    assert field(card, "Circuit") == ESCAPED
    assert field(card, "Steel Path Circuit") == f"Torid, {ESCAPED}"
    assert field(card, "Teshin's Steel Path reward") == (
        f"{ESCAPED} for 75 Steel Essence\nNext week: next {ESCAPED}"
    )
    again = with_teshin(Card.from_dict(rotation_card(week, None, index).to_dict()), steel)
    assert again == card


def test_a_hostile_item_list_is_escaped_too():
    index = ItemNameIndex({"/Lotus/A": "Miter", "/Lotus/B": "@everyone_x"})

    card = rotation_card(replace(CIRCUIT, hard=("@Everyone_X",)), None, index)

    assert field(card, "Steel Path Circuit") == rf"@{ZWSP}everyone\_x"


def test_a_line_break_in_a_name_breaks_no_line(index):
    """The real item list has some ("Gauss Prime Theme\\n"); Teshin's never did (injected)."""
    steel = replace(STEEL, name="3x\nForma")

    value = field(rotation_card(CIRCUIT, steel, index), "Teshin's Steel Path reward")

    assert value == "3x Forma for 75 Steel Essence"


def test_whatever_a_feed_holds_fits_a_message(index):
    """No real feed has shown names like these (injected fault)."""
    steel = SteelPath(START, "a" * 5000, 10**9, (("a" * 5000, 1), ("b" * 5000, 1)))
    week = replace(CIRCUIT, normal=("N" * 5000,) * 5, hard=("*" * 5000,) * 300)

    card = rotation_card(week, steel, index)

    sent = Card.from_dict(card.to_dict())
    assert message_chars([sent]) <= MESSAGE_TOTAL
    assert all(0 < len(f.value) <= FIELD_VALUE for f in sent.fields)
    assert "Steel Essence\nNext week: b" in sent.fields[-1].value


def test_the_week_is_the_feeds_own(index):
    """A week the game stretched. No real feed has shown one (injected fault)."""
    end = END + 24 * HOUR

    card = rotation_card(replace(CIRCUIT, expiry=end), STEEL, index)

    assert f"<t:{int(end.timestamp())}:R>" in card.description
    assert card.timestamp == START
