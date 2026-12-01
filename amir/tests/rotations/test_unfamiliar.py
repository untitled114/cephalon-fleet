"""Unfamiliar content never stops the weekly post: new categories and names, and fields that are
missing or odd. Every document is this week's real one with something changed in it (injected
faults; no feed has shown any of them)."""

import json
import logging
import re
from dataclasses import replace
from datetime import timedelta

import pytest

from amir import persona
from amir.baro.names import ItemNameIndex
from amir.publishing.cards import FIELD_VALUE, MESSAGE_TOTAL, Card, message_chars
from amir.publishing.sanitize import ZWSP
from amir.rotations import cards as cards_module
from amir.rotations import service as service_module
from amir.rotations.cards import rotation_card
from amir.worldstate.official import WorldStateParseError, parse_circuit
from amir.worldstate.wfcd import next_reward, parse_steel_path

from ..faults import FAULTS, body, paths, with_fault
from .conftest import CIRCUIT, END, HOUR, KEY, MINUTE, START, STEEL, TITLE, read

NOON = START + 12 * HOUR
SERVICE = "amir.rotations.service"
OFFICIAL = json.loads(read("2026-11-30/circuit_2026-11-30.json"))
COMMUNITY = json.loads(read("2026-11-30/wfcd_steelpath_2026-11-30.json"))
WEEK = ("EndlessXpSchedule", 0)
CHOICES = (*WEEK, "CategoryChoices")
TESHIN = "Teshin's Steel Path reward"


def costing(name: str) -> str:
    return persona.rotations_reward_line(name, 75)


FORMA = costing("3x Forma")


def shown(card: Card) -> dict[str, str]:
    return {f.name: f.value for f in card.fields}


def circuit_of(doc):
    """What the poller passes on: the week, or None if it could not be read."""
    try:
        return parse_circuit(body(doc), NOON)
    except WorldStateParseError:
        return None


def steel_of(doc):
    try:
        return parse_steel_path(body(doc))
    except WorldStateParseError:
        return None


def assert_sensible(card: Card) -> None:
    sent = card.to_dict()
    json.dumps(sent, ensure_ascii=False).encode()
    assert message_chars([card]) <= MESSAGE_TOTAL
    assert card.title == TITLE and card.fields
    for field in card.fields:
        assert 0 < len(sent_value(sent, field.name)) <= FIELD_VALUE
        assert re.search(r"[^\W\d_]", field.value), field
        for name in re.split(r", |\n", field.value):
            assert name.strip(), field
        assert not re.search(r"/Lotus|\bNone\b|[{}\[\]]|undefined", field.value), field
        assert "@everyone" not in field.value and "<@" not in field.value
        assert all(c.isprintable() or c in "\n" + ZWSP for c in field.value), field


def sent_value(sent, name):
    (value,) = (f["value"] for f in sent["fields"] if f["name"] == name)
    return value


@pytest.mark.parametrize("fault", FAULTS)
async def test_no_odd_circuit_field_stops_the_post(rig, fault):
    """Every field of the week's entry, at any depth, with every fault (injected): the post goes
    out with what there is. Without a start or an end there is no week to post."""
    for path in paths(OFFICIAL["EndlessXpSchedule"][0]):
        circuit = circuit_of(with_fault(OFFICIAL, (*WEEK, *path), FAULTS[fault]))
        if path[0] in ("Activation", "Expiry"):
            continue  # no week, another week, or the same one: see below
        assert circuit is not None, path
        assert (circuit.activation, circuit.expiry) == (START, END)

        card = rotation_card(circuit, STEEL, rig(NOON).index)

        assert_sensible(card)
        assert shown(card)[TESHIN] == f"{FORMA}\nNext week: Zaw Riven Mod"
        if path[0] == "CategoryChoices" and len(path) > 1:
            kept = ("Steel Path Circuit", "Circuit")[path[1]]
            assert shown(card)[kept] == shown(rotation_card(CIRCUIT, None, rig(NOON).index))[kept]


@pytest.mark.parametrize("fault", FAULTS)
async def test_the_week_is_posted_whatever_is_odd(rig, fault):
    """The same through the real service, database and outbox (injected faults), with a community
    feed that is as odd in the same way."""
    r = rig(NOON)
    r.settings = replace_wait(r, 0)
    start = r.clock.now()
    odd = [(*WEEK, *path) for path in paths(OFFICIAL["EndlessXpSchedule"][0])]
    for where in odd:
        async with r.db.transaction() as conn:
            for table in ("rotation_posts", "outbox"):
                await conn.execute(f"DELETE FROM {table}")
        fresh = await r.restart()
        fresh.channel.messages.clear()
        circuit = circuit_of(with_fault(OFFICIAL, where, FAULTS[fault]))

        await fresh.poll(circuit, STEEL)

        if where[2] in ("Activation", "Expiry") and (
            circuit is None or not circuit.activation <= start < circuit.expiry - HOUR
        ):
            assert fresh.channel.messages == [], where
            continue
        ((_, (card,)),) = fresh.channel.messages
        assert_sensible(card)


def replace_wait(r, minutes):
    return r.settings.model_copy(update={"wait_minutes": minutes})


@pytest.mark.parametrize("fault", FAULTS)
async def test_no_odd_teshin_field_stops_the_post(rig, fault):
    """Every field of the community feed's `steelPath`, at any depth, with every fault
    (injected): the post goes out, with as much of Teshin as can be read."""
    r = rig(NOON)
    for path in [("steelPath",), *(("steelPath", *p) for p in paths(COMMUNITY["steelPath"]))]:
        steel = steel_of(with_fault(COMMUNITY, path, FAULTS[fault]))

        card = rotation_card(CIRCUIT, steel, r.index)

        if steel is not None and cards_module.teshin_name(steel.name):
            assert_sensible(card)
        assert shown(card)["Circuit"] == "Excalibur, Trinity, Ember"
        if path[:2] == ("steelPath", "currentReward") and path[-1] == "cost":
            first = shown(card)[TESHIN].split("\n")[0]
            assert re.fullmatch(r"3x Forma(.* [\d,]+ Steel Essence)?", first), (path, first)
        if path[:2] in (("steelPath", "incursions"), ("steelPath", "remaining")):
            assert steel == STEEL


@pytest.mark.parametrize("name", [None, "", "\u200b", "0017", "Unknown", "/Lotus/"])
async def test_a_teshin_who_cannot_be_read_is_waited_for_then_left_out(rig, name):
    """Injected: his reward's name is gone, or says nothing."""
    steel = steel_of(with_fault(COMMUNITY, ("steelPath", "currentReward", "name"), name))
    r = rig(START + 5 * MINUTE)
    await r.poll(CIRCUIT, steel)
    assert r.channel.messages == []

    r.at(START + HOUR)
    await r.poll(CIRCUIT, steel)

    ((_, (card,)),) = r.channel.messages
    assert list(shown(card)) == ["Circuit", "Steel Path Circuit"]


@pytest.mark.parametrize(
    "cost",
    [None, "free", -75, 0, {}, [], True, 10**30, float("nan"), "9" * 5000, "gone"],
    ids="null word negative zero object list true huge nan long gone".split(),
)
def test_an_odd_cost_shows_the_name_alone(index, cost):
    """Injected faults."""
    where = ("steelPath", "currentReward", "cost")
    doc = with_fault(COMMUNITY, where, FAULTS["gone"] if cost == "gone" else cost)

    card = rotation_card(CIRCUIT, steel_of(doc), index)

    assert shown(card)[TESHIN] == "3x Forma\nNext week: Zaw Riven Mod"


@pytest.mark.parametrize(
    "name,said",
    [
        ("TauSteelEssenceBundle", "Tau Steel Essence Bundle"),
        ("/Lotus/StoreItems/Types/Items/Tau/LashaliBloom", "Lashali Bloom"),
        ("/Lotus/Types/Items/Tau Bloom", "Tau Bloom"),
        ("Brysko_Part", "Brysko Part"),
        ("Omnia Void Relic", "Omnia Void Relic"),
        ("5x LashaliBloom", "5x LashaliBloom"),
    ],
)
def test_an_unknown_reward_of_teshins_is_said_in_words(index, name, said):
    """Made-up names (injected), both for this week and the next."""
    steel = steel_of(with_fault(COMMUNITY, ("steelPath", "currentReward", "name"), name))
    assert shown(rotation_card(CIRCUIT, steel, index))[TESHIN] == costing(said)

    number = [n for n, _ in STEEL.rotation].index("Zaw Riven Mod")
    steel = steel_of(with_fault(COMMUNITY, ("steelPath", "rotation", number, "name"), name))
    assert shown(rotation_card(CIRCUIT, steel, index))[TESHIN].endswith(f"Next week: {said}")


@pytest.mark.parametrize("fault", [None, 5, {}, "", "gone"])
def test_a_next_week_that_cannot_be_read_is_not_taken_for_the_one_after(index, fault):
    """Injected: the entry after this week's has no name. What comes after it is no answer."""
    number = [n for n, _ in STEEL.rotation].index("Zaw Riven Mod")
    for where in ((number,), (number, "name")):
        if fault == "gone" and len(where) == 1:
            continue
        doc = with_fault(
            COMMUNITY,
            ("steelPath", "rotation", *where),
            FAULTS["gone"] if fault == "gone" else fault,
        )
        steel = steel_of(doc)
        assert next_reward(steel)[0] == ""

        assert shown(rotation_card(CIRCUIT, steel, index))[TESHIN] == FORMA


def test_a_next_week_with_an_odd_cost_is_still_named(index):
    """Injected."""
    number = [n for n, _ in STEEL.rotation].index("Zaw Riven Mod")
    doc = with_fault(COMMUNITY, ("steelPath", "rotation", number, "cost"), "free")

    assert shown(rotation_card(CIRCUIT, steel_of(doc), index))[TESHIN].endswith(
        "Next week: Zaw Riven Mod"
    )


# --- The Circuit -------------------------------------------------------------------------------


def with_category(name, choices=("LashaliBow",)):
    """This week with one more category, as Tau may bring (injected)."""
    doc = json.loads(body(OFFICIAL))
    doc["EndlessXpSchedule"][0]["CategoryChoices"].insert(
        0, {"Category": name, "Choices": list(choices)}
    )
    return doc


async def test_an_unknown_category_is_ignored_and_logged_once(rig, caplog):
    caplog.set_level(logging.INFO)
    circuit = circuit_of(with_category("EXC_TAU"))
    assert circuit.unknown == ("EXC_TAU",)
    r = rig(NOON)
    for _ in range(3):
        await r.poll(circuit, STEEL)

    ((_, (card,)),) = r.channel.messages
    assert card == rotation_card(CIRCUIT, STEEL, r.index)
    lines = [rec.getMessage() for rec in caplog.records if "EXC_TAU" in rec.getMessage()]
    assert len(lines) == 1

    await r.poll(circuit_of(with_category("EXC_OTHER\n" + "x" * 5000)), STEEL)
    (line,) = [rec.getMessage() for rec in caplog.records if "EXC_OTHER" in rec.getMessage()]
    assert len(line) < 200 and line.isprintable()


@pytest.mark.parametrize("name", [None, 5, {}, "", [], "EXC_TAU"])
def test_a_category_without_a_known_name_costs_nothing(name):
    circuit = circuit_of(with_category(name))

    assert (circuit.normal, circuit.hard) == (CIRCUIT.normal, CIRCUIT.hard)
    assert circuit.unknown == (("EXC_TAU",) if name == "EXC_TAU" else ())


def test_a_category_in_another_case_is_still_known():
    doc = with_fault(OFFICIAL, (*CHOICES, 0, "Category"), " exc_normal ")

    assert circuit_of(doc) == CIRCUIT


@pytest.mark.parametrize("number,left", [(0, "Steel Path Circuit"), (1, "Circuit")])
@pytest.mark.parametrize("choices", [[], None, "gone", 5, {}, [None, 5, "", " "], [{}], True])
async def test_a_list_that_is_empty_or_missing_is_left_out(rig, number, left, choices):
    """Injected faults; Discord refuses an empty field."""
    doc = with_fault(
        OFFICIAL,
        (*CHOICES, number, "Choices"),
        FAULTS["gone"] if choices == "gone" else choices,
    )
    r = rig(START + 5 * MINUTE)

    await r.poll(circuit_of(doc), STEEL)

    ((_, (card,)),) = r.channel.messages
    assert list(shown(card)) == [left, TESHIN]


def test_one_name_in_place_of_a_list_is_that_name(index):
    """Injected: not its letters."""
    circuit = circuit_of(with_fault(OFFICIAL, (*CHOICES, 0, "Choices"), "LashaliBow"))

    assert shown(rotation_card(circuit, None, index))["Circuit"] == "Lashali Bow"


@pytest.mark.parametrize("wrong", ["gone", None, [], {}, 5, [None], "x"])
async def test_a_week_whose_circuit_lists_nothing_is_posted_with_teshin_alone(rig, wrong):
    """Injected. It waits for the lists as long as it waits for Teshin: they may be on their
    way."""
    doc = with_fault(
        OFFICIAL, (*WEEK, "CategoryChoices"), FAULTS["gone"] if wrong == "gone" else wrong
    )
    circuit = circuit_of(doc)
    r = rig(START + 5 * MINUTE)
    await r.poll(circuit, STEEL)
    assert r.channel.messages == []

    r.at(START + HOUR)
    await r.poll(circuit, STEEL)

    ((_, (card,)),) = r.channel.messages
    assert list(shown(card)) == [TESHIN]
    assert (await r.stored()).complete


async def test_lists_that_come_within_the_wait_are_shown(rig):
    """Injected: the feed has the week before it has its lists."""
    empty = circuit_of(with_fault(OFFICIAL, CHOICES, []))
    r = rig(START + 5 * MINUTE)
    await r.poll(empty, STEEL)
    r.clock.advance(300)

    await r.poll(CIRCUIT, STEEL)

    ((_, (card,)),) = r.channel.messages
    assert card == rotation_card(CIRCUIT, STEEL, r.index)


async def test_a_week_with_nothing_at_all_is_not_posted_and_is_an_error(rig):
    """Injected: no lists, and no Teshin once the wait for him is over."""
    empty = circuit_of(with_fault(OFFICIAL, CHOICES, []))
    r = rig(START + 5 * MINUTE)
    await r.poll(empty, None)  # still waiting: no error yet

    r.at(START + HOUR)
    for _ in range(2):
        with pytest.raises(WorldStateParseError, match="lists nothing"):
            await r.tick(empty, None)
    assert await r.keys() == [] and await r.stored() is None

    await r.poll(CIRCUIT, None)
    assert await r.keys() == [KEY]


async def test_a_week_with_nothing_never_stops_the_week_that_is_out(rig):
    """Injected: the next week begins with nothing in it, while this one's post still lacks
    Teshin, who comes late."""
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    empty = replace(CIRCUIT, activation=START + 2 * HOUR, expiry=END + 2 * HOUR, normal=(), hard=())
    r.at(START + 4 * HOUR)

    with pytest.raises(WorldStateParseError):
        await r.tick(empty, STEEL)

    assert len(r.channel.edits) == 1


# --- Isolation ---------------------------------------------------------------------------------


async def test_a_week_that_cannot_be_made_never_stops_the_one_that_is_out(rig, monkeypatch):
    """A bug in the card (injected): raised for the poll to list, after the stored week had its
    turn."""
    r = rig(START + HOUR)
    await r.poll(CIRCUIT, None)
    monkeypatch.setattr(service_module, "rotation_card", lambda *a: 1 / 0)
    other = replace(CIRCUIT, activation=START + 2 * HOUR, expiry=END + 2 * HOUR)
    r.at(START + 4 * HOUR)

    with pytest.raises(ZeroDivisionError):
        await r.tick(other, STEEL)

    assert len(r.channel.edits) == 1


async def test_a_stored_week_that_fails_never_stops_another(rig, monkeypatch):
    """Two weeks at once, a bug that one of them sets off (injected)."""
    r = rig(START + HOUR)
    other = replace(CIRCUIT, activation=START + 2 * HOUR, expiry=END + 2 * HOUR)
    await r.poll(CIRCUIT, None)
    r.at(START + 4 * HOUR)
    await r.poll(other, None)
    real = r.service._follow

    async def broken(post, steel, now):
        if post.expiry == END:
            raise RuntimeError("bug")
        await real(post, steel, now)

    monkeypatch.setattr(r.service, "_follow", broken)
    with pytest.raises(RuntimeError):
        await r.tick(other, replace(STEEL, activation=other.activation))

    assert [card.timestamp for _, card in r.channel.edits] == [other.activation]


async def test_late_posts_that_cannot_be_settled_never_stop_the_week(rig, monkeypatch):
    """Injected."""
    r = rig(NOON)

    async def broken(now):
        raise RuntimeError("bug")

    monkeypatch.setattr(r.service, "_settle_late", broken)
    with pytest.raises(RuntimeError):
        await r.tick(CIRCUIT, STEEL)

    assert await r.keys() == [KEY]


def test_a_name_that_cannot_be_resolved_costs_only_that_name(index, monkeypatch, caplog):
    """A bug in the names (injected): the code's own words, logged."""
    real = ItemNameIndex.resolve_joined

    def broken(self, code):
        if code == "DualIchor":
            raise RuntimeError("bug")
        return real(self, code)

    monkeypatch.setattr(ItemNameIndex, "resolve_joined", broken)

    card = rotation_card(CIRCUIT, STEEL, index)

    assert shown(card)["Steel Path Circuit"] == "Torid, Dual Toxocyst, Dual Ichor, Miter, Atomos"
    assert "RuntimeError" in caplog.text
    assert cards_module.log.name in {r.name for r in caplog.records}


def test_names_with_nothing_to_see_are_left_out(index):
    """Injected."""
    circuit = replace(CIRCUIT, normal=("​", "\x00", "Excalibur"))

    assert shown(rotation_card(circuit, None, index))["Circuit"] == "Excalibur"


# --- A week like Tau's -------------------------------------------------------------------------


@pytest.mark.parametrize("known", [True, False], ids=["item list", "no item list"])
async def test_a_week_of_unseen_names_is_posted(rig, known):
    """This week with every name replaced by one no feed has shown (injected)."""
    doc = json.loads(body(OFFICIAL))
    normal, hard = doc["EndlessXpSchedule"][0]["CategoryChoices"]
    normal["Choices"] = ["Fornax", "PeritaPrime", "/Lotus/Powersuits/Tau/CleavingGlaive"]
    hard["Choices"] = ["LashaliBow", "BryskoRifle", "Omnia"]
    steel = json.loads(body(COMMUNITY))
    steel["steelPath"]["currentReward"] = {"name": "TauSteelEssence", "cost": None}
    r = rig(NOON)
    if not known:
        r = replace(r, index=ItemNameIndex({}))

    await r.poll(circuit_of(doc), steel_of(steel))

    ((_, (card,)),) = r.channel.messages
    assert shown(card) == {
        "Circuit": "Fornax, Perita Prime, Cleaving Glaive",
        "Steel Path Circuit": "Lashali Bow, Brysko Rifle, Omnia",
        TESHIN: "Tau Steel Essence",
    }
    assert timedelta(0) < END - r.clock.now()
