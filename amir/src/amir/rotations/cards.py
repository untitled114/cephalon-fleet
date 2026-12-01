"""The weekly card: the Circuit's Warframes, its Steel Path weapons and Teshin's reward. Pure: no
I/O, no discord imports.

Whatever the feeds hold, a card is made of what there is: a list without names is left out, and a
cost that cannot be read is not mentioned.

Feed text is escaped here and nowhere else. A week's card has one identity (title and timestamp,
the week's start), with Teshin's part or without, and no other week's card shares it.
"""

import logging
from collections.abc import Iterable
from dataclasses import replace

from amir import persona
from amir.alerts.names import code_words, is_name, tidy
from amir.baro.names import ItemNameIndex
from amir.publishing.cards import Card, CardField
from amir.publishing.sanitize import feed_text
from amir.worldstate.official import CircuitWeek
from amir.worldstate.wfcd import SteelPath, next_reward

log = logging.getLogger(__name__)

ROTATIONS_COLOR = 0x6F8396
FOOTER_LABEL = "Weekly rotations"


def rotation_card(week: CircuitWeek, steel: SteelPath | None, index: ItemNameIndex) -> Card:
    """The card of one week; `steel` is that week's Teshin, None while it is not known."""
    until = int(week.expiry.timestamp())
    lists = (
        (persona.ROTATIONS_CIRCUIT, _names(week.normal, index)),
        (persona.ROTATIONS_STEEL_CIRCUIT, _names(week.hard, index)),
    )
    card = Card(
        title=persona.ROTATIONS_TITLE,
        description=persona.rotations_opening(f"<t:{until}:F> (<t:{until}:R>)"),
        color=ROTATIONS_COLOR,
        timestamp=week.activation,
        # Discord refuses a field without a value.
        fields=tuple(CardField(name, value) for name, value in lists if value),
        footer=persona.footer(FOOTER_LABEL),
    )
    return card if steel is None else with_teshin(card, steel)


def with_teshin(card: Card, steel: SteelPath) -> Card:
    """A week's card that lacked Teshin's part, with it."""
    name = teshin_name(steel.name)
    lines = [name if steel.cost is None else persona.rotations_reward_line(name, steel.cost)]
    coming = next_reward(steel)
    if coming is not None and (name := teshin_name(coming[0])):
        lines.append(persona.rotations_next_line(name))
    return _with_field(card, CardField(persona.ROTATIONS_TESHIN, "\n".join(lines)))


def with_acrithis(card: Card, items: Iterable[str], url: str) -> Card:
    """A week's card with Acrithis's offers as reported at `url`, one to a line, in place of any it
    had."""
    parts = ["\n".join(shown_offers(items)), persona.rotations_credit_line(url)]
    return _with_field(card, CardField(persona.ROTATIONS_ACRITHIS, "\n\n".join(parts)))


def shown_offers(items: Iterable[str]) -> list[str]:
    """Acrithis's offers as a card shows them. They are players' words."""
    return [feed_text(item) for item in items]


def has_teshin(card: Card) -> bool:
    return any(part.name == persona.ROTATIONS_TESHIN for part in card.fields)


def acrithis_offers(card: Card) -> frozenset[str] | None:
    """The offers a card shows, as `shown_offers` gives them; None if it shows none."""
    for part in card.fields:
        if part.name == persona.ROTATIONS_ACRITHIS:
            return frozenset(part.value.split("\n\n")[0].split("\n"))
    return None


_LAST = (persona.ROTATIONS_TESHIN, persona.ROTATIONS_ACRITHIS)


def _with_field(card: Card, new: CardField) -> Card:
    """The card with one of its late parts, each in its place whichever comes first."""
    kept = [part for part in card.fields if part.name != new.name]
    late = [part for part in (*kept, new) if part.name in _LAST]
    late.sort(key=lambda part: _LAST.index(part.name))
    return replace(card, fields=(*(p for p in kept if p.name not in _LAST), *late))


def teshin_name(name: str) -> str:
    """One of Teshin's rewards as the card shows it, "" if there is nothing to show. The feed gives
    names; a code in the place of one is split into words."""
    plain = tidy(name)
    if "/" in plain or " " not in plain:
        plain = code_words(plain)
    return feed_text(plain) if is_name(plain) else ""


def _names(codes: Iterable[str], index: ItemNameIndex) -> str:
    names = (tidy(_resolved(code, index)) for code in codes)
    return ", ".join(feed_text(name) for name in names if is_name(name))


def _resolved(code: str, index: ItemNameIndex) -> str:
    try:
        return index.resolve_joined(code)
    except Exception as exc:  # one name that fails must not cost the week its post
        log.error("rotations name not resolved code=%.40r error=%s", code, type(exc).__name__)
        return code_words(code)
