"""Unfamiliar content never stops a post: new tags, rewards, places and missions, and fields that
are missing or odd. Every document here is a real alert with something changed in it: the changes
are injected faults, and the Tau-like names in them are made up (no feed has shown Tau yet)."""

import copy
import importlib.util
import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from amir import persona
from amir.alerts import cards as cards_module
from amir.alerts import names as names_module
from amir.alerts import service as service_module
from amir.alerts import sets as sets_module
from amir.alerts.cards import (
    ShownGift,
    call_card,
    call_ended_card,
    ended_card,
    first_card,
    show,
)
from amir.alerts.names import node_text
from amir.alerts.sets import group, unknown_tags
from amir.baro.names import ItemNameIndex
from amir.config.settings import AlertsSettings
from amir.publishing.cards import DESCRIPTION, MESSAGE_TOTAL, TITLE, Card, message_chars
from amir.publishing.sanitize import ZWSP
from amir.worldstate.official import parse_alerts
from amir.worldstate.wfcd import AlertText, parse_alert_texts

from ..faults import FAULTS, body, paths, with_fault
from .conftest import (
    CAPTURED,
    DAGATH,
    DOWN,
    EVENT_TAGS,
    EVENTS,
    HISTORY,
    HOUR,
    LONG_SET,
    NYX,
    NYX_END,
    SHORT_SET,
    TODAY,
    UNTAGGED,
    Rig,
    alerts_in,
)

SERVICE = "amir.alerts.service"
DAY = timedelta(days=1)
NOON = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)  # both of today's sets are live
NYX_NOW = datetime(2024, 12, 14, 5, 5, tzinfo=UTC)
DAGATH_NOW = datetime(2026, 1, 15, 7, 16, tzinfo=UTC)
GLYPH_NOW = datetime(2025, 1, 16, 0, 10, tzinfo=UTC)  # untagged, the month-long one
EVERY_CARD = (first_card, call_card, ended_card, call_ended_card)
ESSENTIAL = ("_id", "Activation", "Expiry")
OTHER = "An alert worth your while"
DEFAULTS = AlertsSettings(enabled=True)
RULES = {
    "tags": DEFAULTS.tags,
    "include_untagged": DEFAULTS.include_untagged,
    "event_tags": DEFAULTS.event_tags,
    "unknown_min_run": timedelta(hours=DEFAULTS.unknown_min_run_hours),
}
UNSEEN = "TauSteelEssenceAlert"
UNSEEN_KEY = "tausteelessencealert"


def document(name):
    return json.loads((CAPTURED / name).read_bytes())


def the_glyph():
    """The untagged alert that ran a month, alone."""
    doc = document(UNTAGGED)
    doc["Alerts"] = [a for a in doc["Alerts"] if "Tag" not in a and _run(a) > 100 * HOUR]
    assert len(doc["Alerts"]) == 1
    return doc


def _ms(value):
    return int(value["$date"]["$numberLong"])


def _run(entry):
    return timedelta(milliseconds=_ms(entry["Expiry"]) - _ms(entry["Activation"]))


def real_documents():
    """(the real alerts, a moment they are all live at, how many sets they are)."""
    return {
        "today": (document(TODAY), NOON, 2),
        "nyx": (document(NYX), NYX_NOW, 1),
        "dagath": (document(DAGATH), DAGATH_NOW, 1),
        "untagged": (the_glyph(), GLYPH_NOW, 1),
    }


def assert_sensible(card: Card) -> None:
    """A card Discord takes and a member can read: whatever is in it was named, not shown as a
    code, and every gift's line says something."""
    sent = card.to_dict()
    json.dumps(sent, ensure_ascii=False).encode()  # it can be stored and sent
    assert Card.from_dict(sent) == card  # nothing of it was cut off
    assert len(card.title) <= TITLE and len(card.description) <= DESCRIPTION
    assert message_chars([card]) <= MESSAGE_TOTAL
    opening, gifts, *rest = card.description.split("\n\n")
    assert re.search(r"<t:\d+:F> \(<t:\d+:R>\)", opening)
    for line in gifts.split("\n"):
        assert re.match(r"\*\*.*[^\W\d_].*\*\*(:| and |, |$)", line) or re.match(
            r"and \d+ more$", line
        ), line
        assert not re.search(r": *(,|$)|, *(,|$)", line), line
    assert len(rest) <= 1 and all("credits c" in text for text in rest)
    assert not re.search(
        r"/Lotus|[a-z]Node\d|[a-z]Hub\d|MT_|\bNone\b|[{}\[\]]|undefined", card.description
    )
    assert "@everyone" not in card.description and "<@" not in card.description
    assert all(c.isprintable() or c in "\n" + ZWSP for c in card.description), card.description


def cards_of(doc, now, index, texts=None):
    """Every card of every set of a document, and how many alerts were skipped."""
    alerts, skipped = parse_alerts(body(doc))
    found = group(alerts, now, **RULES)
    shown = [show(one, texts or {}, index, nth=0) for one in found]
    return [[build(one) for build in EVERY_CARD] for one in shown], skipped, alerts


def gift_lines(made):
    return [line for first, *_ in made for line in first.description.split("\n\n")[1].split("\n")]


def odd_paths(entry, fault):
    """Every field of an alert that is not essential, its tag even if it has none."""
    for path in paths(entry):
        if path[0] not in ESSENTIAL:
            yield path
    if "Tag" not in entry and fault != "gone":
        yield ("Tag",)


# --- The injection matrix ----------------------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("which", real_documents())
def test_no_odd_field_stops_a_card(index, which, fault):
    """Every field of every real alert, at any depth, with every fault (injected): the set still
    has sensible cards, and the alerts beside it are as they were."""
    doc, now, sets = real_documents()[which]
    plain, skipped, _ = cards_of(doc, now, index)
    assert len(plain) == sets and skipped == ()
    plain_lines = gift_lines(plain)
    for number, entry in enumerate(doc["Alerts"]):
        for path in odd_paths(entry, fault):
            where = ("Alerts", number, *path)

            made, skipped, alerts = cards_of(with_fault(doc, where, FAULTS[fault]), now, index)

            assert skipped == () and len(alerts) == len(doc["Alerts"]), where
            # Only a changed tag can move an alert to a set of its own.
            assert len(made) == sets or (path[0] == "Tag" and len(made) == sets + 1), where
            lines = gift_lines(made)
            assert len(lines) == len(alerts), where
            for card in (card for one in made for card in one):
                assert_sensible(card)
            kept = [line for line in plain_lines if any(one.startswith(line) for one in lines)]
            assert len(kept) >= len(alerts) - 1, (where, lines)


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("which", real_documents())
def test_only_a_lost_essential_costs_an_alert(index, which, fault):
    """The id, the start and the end, at any depth, with every fault (injected): the alert is read
    all the same, or skipped and listed, and the others are as they were."""
    doc, now, _ = real_documents()[which]
    for number, entry in enumerate(doc["Alerts"]):
        for path in paths(entry):
            if path[0] not in ESSENTIAL:
                continue
            where = ("Alerts", number, *path)

            made, skipped, alerts = cards_of(with_fault(doc, where, FAULTS[fault]), now, index)

            assert len(alerts) + len(skipped) == len(doc["Alerts"]), where
            for reason in skipped:
                assert reason.split(":")[0] in (entry["_id"]["$oid"], "entry"), reason
                assert len(reason) < 100
            untouched = [a for a in parse_alerts(body(doc)).alerts if a.id != entry["_id"]["$oid"]]
            assert [a for a in alerts if a in untouched] == untouched, where
            for card in (card for one in made for card in one):
                assert_sensible(card)


@pytest.mark.parametrize("what", ["_id", "Activation", "Expiry"])
@pytest.mark.parametrize("fault", ["gone", "null", "an empty object", "a nested object", "true"])
def test_an_alert_without_an_essential_is_skipped_and_listed(index, what, fault):
    """Injected faults in one of Nyx's four; the other three are one set as before."""
    doc = with_fault(document(NYX), ("Alerts", 1, what), FAULTS[fault])

    made, skipped, alerts = cards_of(doc, NYX_NOW, index)

    assert len(alerts) == 3 and len(skipped) == 1
    ((card, *_),) = made
    assert card.description.count("Nyx") == 3


async def clear(r: Rig) -> None:
    async with r.db.transaction() as conn:
        for table in ("alert_sets", "outbox", "previews"):
            await conn.execute(f"DELETE FROM {table}")


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("which", real_documents())
async def test_the_set_is_posted_whatever_is_odd(rig, index, which, fault):
    """The same through the real service, database and outbox, for one alert of each document
    (injected faults): every set is posted, and its row can be read back."""
    doc, now, sets = real_documents()[which]
    r = rig(now)
    for path in odd_paths(doc["Alerts"][0], fault):
        await clear(r)
        fresh = Rig(r.db, r.clock)
        alerts = parse_alerts(body(with_fault(doc, ("Alerts", 0, *path), FAULTS[fault]))).alerts

        await fresh.poll(alerts, index)
        await fresh.poll(alerts, index)  # the second poll reads back what the first one stored

        expected = len(group(alerts, now, **RULES))
        assert sets <= expected <= sets + 1, path
        assert len(fresh.channel.messages) == expected, path
        for _, (card,) in fresh.channel.messages:
            assert_sensible(card)
        assert await fresh.sets.open() != [] and fresh.service._unreadable == set(), path


@pytest.mark.parametrize("fault", FAULTS)
def test_no_odd_community_text_stops_a_card(index, fault):
    """Every field of the community feed's alerts, at any depth, with every fault (injected): only
    that part is lost."""
    doc = document("wfcd_alerts_today.json")
    plain = parse_alert_texts(body(doc))
    official = document(TODAY)
    for number, entry in enumerate(doc["alerts"]):
        for path in paths(entry):
            where = ("alerts", number, *path)

            texts = parse_alert_texts(body(with_fault(doc, where, FAULTS[fault])))

            for alert_id, text in plain.items():
                if alert_id != entry["id"]:
                    assert texts[alert_id] == text, where
            if path[0] != "id" and path != ("mission",):
                text, mine = plain[entry["id"]], texts[entry["id"]]
                same = [mine.place == text.place, mine.mission == text.mission]
                assert sum([*same, mine.rewards == text.rewards]) >= 2, where
            made, skipped, _ = cards_of(official, NOON, index, texts)
            assert skipped == () and len(made) == 2
            for card in (card for one in made for card in one):
                assert_sensible(card)


@pytest.mark.parametrize(
    "shape,rewards",
    [
        ({"countedItems": [{"ItemType": "/Lotus/A/LashaliBloom"}]}, ["Lashali Bloom"]),
        ({"countedItems": ["/Lotus/A/LashaliBloom"]}, ["Lashali Bloom"]),
        (
            {"countedItems": {"ItemType": "/Lotus/A/LashaliBloom", "ItemCount": 5}},
            ["5x Lashali Bl"],
        ),
        ({"items": "/Lotus/A/LashaliBloom"}, ["Lashali Bloom"]),
        ({"items": [{"ItemType": "/Lotus/A/LashaliBloom", "ItemCount": 2}]}, ["2x Lashali Bloom"]),
        (
            {
                "countedItems": [{"ItemType": "/L/BryskoPart", "ItemCount": "3"}],
                "items": ["/L/Bloom"],
            },
            ["3x Brysko Part** and **Bloom"],
        ),
        ({"countedItems": [{"Thing": "/L/BryskoPart"}]}, ["A reward I cannot name"]),
        ({"somethingNew": ["/L/BryskoPart"]}, ["A reward I cannot name"]),
        ("/L/BryskoPart", ["A reward I cannot name"]),
    ],
)
def test_a_reward_in_another_shape_is_still_a_reward(index, shape, rewards):
    """Made-up items in place of Dagath's reward (injected faults)."""
    doc = document(DAGATH)
    doc["Alerts"][0]["MissionInfo"]["missionReward"] = shape

    ((card, *_),), skipped, _ = cards_of(doc, DAGATH_NOW, index)

    assert skipped == ()
    for text in rewards:
        assert f"**{text}" in card.description
    assert "credits" not in card.description


@pytest.mark.parametrize(
    "credits,said",
    [
        ("10000", "10,000 credits come with it."),
        ({"$numberLong": "10000"}, "10,000 credits come with it."),
        (10000.0, "10,000 credits come with it."),
        (None, ""),
        (-5, ""),
        (True, ""),
        ("lots", ""),
        (10**30, ""),
        ([10000], ""),
    ],
)
def test_odd_credits_are_read_or_not_mentioned(index, credits, said):
    """Injected faults in Dagath's credits."""
    doc = document(DAGATH)
    doc["Alerts"][0]["MissionInfo"]["missionReward"]["credits"] = credits

    ((card, *_),), skipped, _ = cards_of(doc, DAGATH_NOW, index)

    assert skipped == ()
    assert card.description.endswith(said or "**Dagath Blueprint**: Extermination, M Prime")


# --- Which alerts post -------------------------------------------------------------------------


def tagged(name, tag, hours=None):
    """Real alerts with another tag and, if given, another run (injected faults)."""
    return [
        replace(a, tag=tag, expiry=a.activation + timedelta(hours=hours) if hours else a.expiry)
        for a in alerts_in(name)
    ]


@pytest.mark.parametrize("hours,sets", [(1.5, 0), (11.99, 0), (12, 1), (24, 1), (None, 1)])
def test_an_unknown_tag_posts_if_it_runs_long_enough(hours, sets):
    """A tag no feed has shown on Nyx's gifts, over several runs (injected faults)."""
    alerts = tagged(NYX, UNSEEN, hours)

    found = group(alerts, alerts[0].activation, **RULES)

    assert len(found) == sets
    assert [(s.tag, s.unknown, len(s.alerts)) for s in found] == [(UNSEEN_KEY, True, 4)] * sets


@pytest.mark.parametrize("hours,sets", [(1.5, 0), (11.99, 0), (12, 1), (24, 1), (None, 1)])
def test_an_untagged_alert_posts_if_it_runs_long_enough(hours, sets):
    """Every real one ran 72 hours or more; a routine of short ones must not flood the channel.
    Nyx's gifts without their tag, over several runs (injected faults)."""
    alerts = tagged(NYX, None, hours)

    found = group(alerts, alerts[0].activation, **RULES)

    assert [(s.tag, s.unknown, len(s.alerts)) for s in found] == [(None, False, 4)] * sets


@pytest.mark.parametrize("hours", [1.5, 12])
def test_a_gift_posts_however_short_it_is(hours):
    """Injected: Nyx's gifts cut short."""
    alerts = tagged(NYX, "LotusGift", hours)

    assert len(group(alerts, alerts[0].activation, **RULES)) == 1


def test_how_long_is_a_setting():
    rules = {**RULES, "unknown_min_run": timedelta(hours=5)}

    for tag in (UNSEEN, None):
        for hours, sets in ((4.99, 0), (5, 1)):
            alerts = tagged(NYX, tag, hours)
            assert len(group(alerts, alerts[0].activation, **rules)) == sets


@pytest.mark.parametrize("name", [EVENTS, HISTORY])
def test_a_known_event_never_posts_however_long_it_runs(name):
    """The real ones among them run 1.5 to 168 hours; every one is given a week more (injected)."""
    alerts = [replace(a, expiry=a.expiry + 7 * DAY) for a in alerts_in(name)]
    events = {a.id for a in alerts if a.tag in EVENT_TAGS}
    assert {a.tag for a in alerts if a.id in events} == EVENT_TAGS

    for now in {a.activation for a in alerts}:
        found = [a for s in group(alerts, now, **RULES) for a in s.alerts]
        assert not events & {a.id for a in found}
        assert {a.id for a in found} == {
            a.id for a in alerts if a.id not in events and a.expiry > now
        }


@pytest.mark.parametrize("name", [EVENTS, HISTORY])
def test_the_real_alerts_post_as_before(name):
    """Unaltered: the event alerts out, the gifts and the untagged in, and no tag is unknown."""
    alerts = alerts_in(name)
    assert unknown_tags(alerts, tags=DEFAULTS.tags, event_tags=DEFAULTS.event_tags) == {}
    for now in {a.activation for a in alerts}:
        before = group(alerts, now, tags=["LotusGift"], include_untagged=True)
        assert group(alerts, now, **RULES) == before
        assert not any(s.unknown for s in before)


@pytest.mark.parametrize("tag", ["lotusgift", " LotusGift ", "LOTUSGIFT\n"])
def test_a_tag_in_another_case_is_the_same_tag(tag):
    """Nyx's tag, spelt another way on two of the four (injected fault): still one set, under the
    same key and title."""
    alerts = alerts_in(NYX)
    (plain,) = group(alerts, NYX_NOW, **RULES)
    odd = [replace(a, tag=tag) if n % 2 else a for n, a in enumerate(alerts)]

    for mixed in (odd, odd[::-1]):
        (found,) = group(mixed, NYX_NOW, **RULES)
        assert (found.key, found.tag, found.unknown) == (plain.key, "LotusGift", False)
    for configured in ("LotusGift", "lotusgift", " LOTUSGIFT"):
        (found,) = group(odd, NYX_NOW, **{**RULES, "tags": [configured]})
        assert (found.key, found.tag) == (plain.key, "LotusGift")
    assert persona.alert_title("LotusGift", 0) == "From the Lotus"


@pytest.mark.parametrize("tag", ["jadeshadows", " RoadToTauEvent", "WATERFIGHT "])
def test_an_event_tag_in_another_case_is_still_an_event(tag):
    alerts = tagged(NYX, tag)

    assert group(alerts, NYX_NOW, **RULES) == []
    assert unknown_tags(alerts, tags=DEFAULTS.tags, event_tags=DEFAULTS.event_tags) == {}


def test_a_tag_in_both_lists_posts():
    """The owner lets an event's alerts in by naming it, whatever the other list says."""
    alerts = tagged(NYX, "RoadToTauEvent", 1.5)
    rules = {**RULES, "tags": ["LotusGift", "RoadToTauEvent"]}

    (found,) = group(alerts, alerts[0].activation, **rules)
    assert (found.tag, found.unknown) == ("roadtotauevent", False)


@pytest.mark.parametrize(
    "odd",
    [5, 0, {}, [], {"name": "JadeShadows"}, False, "x" * 5000, "\ud800", "\u200b"],
    ids="number zero object list nested false long half invisible".split(),
)
@pytest.mark.parametrize("hours", [1.5, None])
def test_a_tag_of_another_shape_is_an_unknown_tag(odd, hours):
    """Not an untagged alert: a short event whose tag changed shape must not flood the channel
    (injected faults)."""
    doc = document(NYX)
    for entry in doc["Alerts"]:
        entry["Tag"] = odd
        if hours:
            end = _ms(entry["Activation"]) + int(hours * 3_600_000)
            entry["Expiry"]["$date"]["$numberLong"] = str(end)
    alerts, skipped = parse_alerts(body(doc))

    found = group(alerts, alerts[0].activation, **RULES)

    assert skipped == ()
    assert len(found) == (0 if hours else 1)
    assert all(s.unknown and len(s.key) < 150 and s.key.isprintable() for s in found)


@pytest.mark.parametrize("change", [{"tags": ["LotusGift", "TauGift"]}, {"event_tags": ["Other"]}])
def test_a_sets_key_does_not_depend_on_the_settings(change):
    """So a tag added to the settings while its set is live never posts that set again."""
    alerts = tagged(NYX, "TauGift")
    (before,) = group(alerts, NYX_NOW, **RULES)

    (after,) = group(alerts, NYX_NOW, **{**RULES, **change})

    assert after.key == before.key == "taugift:1734051600:1734670740"


def test_words_for_a_new_tag_never_change_its_keys(monkeypatch):
    """He may be given words for a tag while a set of it is live (injected: a later version's)."""
    monkeypatch.setitem(persona._ALERT_TITLES, "TauGift", ("From Tau", "More from Tau"))
    monkeypatch.setattr(persona, "ALERT_TAGS", ("LotusGift", "TauGift"), raising=False)
    spec = importlib.util.spec_from_file_location("sets_of_a_later_version", sets_module.__file__)
    later = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(later)

    for tag, key in (("TauGift", "taugift"), ("LOTUSGIFT", "LotusGift")):
        (found,) = later.group(tagged(NYX, tag), NYX_NOW, **RULES)
        assert (found.key, found.tag) == (f"{key}:1734051600:1734670740", key)


def test_keys_hold_any_tag_apart():
    """Tags with blanks, colons, percent signs or other alphabets (injected): each its own set."""
    tags = ["Tau Gift", "Tau:Gift", "Tau%Gift", "Тау", "陶", "TauGift", "Tau/Gift"]
    alerts = [replace(alerts_in(DAGATH)[0], id=tag, tag=tag) for tag in tags]

    found = group(alerts, DAGATH_NOW, **RULES)

    assert len({s.key for s in found}) == len(tags)
    assert all(s.key.isascii() and s.key.count(":") == 2 and " " not in s.key for s in found)


async def test_an_unknown_tags_set_is_worded_like_an_untagged_one(rig, index):
    """Nyx's gifts under a tag no feed has shown (injected fault)."""
    r = rig(NYX_NOW)
    await r.poll(tagged(NYX, UNSEEN), index)

    ((_, (card,)),) = r.channel.messages
    assert card.title == OTHER
    assert card.description.startswith("Someone is being generous. The offer stands until <t:")
    (stored,) = await r.sets.open()
    assert (stored.key, stored.tag) == (f"{UNSEEN_KEY}:1734051600:1734670740", UNSEEN_KEY)
    assert call_card(show_of(stored)).title == "Last call: an alert worth your while"
    assert ended_card(show_of(stored)).title == "An alert worth your while, now ended"


def show_of(stored):
    return cards_module.ShownSet.from_dict(stored.shown)


def unknown_logs(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == SERVICE and "unknown alert tag" in r.getMessage()
    ]


@pytest.mark.parametrize("hours,posts", [(1.5, 0), (None, 1)])
async def test_a_new_tag_is_logged_once_posted_or_not(rig, index, caplog, hours, posts):
    """Tags no feed has shown (injected faults), over several polls."""
    caplog.set_level(logging.INFO)
    r = rig(NYX_NOW.replace(day=13, hour=1, minute=10))
    for _ in range(3):
        await r.poll([*tagged(NYX, UNSEEN, hours), *tagged(NYX, "jadeSHADOWS")], index)
        await r.poll([], index)
        await r.poll(None, index)
        r.clock.advance(300)

    (line,) = unknown_logs(caplog)
    assert UNSEEN in line  # as the feed spells it
    assert len(r.channel.messages) == posts

    await r.poll(tagged(NYX, "AnotherNewTag", hours), index)
    assert len(unknown_logs(caplog)) == 2


async def test_a_hostile_tag_is_logged_in_one_short_line(rig, index, caplog):
    """Injected fault."""
    caplog.set_level(logging.INFO)
    r = rig(NYX_NOW)
    await r.poll(tagged(NYX, "a\nb\x1b[31m" + "x" * 5000), index)

    (line,) = unknown_logs(caplog)
    assert len(line) < 300 and line.isprintable()
    assert all(len(rec.getMessage()) < 500 for rec in caplog.records if rec.name == SERVICE)
    assert len(r.channel.messages) == 1


async def test_a_known_tag_is_never_logged(rig, index, caplog):
    caplog.set_level(logging.INFO)
    r = rig(datetime(2025, 2, 22, 0, 9, tzinfo=UTC))
    await r.poll(EVENTS, index)
    await r.poll(HISTORY, index)

    assert unknown_logs(caplog) == []


def warnings_with(caplog, words):
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == SERVICE and rec.levelno == logging.WARNING and words in rec.getMessage()
    ]


async def test_a_short_untagged_alert_is_logged_once(rig, index, caplog):
    """Nyx's gifts without their tag, cut to 90 minutes (injected faults), over several polls."""
    caplog.set_level(logging.INFO)
    r = rig(NYX_NOW.replace(day=13, hour=1, minute=10))
    for _ in range(3):
        await r.poll(tagged(NYX, None, 1.5), index)
        await r.poll(None, index)
        r.clock.advance(300)

    (line,) = warnings_with(caplog, "untagged alert")
    assert "run_hours=1.5" in line and "12 hours" in line
    assert r.channel.messages == [] and unknown_logs(caplog) == []


async def test_untagged_alerts_that_post_or_are_switched_off_are_not_logged(rig, index, caplog):
    """The real ones post; with `include_untagged` off none is to (the short ones are injected)."""
    caplog.set_level(logging.INFO)
    r = rig(GLYPH_NOW)
    await r.poll(UNTAGGED, index)
    assert len(r.channel.messages) > 0
    r = await r.restart(settings=AlertsSettings(enabled=True, include_untagged=False))
    await r.poll(tagged(UNTAGGED, None, 1.5), index)

    assert warnings_with(caplog, "untagged alert") == []


@pytest.mark.parametrize("tag", sorted(EVENT_TAGS))
async def test_an_event_alert_that_runs_long_is_logged_once(rig, index, caplog, tag):
    """The game may reuse an event's tag for a gift: the owner hears of it. Nyx's gifts under each
    known event's tag, spelt another way (injected faults), the long one after a short one."""
    caplog.set_level(logging.INFO)
    r = rig(NYX_NOW)
    short, *long = tagged(NYX, f" {tag.upper()}")
    short = replace(short, expiry=short.activation + 11.9 * HOUR)
    for feed in ([short], [short, *long], None, [*long], []):
        await r.poll(feed, index)
        r.clock.advance(300)

    (line,) = warnings_with(caplog, "event alert")
    assert tag.upper() in line and "run_hours=172.0" in line and "alerts.tags" in line
    assert r.channel.messages == [] and unknown_logs(caplog) == []

    r = await r.restart()
    await r.poll(long, index)
    assert len(warnings_with(caplog, "event alert")) == 2  # once a run


async def test_each_event_tag_is_logged_on_its_own(rig, index, caplog):
    """Injected: two known events on Nyx's gifts."""
    r = rig(NYX_NOW)
    feed = [*tagged(NYX, "WaterFight"), *tagged(NYX, "RoadToTauEvent")]
    await r.poll(feed, index)
    await r.poll(feed, index)

    assert len(warnings_with(caplog, "event alert")) == 2


async def test_an_event_alert_that_is_posted_or_short_is_not_logged(rig, index, caplog):
    """Injected: an event's tag the owner lets in, and one that runs 11.99 hours."""
    both = AlertsSettings(enabled=True, tags=["LotusGift", "WaterFight"])
    r = rig(NYX_NOW.replace(day=13, hour=1, minute=10), settings=both)
    await r.poll([*tagged(NYX, "waterfight"), *tagged(NYX, "JadeShadows", 11.99)], index)

    assert len(r.channel.messages) == 1
    assert warnings_with(caplog, "event alert") == []


async def test_a_long_real_event_alert_is_logged(rig, index, caplog):
    """RoadToTauEvent's real ones ran up to a week; nothing but the log line comes of it."""
    r = rig(datetime(2025, 2, 22, 0, 9, tzinfo=UTC))
    await r.poll([a for a in alerts_in(HISTORY) if a.tag in EVENT_TAGS], index)

    long = {a.tag for a in alerts_in(HISTORY) if a.tag in EVENT_TAGS and _runs(a) >= 12 * HOUR}
    lines = warnings_with(caplog, "event alert")
    assert len(lines) == len(long) > 0 and all(any(t in line for line in lines) for t in long)
    assert await r.keys() == []


def _runs(alert):
    return alert.expiry - alert.activation


async def test_a_tag_added_to_the_settings_never_posts_its_set_again(rig, index):
    """Injected: the tag of a set that is live and posted is added, as the log suggests."""
    r = rig(NYX_NOW)
    feed = tagged(NYX, "TauGift")
    await r.poll(feed, index)
    r = await r.restart(settings=AlertsSettings(enabled=True, tags=["LotusGift", "TauGift"]))
    await r.poll(feed, index)
    r = await r.restart(settings=AlertsSettings(enabled=True, event_tags=["TauGift"]))
    await r.poll(feed, index)

    assert r.channel.titles() == [OTHER]


@pytest.mark.parametrize(
    "before,after,title",
    [
        (None, "LotusGift", OTHER),
        ("LotusGift", None, "From the Lotus"),
        (UNSEEN, "LotusGift", OTHER),
        ("LotusGift", UNSEEN, "From the Lotus"),
        (UNSEEN, "AnotherNewTag", OTHER),
    ],
)
async def test_a_tag_that_changes_never_posts_its_set_again(rig, index, before, after, title):
    """Nyx's gifts, live and posted, change their tag (injected): nothing new goes out, and the set
    still gets its last call and its end."""
    r = rig(NYX_NOW)
    await r.poll(tagged(NYX, before), index)
    r.clock.advance(300)
    await r.poll(tagged(NYX, after), index)
    r = await r.restart()
    await r.poll(tagged(NYX, after)[::-1], index)
    assert r.channel.titles() == [title]

    r.at(datetime(2024, 12, 19, 12, 0, tzinfo=UTC))
    await r.poll(tagged(NYX, after), index)
    assert len(r.channel.messages) == 2 and r.channel.titles()[1].startswith("Last call")
    r.at(datetime(2024, 12, 20, 5, 0, tzinfo=UTC))
    await r.poll([], index)
    assert [card.title for _, card in r.channel.edits] == [
        f"{shown}, now ended" for shown in r.channel.titles()
    ]
    assert await r.sets.open() == []


async def test_a_tag_that_changes_on_some_of_a_set_posts_nothing_either(rig, index):
    """Injected: two of Nyx's four lose their tag, and get it back."""
    r = rig(NYX_NOW)
    first, second, *rest = alerts_in(NYX)
    mixed = [replace(first, tag=None), replace(second, tag=None), *rest]
    for feed in (NYX, mixed, NYX, mixed):
        await r.poll(feed, index)
        r.clock.advance(300)

    assert r.channel.titles() == ["From the Lotus"] and r.channel.edits == []


async def test_a_failed_post_whose_tag_changed_is_still_queued_again(rig, index):
    """Injected: Discord is down for the first post, and the tag changes meanwhile."""
    r = rig(NYX_NOW)
    r.channel.error = DOWN
    await r.poll(tagged(NYX, None), index)
    await r.until_failed("alert::1734051600:1734670740:first")
    r.channel.error = None
    r.clock.advance(3600)
    await r.poll(tagged(NYX, UNSEEN), index)

    assert r.channel.titles() == [OTHER]


@pytest.mark.parametrize(
    "change",
    [
        {"id": "another"},
        {"expiry": datetime(2024, 12, 20, 5, 59, tzinfo=UTC)},
        {"activation": datetime(2024, 12, 13, 2, 0, tzinfo=UTC)},
    ],
    ids=lambda change: next(iter(change)),
)
async def test_alerts_that_are_not_those_of_the_set_post(rig, index, change):
    """Injected: an alert of another tag that differs from the posted ones in one thing."""
    r = rig(NYX_NOW)
    await r.poll(NYX, index)
    await r.poll([*alerts_in(NYX), replace(alerts_in(NYX)[0], tag=UNSEEN, **change)], index)

    assert r.channel.titles() == ["From the Lotus", OTHER]


async def test_a_held_set_that_turns_out_a_gift_posts(rig, index):
    """Injected: the second set of an unknown tag is held; then its alert is tagged as a gift."""
    r = rig(NYX_NOW, settings=AlertsSettings(enabled=True, unknown_weekly_sets=1))
    one, other = daily(UNSEEN, 0, 2)
    await r.poll([one, other], index)
    assert len(r.channel.messages) == 1 and len(await held_keys(r)) == 1
    (key,) = await held_keys(r)
    held = other if str(int(other.activation.timestamp())) in key else one

    await r.poll([replace(held, tag="LotusGift")], index)

    assert r.channel.titles() == [OTHER, "From the Lotus"]


# --- A routine tag cannot flood ----------------------------------------------------------------


def daily(tag, day, number=1, start=NYX_NOW):
    """`number` 24-hour sets of a tag that begin on one day, an hour apart (injected: a real gift
    under another tag, moved)."""
    gift = alerts_in(DAGATH)[0]
    return [
        replace(
            gift,
            id=f"{tag}-{day}-{n}",
            tag=tag,
            activation=start + day * DAY - n * HOUR,
            expiry=start + day * DAY - n * HOUR + 24 * HOUR,
        )
        for n in range(number)
    ]


async def run_days(r, index, days, feed, start=NYX_NOW):
    """One poll a day; `feed` gives each day's alerts."""
    for day in days:
        r.at(start + day * DAY)
        await r.poll(feed(day), index)
        r.clock.advance(300)
        await r.poll(feed(day), index)


def held_logs(caplog):
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == SERVICE and rec.getMessage().startswith("alert set held")
    ]


# What an unfamiliar routine is tagged with: a tag no feed has shown, or nothing.
ROUTINE = pytest.mark.parametrize("tag", [UNSEEN, None], ids=["unknown", "untagged"])


@ROUTINE
async def test_a_daily_routine_posts_five_in_a_week_then_holds(rig, index, caplog, tag):
    """Daily 24-hour alerts (injected)."""
    caplog.set_level(logging.INFO)
    r = rig(NYX_NOW)
    await run_days(r, index, range(7), lambda day: daily(tag, day))

    starts = [card.timestamp for _, (card,) in r.channel.messages]
    assert starts == [NYX_NOW + n * DAY for n in range(5)]
    lines = held_logs(caplog)
    assert len(lines) == 2 and all(f"key={(tag or '').lower()}:" in line for line in lines)
    assert await r.sets.held_since(NYX_NOW - DAY) == 2
    assert await r.sets.held_since(NYX_NOW + 6 * DAY) == 1  # day 6

    await run_days(r, index, range(7, 14), lambda day: daily(tag, day))
    assert len(r.channel.messages) == 10  # five more in the second week
    assert [card.timestamp for _, (card,) in r.channel.messages[5:]] == [
        NYX_NOW + n * DAY for n in range(7, 12)
    ]


@ROUTINE
async def test_no_seven_days_ever_hold_more_posts_of_a_tag_than_allowed(rig, index, tag):
    """Six sets a day for a month (injected): any 168 hours in a row have five posts at most."""
    r = rig(NYX_NOW)
    await run_days(r, index, range(30), lambda day: daily(tag, day, 6))

    async with r.db.conn.execute("SELECT created_at FROM outbox ORDER BY id") as cur:
        times = [datetime.fromisoformat(row[0]) for row in await cur.fetchall()]
    assert len(times) == 25
    for first, sixth in zip(times, times[5:], strict=False):
        assert sixth - first >= 7 * DAY


@ROUTINE
async def test_a_held_set_is_never_posted_late(rig, index, tag):
    """A month-long set is the sixth of its tag (injected): not when the week is over, nor later,
    and nothing is queued, edited or said about it at its end."""
    r = rig(NYX_NOW)
    await r.poll(daily(tag, 0, 5), index)
    later = replace(daily(tag, 1)[0], expiry=NYX_NOW + 40 * DAY)
    for day in range(1, 42):
        r.at(NYX_NOW + day * DAY)
        await r.poll([later] if day < 40 else [], index)

    assert r.channel.titles() == [OTHER] * 5
    assert not any(a.timestamp == later.activation for _, (a,) in r.channel.messages)
    assert await r.sets.open() == [] and len(await held_keys(r)) == 1


@ROUTINE
@pytest.mark.parametrize("backwards", [False, True])
async def test_of_too_many_at_once_the_longest_are_posted_then_the_first_to_end(
    rig, index, tag, backwards
):
    """Seven sets in one poll, in either order (injected): one of 23 hours, five of 24 that end an
    hour apart, and one of a month."""
    *sets, last = daily(tag, 0, 6)
    month = replace(sets[0], id="month", expiry=NYX_NOW + 30 * DAY)
    short = replace(last, expiry=last.expiry - HOUR)
    feed = [short, *sets, month]
    r = rig(NYX_NOW)
    await r.poll(feed[::-1] if backwards else feed, index)

    expected = [month, *sets[:0:-1]]  # all but the last of the five to end, and the short one
    assert await r.keys() == [f"alert:{(tag or '').lower()}:{_span(a)}:first" for a in expected]
    assert len(await held_keys(r)) == 2


async def test_the_gifts_keep_their_places(rig, index):
    """Today's two, between untagged ones that are older and newer (injected): of these, the
    longest is first."""
    r = rig(NOON)
    (day,) = daily(None, 0, 1, NOON)
    month = replace(day, expiry=NOON + 30 * DAY)
    old = replace(day, activation=NOON - 20 * DAY, expiry=NOON + 2 * DAY)
    await r.poll([old, *alerts_in(TODAY), day, month], index)

    posted = [key.removeprefix("alert:").removesuffix(":first") for key in await r.keys()]
    assert posted == [f":{_span(month)}", LONG_SET, SHORT_SET, f":{_span(old)}", f":{_span(day)}"]


@ROUTINE
async def test_sets_nobody_was_shown_do_not_count(rig, index, tag):
    """Discord is down while five sets live and end (injected): their posts never went out, so
    five others do."""
    r = rig(NYX_NOW)
    r.channel.error = DOWN
    await r.poll(daily(tag, 0, 5), index)
    assert len(await r.keys()) == 5
    r.at(NYX_NOW + DAY)
    r.channel.error = None
    await r.poll(daily(tag, 1, 6), index)

    assert len(r.channel.messages) == 5 and len(await held_keys(r)) == 1
    assert all(card.timestamp > NYX_NOW for _, (card,) in r.channel.messages)


@ROUTINE
async def test_previews_do_not_count(rig, index, tag):
    """Publishing is off at first: nobody was shown those (injected)."""
    r = rig(NYX_NOW, enabled=False)
    await r.poll(daily(tag, 0, 5), index)
    assert len(await held_keys(r)) == 0 and len(await r.keys()) == 5
    r = await r.restart(enabled=True)
    r.at(NYX_NOW + HOUR)
    await r.poll([*daily(tag, 0, 5), *daily(tag, 0, 1, NYX_NOW + HOUR)], index)

    assert len(r.channel.messages) == 1 and len(await held_keys(r)) == 0


@ROUTINE
@pytest.mark.parametrize("status", ["pending", "sending", "failed"])
async def test_posts_on_their_way_count(rig, index, tag, status):
    """Five live sets, the posts of which are queued, under way, or failed and to be tried again
    (injected)."""
    r = rig(NYX_NOW)
    await r.tick(daily(tag, 0, 5), index)
    if status == "sending":
        for row in await r.outbox.pending("alert"):
            await r.outbox.mark_sending(row.id)
    if status == "failed":
        await r.outbox.fail_all_pending("alert", "injected")
    await r.tick([*daily(tag, 0, 5), replace(daily(tag, 0)[0], id="x", expiry=NYX_END)], index)

    assert len(await held_keys(r)) == 1 and len(await r.keys()) == 5


async def test_a_post_that_may_have_landed_counts_after_its_sets_end(rig, index):
    """A send that nobody can settle until a restart (injected)."""
    r = rig(NYX_NOW, settings=AlertsSettings(enabled=True, unknown_weekly_sets=1))
    await r.tick(daily(UNSEEN, 0), index)
    (row,) = await r.outbox.pending("alert")
    await r.outbox.mark_sending(row.id)
    r.at(NYX_NOW + 2 * DAY)
    await r.tick(daily(UNSEEN, 2), index)

    assert len(await held_keys(r)) == 1


async def test_a_post_sent_by_a_later_try_counts_after_its_sets_end(rig, index):
    """The first try failed, the second went out (injected)."""
    r = rig(NYX_NOW, settings=AlertsSettings(enabled=True, unknown_weekly_sets=1))
    r.channel.error = DOWN
    (first,) = daily(UNSEEN, 0)
    await r.poll([first], index)
    await r.until_failed(f"alert:{UNSEEN_KEY}:{_span(first)}:first")
    r.channel.error = None
    r.clock.advance(3600)
    await r.poll([first], index)
    assert len(r.channel.messages) == 1
    r.at(NYX_NOW + 2 * DAY)
    await r.poll(daily(UNSEEN, 2), index)

    assert len(r.channel.messages) == 1 and len(await held_keys(r)) == 1


def _span(alert):
    return f"{int(alert.activation.timestamp())}:{int(alert.expiry.timestamp())}"


async def held_keys(r):
    async with r.db.conn.execute("SELECT key FROM alert_sets WHERE held = 1 ORDER BY key") as cur:
        return [row[0] for row in await cur.fetchall()]


async def test_each_unknown_tag_is_counted_on_its_own(rig, index):
    """Two tags no feed has shown, and none, daily (injected)."""
    r = rig(NYX_NOW)
    await run_days(
        r,
        index,
        range(7),
        lambda day: [
            *daily(UNSEEN, day),
            *daily("FornaxBounty", day, 2)[1:],
            *daily(None, day, 3)[2:],
        ],
    )

    async with r.db.conn.execute(
        "SELECT tag, held, COUNT(*) FROM alert_sets GROUP BY tag, held ORDER BY tag, held"
    ) as cur:
        counts = [tuple(row) for row in await cur.fetchall()]
    assert counts == [
        (None, 0, 5),
        (None, 1, 2),
        ("fornaxbounty", 0, 5),
        ("fornaxbounty", 1, 2),
        (UNSEEN_KEY, 0, 5),
        (UNSEEN_KEY, 1, 2),
    ]


async def test_the_same_tag_in_another_case_counts_as_one(rig, index):
    """Injected."""
    r = rig(NYX_NOW)
    spelt = [UNSEEN, UNSEEN.upper(), UNSEEN.lower()]
    await run_days(r, index, range(7), lambda day: daily(spelt[day % 3], day))

    assert len(r.channel.messages) == 5


async def test_a_blank_tag_counts_as_none(rig, index):
    """Injected."""
    r = rig(NYX_NOW)
    spelt = [None, "", "  "]
    await run_days(r, index, range(7), lambda day: daily(spelt[day % 3], day))

    assert len(r.channel.messages) == 5


@pytest.mark.parametrize("tag", ["LotusGift", " lotusgift"])
async def test_a_gift_is_never_held(rig, index, tag):
    """Ten gifts in a week; no real week has had that many (injected)."""
    r = rig(NYX_NOW)
    await run_days(r, index, range(5), lambda day: daily(tag, day, 2))

    assert len(r.channel.messages) == 10
    assert await r.sets.held_since(NYX_NOW - DAY) == 0


async def test_many_real_gifts_at_once_are_never_held(rig, index):
    """The real history, every gift of it and all five untagged alerts live at once (injected:
    their ends are moved out)."""
    alerts = [replace(a, expiry=datetime(2027, 1, 1, tzinfo=UTC)) for a in alerts_in(HISTORY)]
    r = rig(datetime(2026, 11, 30, tzinfo=UTC))
    await r.poll(alerts, index)
    await r.worker.drain_once()

    assert len(r.channel.messages) == len(group(alerts, r.clock.now(), **RULES)) > 10
    assert await r.sets.held_since(NYX_NOW) == 0


async def test_the_guard_survives_restarts(rig, index):
    """A new process every day (injected)."""
    r = rig(NYX_NOW)
    for day in range(7):
        r.at(NYX_NOW + day * DAY)
        r = await r.restart()
        await r.poll(daily(UNSEEN, day), index)
        r = await r.restart()
        await r.poll(daily(UNSEEN, day), index)

    assert len(r.channel.messages) == 5
    assert await r.sets.held_since(NYX_NOW - DAY) == 2


async def test_how_many_a_week_is_a_setting(rig, index):
    r = rig(NYX_NOW, settings=AlertsSettings(enabled=True, unknown_weekly_sets=1))
    await run_days(r, index, range(7), lambda day: daily(UNSEEN, day))

    assert len(r.channel.messages) == 1


@pytest.mark.parametrize(
    "change,posts", [({"tags": ["LotusGift", UNSEEN]}, 6), ({"event_tags": [UNSEEN]}, 5)]
)
async def test_naming_the_tag_in_the_settings_ends_the_holding(rig, index, caplog, change, posts):
    """Either way, from the next set on (injected tag): as a gift it posts, as an event it is
    neither posted nor held."""
    r = rig(NYX_NOW)
    await run_days(r, index, range(6), lambda day: daily(UNSEEN, day))
    assert len(r.channel.messages) == 5 and await r.sets.held_since(NYX_NOW - DAY) == 1
    caplog.clear()

    r = await r.restart(settings=AlertsSettings(enabled=True, **change))
    await run_days(r, index, range(6, 7), lambda day: daily(UNSEEN, day))

    assert len(r.channel.messages) == posts
    assert await r.sets.held_since(NYX_NOW - DAY) == 1
    assert held_logs(caplog) == []


async def test_a_held_set_that_cannot_be_stored_is_not_posted_either(rig, index, monkeypatch):
    """Injected fault: the next poll holds it."""
    r = rig(NYX_NOW)
    await run_days(r, index, range(5), lambda day: daily(UNSEEN, day))
    r.at(NYX_NOW + 5 * DAY)

    async def broken(**kwargs):
        raise RuntimeError("disk")

    with monkeypatch.context() as patch:
        patch.setattr(r.sets, "add", broken)
        with pytest.raises(RuntimeError):
            await r.poll(daily(UNSEEN, 5), index)
    await r.poll(daily(UNSEEN, 5), index)

    assert len(r.channel.messages) == 5 and await r.sets.held_since(NYX_NOW) == 1


async def test_a_held_set_takes_no_number_from_the_ones_posted(rig, index):
    """A gift that shares its start with a held set keeps its plain title (injected)."""
    r = rig(NYX_NOW, settings=AlertsSettings(enabled=True, unknown_weekly_sets=1))
    await r.poll(daily(UNSEEN, 0), index)
    r.at(NYX_NOW + DAY)
    (held,) = daily(UNSEEN, 1)
    await r.poll([held], index)
    assert await r.sets.held_since(NYX_NOW) == 1

    await r.poll([held, replace(held, id="twin", tag=None)], index)

    assert r.channel.titles() == [OTHER, OTHER]


async def test_more_untagged_sets_are_numbered_among_those_posted(rig, index):
    """A held untagged set takes no number either (injected)."""
    r = rig(NYX_NOW, settings=AlertsSettings(enabled=True, unknown_weekly_sets=2))
    long, *_ = daily(None, 0)
    long = replace(long, expiry=NYX_NOW + 3 * DAY)
    others = [replace(long, id=str(n), expiry=long.expiry - n * HOUR) for n in (1, 2)]
    await r.poll([long, *others], index)

    assert r.channel.titles() == [OTHER, "Another alert worth your while"]
    assert len(await held_keys(r)) == 1


async def test_a_held_set_that_grows_stays_held(rig, index):
    """Injected."""
    r = rig(NYX_NOW, settings=AlertsSettings(enabled=True, unknown_weekly_sets=1))
    await r.poll(daily(UNSEEN, 0), index)
    r.at(NYX_NOW + DAY)
    (held,) = daily(UNSEEN, 1)
    await r.poll([held], index)

    await r.poll([held, replace(held, id="more")], index)

    assert len(r.channel.messages) == 1
    assert [card.title for _, card in r.channel.edits] == [f"{OTHER}, now ended"]  # the first one's
    (key,) = await held_keys(r)
    assert (await r.sets.get(key)).edit_due is False


# --- Names -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "node",
    ["SolNode999", "ClanNode1", "SettlementNode999", "PeritaHub2", "TauNode12", "Fornax", ""],
)
@pytest.mark.parametrize(
    "says",
    [None, "", "{node}", "{node} (Tau)", "Tau {node}", "Unknown", "undefined", "Unknown (Tau)"],
)
def test_a_place_nobody_names_is_left_out(index, node, says):
    """The community feed shows a node it does not know as its code; really so for some of its
    other missions ("CrewBattleNode168", "DeimosHub", "SolNode000")."""
    (alert,) = parse_alerts(body(with_fault(document(DAGATH), LOCATION, node))).alerts
    texts = {}
    if says is not None:
        texts = {alert.id: AlertText(says.format(node=node), "", {})}
    (found,) = group([alert], DAGATH_NOW, **RULES)

    (line,) = first_card(show(found, texts, index, nth=0)).description.split("\n")[2:3]

    # "Fornax" is a name like any other, and so is "Tau" with no code after it.
    named = node == "Fornax" and says and "{node}" in says or (node, says) == ("", "Tau {node}")
    place = says.format(node=node).strip() if named else ""
    assert line == "**Dagath Blueprint**: Extermination" + (f", {place}" if place else "")


@pytest.mark.parametrize(
    "says",
    [
        "DeimosHub",
        "TennoConBHUB6",
        "EventNode38",
        "Perita12",
        "Tau_Hub",
        "Fornax (/Lotus/Tau)",
        "/Lotus/Fornax (Tau)",
    ],
)
def test_a_code_or_a_path_is_no_place(index, says):
    """The first three are real answers of the community feed, for missions that are no alerts;
    the others are injected. The item list has this node's name."""
    assert node_text("SolNode147", AlertText(says, "", {}), index) == "Cinxia"


def test_a_node_given_as_a_path_is_still_that_node(index):
    """Injected."""
    assert node_text("/Lotus/Nodes/SolNode147", None, index) == "Cinxia"


def test_an_items_name_is_never_taken_for_a_places(index):
    """Injected: a node whose code is the end of some item's path."""
    assert index.resolve("RoadToTauEventResource", {}) == "Moonflesh"
    assert node_text("RoadToTauEventResource", None, index) == ""


def test_a_node_the_item_list_has_by_its_code_is_left_out():
    """Injected: the list has an entry for it, but no name yet."""
    for name in ("TauNode12", "Unknown", "", "/Lotus/Tau"):
        assert node_text("TauNode12", None, ItemNameIndex({"TauNode12": name})) == ""


LOCATION = ("Alerts", 0, "MissionInfo", "location")
MISSION = ("Alerts", 0, "MissionInfo", "missionType")
REWARD = ("Alerts", 0, "MissionInfo", "missionReward", "items", 0)


@pytest.mark.parametrize(
    "code,said",
    [
        ("MT_RACKET", "Racket"),
        ("MT_CONVOY_DEFENSE", "Convoy Defense"),
        ("MT_Nightwalk", "Nightwalk"),
        ("TAU_FLORA_DEFENSE", "Tau Flora Defense"),
        ("RingwayRun", "Ringway Run"),
        ("mt_racket", "Racket"),
        ("Zy'Kar", "Zy'Kar"),
        ("MT_DEFAULT", ""),  # the published table calls it Unknown
        ("MT_", ""),
        ("MT_17", ""),
        ("/Lotus/Types/Missions/Racket", ""),
        ("", ""),
        (None, ""),
    ],
)
@pytest.mark.parametrize("says", [None, "", "{code}", "Unknown"])
def test_an_unseen_mission_is_said_in_words_or_left_out(index, code, said, says):
    """Codes no feed has shown (injected), with the community feed silent or repeating them."""
    (alert,) = parse_alerts(body(with_fault(document(DAGATH), MISSION, code))).alerts
    texts = {alert.id: AlertText("", (says or "").format(code=code or ""), {})} if says else {}
    (found,) = group([alert], DAGATH_NOW, **RULES)

    (line,) = first_card(show(found, texts, index, nth=0)).description.split("\n")[2:3]

    assert line == "**Dagath Blueprint**: " + (f"{said}, M Prime" if said else "M Prime")


def test_a_code_the_community_feed_spells_out_is_said_in_words(index):
    """Really so on 2026-11-30, for missions that are no alerts: "D T_ A L C H E M Y"."""
    (alert,) = alerts_in(DAGATH)
    (found,) = group([alert], DAGATH_NOW, **RULES)
    text = AlertText("", "D T_ S H R I N E_ D E F E N S E", {})

    card = first_card(show(found, {alert.id: text}, index, nth=0))

    assert "**Dagath Blueprint**: Shrine Defense, M Prime" in card.description


def test_every_place_of_a_whole_real_community_feed_is_a_name_or_left_out(index):
    """The places of every mission in the capture of 2026-10-26, alerts or not."""
    feed = json.loads((CAPTURED.parent / "2026-10-26" / "wfcd_pc.json").read_bytes())
    places = set()

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get("node"), str):
                places.add(value["node"])
            value = list(value.values())
        if isinstance(value, list):
            for inner in value:
                walk(inner)

    walk(feed)
    assert len(places) > 50
    shown = {p: cards_module.node_text("", AlertText(p, "", {}), index) for p in places}

    dropped = {place for place, name in shown.items() if not name}
    assert all(re.search(r"Node\d+$|H(UB|ub)\d*$", place) for place in dropped), dropped
    assert all(name == place for place, name in shown.items() if name)
    assert not any(re.search(r"Node\d|H(UB|ub)\d*$", name) for name in shown.values())


@pytest.mark.parametrize(
    "path,said",
    [
        ("/Lotus/Types/Items/Tau/LashaliBloom", "Lashali Bloom"),
        (
            "/Lotus/StoreItems/Types/Recipes/Weapons/BryskoBarrelBlueprint",
            "Brysko Barrel Blueprint",
        ),
        (
            "/Lotus/Types/Recipes/WarframeRecipes/FornaxHelmetBlueprint",
            "Fornax Neuroptics Blueprint",
        ),
        ("/Lotus/Types/Game/Projections/OmniaVoidRelicA", "Omnia Void Relic A"),
        ("/Lotus/Types/Items/MiscItems/Tau_Steel_Essence", "Tau Steel Essence"),
        ("TauSteelEssence", "Tau Steel Essence"),
        ("/Lotus/Types/Items/Tau/0017", "A reward I cannot name"),
        ("/Lotus/Types/Items/Tau/", "A reward I cannot name"),
        ("\u200b", "A reward I cannot name"),
        ("", "A reward I cannot name"),
    ],
)
@pytest.mark.parametrize("count", [1, 3])
def test_an_unseen_reward_is_said_in_words(index, path, said, count):
    """Paths no feed has shown (injected), the community feed behind as on a launch day."""
    doc = document(DAGATH)
    reward = {"countedItems": [{"ItemType": path, "ItemCount": count}], "credits": 10000}
    doc["Alerts"][0]["MissionInfo"]["missionReward"] = reward

    ((card, *_),), _, _ = cards_of(doc, DAGATH_NOW, index)

    many = f"{count}x " if count > 1 and "cannot" not in said and said else ""
    assert f"**{many}{said}**: Extermination, M Prime\n" in card.description


def test_nothing_at_all_still_says_something_true(index):
    """Dagath's alert with no mission, place, reward or credits (injected fault)."""
    doc = with_fault(document(DAGATH), ("Alerts", 0, "MissionInfo"), {})

    ((card, *later),), skipped, _ = cards_of(doc, DAGATH_NOW, index)

    assert skipped == ()
    for one in (card, *later):
        assert one.description.split("\n\n")[1:] == ["**A reward I cannot name**"]


@pytest.mark.parametrize("name", ["BryskoPart", "SolNode999", "Tau_Bloom2X", "Lashalibloom"])
def test_a_code_the_community_feed_gives_for_a_name_is_not_shown(index, name):
    """Injected: the code's own words are better."""
    doc = with_fault(document(DAGATH), REWARD, "/Lotus/Types/Items/Tau/LashaliBloom")
    (alert,) = parse_alerts(body(doc)).alerts
    text = AlertText("", "", {alert.rewards[0].item_type: name})
    (found,) = group([alert], DAGATH_NOW, **RULES)

    card = first_card(show(found, {alert.id: text}, index, nth=0))

    assert "**Lashali Bloom**: Extermination" in card.description


def test_no_name_of_the_whole_real_item_list_is_lost(index):
    """Every one of the list of 2026-10-24 is as good a name as it was: only those run together
    (and the three with a slash) are refused, as before."""
    items = json.loads((CAPTURED.parent / "2026-10-24" / "wfcd_items_names.json").read_bytes())
    assert len(items) > 17000
    refused = [
        item["name"]
        for item in items
        if not names_module._usable(item["name"], item["uniqueName"])
        and not names_module.is_garbled(item["name"], item["uniqueName"])
    ]

    assert len(refused) < 5 and all("/" in name for name in refused)
    assert all(names_module.tidy(i["name"]) == " ".join(i["name"].split()) for i in items)


# --- Discord's limits --------------------------------------------------------------------------


def crowd(number, name="x" * 300, rewards=1):
    """`number` copies of Dagath's alert in one set, with rewards of that name (injected)."""
    doc = document(DAGATH)
    (entry,) = doc["Alerts"]
    doc["Alerts"] = []
    for n in range(number):
        one = copy.deepcopy(entry)
        one["_id"]["$oid"] = f"crowd{n}"
        one["MissionInfo"]["missionReward"]["items"] = [
            f"/Lotus/{name}{chr(97 + n % 26)}"
        ] * rewards
        doc["Alerts"].append(one)
    return doc


@pytest.mark.parametrize("number", [25, 26, 60, 1000])
@pytest.mark.parametrize(
    "name",
    ["Forma", "x" * 300, "*" * 299 + "x", "TauPart" * 60],
    ids="short long escaped words".split(),
)
def test_a_long_list_is_cut_with_how_many_more(index, number, name):
    """More and longer names than any real set had (injected)."""
    made, skipped, _ = cards_of(crowd(number, name), DAGATH_NOW, index)

    assert skipped == () and len(made) == 1
    for card in made[0]:
        assert len(card.description) <= DESCRIPTION and message_chars([card]) <= MESSAGE_TOTAL
        assert Card.from_dict(card.to_dict()) == card  # nothing more is cut off
        _, gifts, credits = card.description.split("\n\n")
        lines = gifts.split("\n")
        shown = [line for line in lines if line.startswith("**")]
        more = re.fullmatch(r"and (\d+) more", lines[-1])
        assert len(shown) + (int(more[1]) if more else 0) == number
        assert shown and (more or len(shown) == number)
        assert credits.startswith("10,000 credits c")


def test_a_list_that_fits_is_shown_whole(index):
    made, _, _ = cards_of(crowd(25, "Forma"), DAGATH_NOW, index)

    assert made[0][0].description.count("**: Extermination, M Prime") == 25
    assert "more" not in made[0][0].description


def test_a_list_is_cut_no_sooner_than_it_must_be(index):
    """The longest card that fits is shown whole; one more gift and it is cut (injected)."""
    for number in range(2, 200):
        made, _, _ = cards_of(crowd(number, "x" * 60), DAGATH_NOW, index)
        description = made[0][0].description
        if "\nand " in description:
            break
        whole = description
    line = len("**" + "x" * 61 + "**: Extermination, M Prime\n")
    assert len(whole) + line > DESCRIPTION
    assert len(description) + line > DESCRIPTION - len("and 100 more\n")


def test_every_length_up_to_the_limit_and_past_it_fits(index):
    """One of 49 gifts with a name of every length (injected): the last length that fits is shown
    whole, and nothing is ever cut off by Discord's limit."""
    ((found,),) = [group(alerts_in(DAGATH), DAGATH_NOW, **RULES)]
    shown = show(found, {}, index, nth=0)
    many = [ShownGift("P", "M", ("x" * 70,), 10000)] * 48
    whole = {}
    for build in EVERY_CARD:
        for length in range(1, 140):
            gifts = (*many, ShownGift("P", "M", ("y" * length,), 10000))
            card = build(replace(shown, gifts=gifts))
            assert Card.from_dict(card.to_dict()) == card and len(card.description) <= DESCRIPTION
            if "\nand " not in card.description:
                whole[build] = len(card.description)
    assert list(whole.values()) == [DESCRIPTION] * 4


@pytest.mark.parametrize("number", [2, 9, 10, 11, 99, 100, 101])
def test_the_lines_kept_leave_room_to_say_how_many_more(number):
    """Injected: every room from one line to all of them."""
    lines = ["x" * 10] * number
    size = len("\n".join(lines))
    assert cards_module._fitting(lines, size) == lines
    for room in range(30, size):
        kept = cards_module._fitting(lines, room)
        assert len("\n".join(kept)) <= room
        more = number - (len(kept) - 1)
        assert kept == [*lines[: len(kept) - 1], f"and {more} more"] and more > 0


def test_an_alert_with_many_rewards_names_some_and_counts_the_rest(index):
    """No real alert had more than two (injected)."""
    made, _, _ = cards_of(crowd(1, "*" * 300, rewards=300), DAGATH_NOW, index)

    for card in made[0]:
        assert Card.from_dict(card.to_dict()) == card and message_chars([card]) <= MESSAGE_TOTAL
        (line,) = card.description.split("\n\n")[1].split("\n")
        assert line.count("\\*") >= 10 and re.search(r"\*\* and \d+ more: Extermination", line)


# --- Isolation ---------------------------------------------------------------------------------


@pytest.mark.parametrize("part", ["node_text", "mission_text", "reward_text"])
def test_a_part_that_raises_costs_only_that_part(index, texts, monkeypatch, caplog, part):
    """A bug in one of the namers (injected): the card goes without that part, logged."""

    def broken(*args):
        raise RuntimeError("bug")

    found, _ = group(alerts_in(TODAY), NOON, **RULES)
    plain = first_card(show(found, texts, index, nth=0)).description
    monkeypatch.setattr(cards_module, part, broken)

    card = first_card(show(found, texts, index, nth=0))

    assert_sensible(card)
    lost = {
        "node_text": ["Cinxia (Ceres)", "Valefor (Europa)"],
        "mission_text": ["Interception", "Excavation"],
        "reward_text": ["Exilus Warframe Adapter", "2x Exilus Weapon Adapter"],
    }
    for name, words in lost.items():
        for word in words:
            assert word in plain
            assert (word in card.description) is (name != part)
    assert len([r for r in caplog.records if "RuntimeError" in r.getMessage()]) == 2


async def test_a_list_that_cannot_be_grouped_never_stops_the_stored_sets(
    rig, index, texts, monkeypatch, caplog
):
    """A bug in the grouping (injected): it is raised for the poll to list, after the sets that
    are stored had their turn; nothing is taken for gone from the feed."""
    r = rig(NOON)
    await r.poll(TODAY, index, texts)
    monkeypatch.setattr(service_module, "group", lambda *a, **k: 1 / 0)
    r.at(datetime(2026, 11, 30, 19, 0, tzinfo=UTC))

    with pytest.raises(ZeroDivisionError):
        await r.poll(TODAY, index, texts)

    assert [card.title for _, card in r.channel.edits] == ["From the Lotus, now ended"]
    assert [s.listed for s in await r.sets.open()] == [True]


async def test_a_tag_that_cannot_be_noted_never_stops_a_post(rig, index, monkeypatch):
    """A bug in telling tags apart (injected)."""
    monkeypatch.setattr(service_module, "unknown_tags", lambda *a, **k: 1 / 0)
    r = rig(NOON)

    with pytest.raises(ZeroDivisionError):
        await r.tick(TODAY, index)
    await r.worker.drain_once()

    assert len(r.channel.messages) == 2


async def test_one_set_that_cannot_be_shown_never_stops_another(rig, index, monkeypatch):
    """A bug that one set alone sets off (injected)."""
    real = service_module.show

    def broken(found, *args, **kwargs):
        if found.key == LONG_SET:
            raise RuntimeError("bug")
        return real(found, *args, **kwargs)

    monkeypatch.setattr(service_module, "show", broken)
    r = rig(NOON)
    with pytest.raises(RuntimeError):
        await r.tick(TODAY, index)
    await r.worker.drain_once()

    assert await r.keys() == [f"alert:{SHORT_SET}:first"]


# --- A day like Tau's launch -------------------------------------------------------------------

TAU_ITEMS = [
    "/Lotus/Types/Items/Tau/LashaliBloom",
    "/Lotus/Types/Recipes/WarframeRecipes/FornaxHelmetBlueprint",
    "/Lotus/StoreItems/Types/Gameplay/Tau/Resources/BryskoPart",
    "/Lotus/Types/Game/Projections/OmniaVoidRelic",
]
TAU_NODES = ["TauNode12", "FornaxHub1", "PeritaNode3", "SolNode999"]
TAU_MISSIONS = ["MT_RACKET", "MT_CONVOY_DEFENSE", "MT_NIGHTWALK", "MT_FLORA_DEFENSE"]


def tau_day(tag=None):
    """Today's real alerts with every reward, node and mission code replaced by one no feed has
    shown, and if given the tag too (injected)."""
    doc = document(TODAY)
    for n, entry in enumerate(doc["Alerts"]):
        info = entry["MissionInfo"]
        info["location"], info["missionType"] = TAU_NODES[n], TAU_MISSIONS[n]
        info["missionReward"]["countedItems"][0]["ItemType"] = TAU_ITEMS[n]
        if tag:
            entry["Tag"] = tag
    return doc


@pytest.mark.parametrize("known", [True, False], ids=["item list", "no item list"])
@pytest.mark.parametrize("tag", [None, UNSEEN, "FornaxInformerGift"])
async def test_a_day_of_unseen_content_posts_every_set(rig, index, tag, known):
    r = rig(NOON)
    alerts, skipped = parse_alerts(body(tau_day(tag)))
    await r.poll(alerts, index if known else ItemNameIndex({}))

    assert skipped == ()
    one, two = (card for _, (card,) in r.channel.messages)
    assert [one.title, two.title] == ([OTHER, OTHER] if tag else ["From the Lotus"] * 2)
    assert one.description.split("\n\n")[1:] == [
        "**Lashali Bloom**: Racket\n**2x Fornax Neuroptics Blueprint**: Convoy Defense",
        "10,000 credits come with each.",
    ]
    assert two.description.split("\n\n")[1:] == [
        "**Brysko Part**: Nightwalk\n**Omnia Void Relic**: Flora Defense",
        "10,000 credits come with each.",
    ]
    for card in (one, two):
        assert_sensible(card)


async def test_a_day_of_unseen_content_is_seen_through_to_its_end(rig, index):
    """The last call and the end of the same day (injected), Discord down for an hour at first."""
    r = rig(datetime(2026, 11, 16, 19, 5, tzinfo=UTC))
    alerts = parse_alerts(body(tau_day(UNSEEN))).alerts
    r.channel.all_raise(DOWN)
    await r.poll(alerts, index)
    await r.until_failed(f"alert:{UNSEEN_KEY}:1794855600:1796065200:first")
    r.channel.all_raise(None)
    while r.clock.now() < datetime(2026, 11, 30, 20, 30, tzinfo=UTC):
        await r.poll([a for a in alerts if a.expiry > r.clock.now()], index)
        r.clock.advance(1800)

    assert r.channel.titles() == [OTHER, OTHER, "Last call: an alert worth your while"]
    assert [card.title for _, card in r.channel.edits] == [
        f"{OTHER}, now ended",
        "Last call: an alert worth your while, now ended",
        f"{OTHER}, now ended",
    ]
    for cards in r.channel.shown.values():
        assert_sensible(cards[0])


@pytest.mark.parametrize("who", ["community", "items"])
async def test_a_day_of_unseen_content_waits_while_the_community_feed_cannot_name_it(
    rig, index, who, caplog
):
    """Either name source at its worst on the day (injected), with the community feed up: no card
    with a name made from a code ("Lashali Bloom"), as on Tau's release day (2026-12-09). The sets
    wait for their names, and say so once; a mission type is never waited
    for (the card leaves it out)."""
    alerts = parse_alerts(body(tau_day())).alerts
    nonsense = AlertText("SolNode999", "M T_ R A C K E T", {item: "" for item in TAU_ITEMS})
    texts = {a.id: nonsense for a in alerts} if who == "community" else {}
    names = {item: "\ud800" for item in TAU_ITEMS} if who == "items" else {}
    r = rig(NOON)
    with caplog.at_level(logging.INFO, logger="amir.alerts.service"):
        await r.poll(alerts, ItemNameIndex(names), texts)
        await r.poll(alerts, ItemNameIndex(names), texts)

    assert r.channel.messages == [] and await r.sets.open() == []
    waiting = [m for m in caplog.messages if "waits for names" in m]
    assert len(waiting) == 2  # each set once
    assert "/Lotus/Types/Items/Tau/LashaliBloom" in waiting[0]
    assert not any(mission in m for m in waiting for mission in TAU_MISSIONS)


async def test_with_the_community_feed_down_unseen_content_is_named_as_before(rig, index):
    """The community feed could not be read at all: nothing can tell new content from old, and
    the cards name what they can, as before."""
    alerts = parse_alerts(body(tau_day())).alerts
    r = rig(NOON)
    await r.poll(alerts, ItemNameIndex({}), None)
    for _, (card,) in r.channel.messages:
        assert_sensible(card)
    assert "**Lashali Bloom**: Racket\n" in r.channel.messages[0][1][0].description
