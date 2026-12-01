"""The first post and the last call, on the real alerts: exact texts, escaping, identities."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from amir import persona
from amir.alerts.cards import (
    ALERT_COLOR,
    ALERT_ENDED_COLOR,
    ShownGift,
    ShownSet,
    call_card,
    call_ended_card,
    ended_card,
    first_card,
    show,
)
from amir.alerts.sets import group
from amir.publishing.cards import DESCRIPTION, Card, message_chars
from amir.publishing.sanitize import ZWSP
from amir.worldstate.wfcd import AlertText

from .conftest import DAGATH, EVENTS, HISTORY, NYX, TODAY, UNTAGGED, alerts_in

TODAY_1 = 1796065200  # 2026-11-30 19:00 UTC, the end of today's first set
TODAY_2 = 1796068800  # 2026-11-30 20:00 UTC, the second one's
NYX_END = 1734670740


def sets_at(name, now):
    return group(alerts_in(name), now, tags=["LotusGift"], include_untagged=True)


def shown_today(index, texts):
    return [
        show(found, texts, index, nth=0)
        for found in sets_at(TODAY, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    ]


def test_todays_first_posts(index, texts):
    one, two = shown_today(index, texts)

    card = first_card(one)
    assert card.title == "From the Lotus"
    assert card.description == (
        f"The Lotus has left gifts for you. They keep until <t:{TODAY_1}:F> (<t:{TODAY_1}:R>).\n"
        "\n"
        "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)\n"
        "**2x Exilus Weapon Adapter**: Excavation, Valefor (Europa)\n"
        "\n"
        "10,000 credits come with each."
    )
    assert card.timestamp == datetime(2026, 11, 16, 19, 0, tzinfo=UTC)
    assert card.footer == "Amir Beckett · Gift alerts"
    assert card.color == ALERT_COLOR
    assert card.url is None and card.fields == ()

    assert first_card(two).description == (
        f"The Lotus has left gifts for you. They keep until <t:{TODAY_2}:F> (<t:{TODAY_2}:R>).\n"
        "\n"
        "**Forma**: Survival, V Prime (Venus)\n"
        "**Exilus Weapon Adapter**: Capture, Horend (Deimos)\n"
        "\n"
        "10,000 credits come with each."
    )


def test_todays_last_call(index, texts):
    card = call_card(shown_today(index, texts)[0])

    assert card.title == "Last call from the Lotus"
    assert card.description == (
        "If you have been putting these off, you have until"
        f" <t:{TODAY_1}:F> (<t:{TODAY_1}:R>).\n"
        "\n"
        "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)\n"
        "**2x Exilus Weapon Adapter**: Excavation, Valefor (Europa)\n"
        "\n"
        "10,000 credits come with each."
    )
    assert card.timestamp == datetime(2026, 11, 30, 19, 0, tzinfo=UTC)


def test_todays_ended_post(index, texts):
    card = ended_card(shown_today(index, texts)[0])

    assert card.title == "From the Lotus, now ended"
    assert card.description == (
        f"The time for these ran out on <t:{TODAY_1}:F> (<t:{TODAY_1}:R>)."
        " I do hope you got to them.\n"
        "\n"
        "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)\n"
        "**2x Exilus Weapon Adapter**: Excavation, Valefor (Europa)\n"
        "\n"
        "10,000 credits came with each."
    )
    assert card.timestamp == datetime(2026, 11, 30, 19, 0, tzinfo=UTC)
    assert card.footer == "Amir Beckett · Gift alerts"
    assert card.color == ALERT_ENDED_COLOR != ALERT_COLOR
    assert card.url is None and card.fields == ()


def test_todays_ended_call(index, texts):
    card = call_ended_card(shown_today(index, texts)[0])

    assert card.title == "Last call from the Lotus, now ended"
    assert card.description == (
        f"The time for these ran out on <t:{TODAY_1}:F> (<t:{TODAY_1}:R>).\n"
        "\n"
        "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)\n"
        "**2x Exilus Weapon Adapter**: Excavation, Valefor (Europa)\n"
        "\n"
        "10,000 credits came with each."
    )
    assert card.timestamp == datetime(2026, 11, 30, 19, 0, tzinfo=UTC)
    assert card.footer == "Amir Beckett · Gift alerts"
    assert card.color == ALERT_ENDED_COLOR
    assert card.url is None and card.fields == ()


def test_nyx_without_the_community_feed(index):
    (nyx,) = sets_at(NYX, datetime(2024, 12, 13, 1, 3, tzinfo=UTC))

    card = first_card(show(nyx, {}, index, nth=0))

    assert card.description == (
        f"The Lotus has left gifts for you. They keep until <t:{NYX_END}:F> (<t:{NYX_END}:R>).\n"
        "\n"
        "**Nyx Systems Blueprint**: Survival, Elara\n"
        "**Nyx Neuroptics Blueprint**: Sabotage, Stribog\n"
        "**Nyx Blueprint**: Extermination, M Prime\n"
        "**Nyx Chassis Blueprint**: Interception, Xini\n"
        "\n"
        "10,000 credits come with each."
    )


def test_a_single_gift(index):
    (dagath,) = sets_at(DAGATH, datetime(2026, 1, 15, 7, 16, tzinfo=UTC))
    shown = show(dagath, {}, index, nth=0)

    assert first_card(shown).description == (
        "The Lotus has left a gift for you. It keeps until <t:1771441200:F> (<t:1771441200:R>).\n"
        "\n"
        "**Dagath Blueprint**: Extermination, M Prime\n"
        "\n"
        "10,000 credits come with it."
    )
    assert call_card(shown).description.startswith(
        "If you have been putting this off, you have until <t:1771441200:F>"
    )
    assert ended_card(shown).description == (
        "The time for this ran out on <t:1771441200:F> (<t:1771441200:R>)."
        " I do hope you got to it.\n"
        "\n"
        "**Dagath Blueprint**: Extermination, M Prime\n"
        "\n"
        "10,000 credits came with it."
    )
    assert call_ended_card(shown).description.startswith(
        "The time for this ran out on <t:1771441200:F> (<t:1771441200:R>).\n"
    )


def test_an_untagged_alert_is_not_called_a_gift_from_the_lotus(index):
    weekend = sets_at(UNTAGGED, datetime(2025, 1, 10, 16, 5, tzinfo=UTC))[0]
    shown = show(weekend, {}, index, nth=0)

    card = first_card(shown)

    assert card.title == "An alert worth your while"
    assert card.description == (
        "Someone is being generous. The offer stands until"
        " <t:1736784000:F> (<t:1736784000:R>).\n"
        "\n"
        "**Anemic Agility**: Sabotage, Ishtar\n"
        "\n"
        "30,000 credits come with it."
    )
    assert call_card(shown).title == "Last call: an alert worth your while"
    assert ended_card(shown).title == "An alert worth your while, now ended"
    assert call_ended_card(shown).title == "Last call: an alert worth your while, now ended"


def test_two_rewards_of_one_alert_are_both_shown(index):
    found = sets_at(EVENTS, datetime(2025, 2, 22, 0, 9, tzinfo=UTC))[0]

    card = first_card(show(found, {}, index, nth=0))

    assert "**Forma**: " in card.description
    assert "**5x Universal Medallion**: " in card.description
    assert "**Orokin Catalyst** and **Orokin Reactor**: Rescue, Metis" in card.description


def test_three_rewards_are_joined_with_a_comma(index):
    (nyx,) = sets_at(NYX, datetime(2024, 12, 13, 1, 3, tzinfo=UTC))
    gift = replace(show(nyx, {}, index, nth=0).gifts[0], rewards=("A", "B", "C"))
    shown = replace(show(nyx, {}, index, nth=0), gifts=(gift,))

    assert "**A**, **B** and **C**: Survival, Elara" in first_card(shown).description


def test_credits_that_differ_are_shown_per_gift(index, texts):
    one = shown_today(index, texts)[0]
    richer = replace(one, gifts=(replace(one.gifts[0], credits=30000), one.gifts[1]))

    description = first_card(richer).description

    assert "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres), with 30,000 credits\n" in (
        description
    )
    assert description.endswith("Excavation, Valefor (Europa), with 10,000 credits")
    assert "come with" not in description


def test_no_credits_are_not_mentioned(index, texts):
    one = shown_today(index, texts)[0]
    poor = replace(one, gifts=tuple(replace(g, credits=0) for g in one.gifts))
    mixed = replace(one, gifts=(replace(one.gifts[0], credits=0), one.gifts[1]))

    assert "credits" not in first_card(poor).description
    assert first_card(mixed).description.count("credits") == 1


def test_an_alert_that_only_pays_credits_is_still_shown(index, texts):
    one = shown_today(index, texts)[0]
    bare = replace(one, gifts=(replace(one.gifts[0], rewards=()), one.gifts[1]))

    description = first_card(bare).description

    assert "**10,000 credits**: Interception, Cinxia (Ceres)\n" in description
    assert "**2x Exilus Weapon Adapter**: Excavation, Valefor (Europa), with 10,000 credits" in (
        description
    )

    nothing = replace(bare, gifts=(replace(bare.gifts[0], credits=0),))
    assert f"**{persona.ALERT_REWARD_UNKNOWN}**: Interception" in first_card(nothing).description


def test_hostile_names_cannot_ping_or_format(index, texts):
    """Feed text is escaped once, here: names.py and shown_json hold it plain."""
    gift = ShownGift(
        place="@everyone <@&7> Ceres",
        mission="**loud** <#12> ||hush||",
        rewards=("_sly_ `code` ~gone~ > @here \\",),
        credits=10000,
    )
    one = replace(shown_today(index, texts)[0], gifts=(gift,))

    for card in (build(one) for build in EVERY_CARD):
        line = card.description.split("\n")[2]
        assert line == (
            f"**\\_sly\\_ \\`code\\` \\~gone\\~ \\> @{ZWSP}here \\\\**: "
            f"\\*\\*loud\\*\\* <{ZWSP}#12\\> \\|\\|hush\\|\\|, "
            f"@{ZWSP}everyone <{ZWSP}@&7\\> Ceres"
        )


def test_a_hostile_community_feed_never_reaches_the_card_raw(index):
    found = sets_at(TODAY, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))[1]
    forma, _ = found.alerts
    evil = AlertText(
        place="Venus\n# @everyone",
        mission="[click](https://example.invalid)",
        rewards={forma.rewards[0].item_type: "**Free**\n<@1> [x](https://example.invalid)"},
    )

    description = first_card(show(found, {forma.id: evil}, index, nth=0)).description

    # A path or a link is never a usable name, so the next best name is shown instead.
    assert f"**Forma**: Survival, Venus # @{ZWSP}everyone\n" in description
    assert "](" not in description and "@everyone" not in description


def test_shown_text_is_stored_plain_and_complete(index, texts):
    one = shown_today(index, texts)[0]

    stored = json.loads(json.dumps(one.to_dict()))

    assert stored == {
        "tag": "LotusGift",
        "nth": 0,
        "activation": "2026-11-16T19:00:00+00:00",
        "expiry": "2026-11-30T19:00:00+00:00",
        "gifts": [
            {
                "place": "Cinxia (Ceres)",
                "mission": "Interception",
                "rewards": ["Exilus Warframe Adapter"],
                "credits": 10000,
            },
            {
                "place": "Valefor (Europa)",
                "mission": "Excavation",
                "rewards": ["2x Exilus Weapon Adapter"],
                "credits": 10000,
            },
        ],
    }
    assert ShownSet.from_dict(stored) == one
    assert first_card(ShownSet.from_dict(stored)) == first_card(one)


EVERY_CARD = (first_card, call_card, ended_card, call_ended_card)


def every_real_set(index):
    for name in (TODAY, NYX, DAGATH, UNTAGGED, EVENTS, HISTORY):
        now = min(a.activation for a in alerts_in(name))
        for found in sets_at(name, now):
            yield show(found, {}, index, nth=0)


def test_no_two_cards_share_an_identity(index):
    """Every real set, and Nyx moved about so that sets share a start or an end. No real feed
    has shown that (injected fault)."""
    shown = {(s.tag, s.activation, s.expiry): s for s in every_real_set(index)}
    assert len(shown) > 15
    # Sets that share a start or an end differ in `nth`.
    nyx = next(s for s in shown.values() if s.activation == datetime(2024, 12, 13, 1, tzinfo=UTC))
    crowd = [replace(nyx, nth=n, expiry=nyx.expiry + timedelta(days=n)) for n in range(1, 4)]
    crowd += [replace(nyx, nth=n, activation=nyx.activation - timedelta(days=n)) for n in (4, 5)]

    cards = [build(s) for s in [*shown.values(), *crowd] for build in EVERY_CARD]

    identities = [card.identity() for card in cards]
    assert len(set(identities)) == len(identities)
    # Within a set, every card has its own title; the post and the call differ in timestamp too.
    for posts in zip(cards[::4], cards[1::4], cards[2::4], cards[3::4], strict=True):
        assert len({card.title for card in posts}) == 4
        assert posts[0].timestamp != posts[1].timestamp


@pytest.mark.parametrize(
    "tag,titles,calls,ended",
    [
        (
            "LotusGift",
            [
                "From the Lotus",
                "More from the Lotus",
                "More from the Lotus (3)",
            ],
            [
                "Last call from the Lotus",
                "Last call for more from the Lotus",
                "Last call for more from the Lotus (3)",
            ],
            [
                "From the Lotus, now ended",
                "More from the Lotus, now ended",
                "More from the Lotus (3), now ended",
            ],
        ),
        (
            None,
            [
                "An alert worth your while",
                "Another alert worth your while",
                "Another alert worth your while (3)",
            ],
            [
                "Last call: an alert worth your while",
                "Last call: another alert worth your while",
                "Last call: another alert worth your while (3)",
            ],
            [
                "An alert worth your while, now ended",
                "Another alert worth your while, now ended",
                "Another alert worth your while (3), now ended",
            ],
        ),
    ],
)
def test_titles(tag, titles, calls, ended):
    assert [persona.alert_title(tag, n) for n in range(3)] == titles
    assert [persona.alert_call_title(tag, n) for n in range(3)] == calls
    assert [persona.alert_ended_title(tag, n) for n in range(3)] == ended
    assert [persona.alert_call_ended_title(tag, n) for n in range(3)] == [
        f"{call}, now ended" for call in calls
    ]
    assert persona.alert_title("SomethingNew", 0) == "An alert worth your while"
    assert len({persona.alert_call_title(tag, n) for n in range(50)}) == 50


def test_cards_are_plain_text_and_fit_one_message(index):
    for shown in every_real_set(index):
        for card in (build(shown) for build in EVERY_CARD):
            text = card.title + card.description + (card.footer or "")
            assert all(ord(c) < 128 or c in "·" for c in text), text
            assert message_chars([card]) < DESCRIPTION
            assert Card.from_dict(card.to_dict()) == card


def test_a_gift_title_stays_the_same_when_the_set_grows(index, texts):
    one = shown_today(index, texts)[0]
    fewer = replace(one, gifts=one.gifts[:1])

    assert first_card(fewer).identity() == first_card(one).identity()
    assert call_card(fewer).identity() == call_card(one).identity()
    assert ended_card(fewer).identity() == ended_card(one).identity()
    assert call_ended_card(fewer).identity() == call_ended_card(one).identity()


def test_a_very_long_name_is_cut(index, texts):
    one = shown_today(index, texts)[0]
    long = replace(one.gifts[0], rewards=("x" * 5000,))

    line = first_card(replace(one, gifts=(long, one.gifts[1]))).description.split("\n")[2]

    assert len(line) < 250 and "…**: Interception" in line
