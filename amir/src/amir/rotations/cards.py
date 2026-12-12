"""The weekly card: the Circuit's Warframes, its Steel Path weapons and Teshin's reward. Pure: no
I/O, no discord imports.

Whatever the feeds hold, a card is made of what there is: a list without names is left out, and a
cost that cannot be read is not mentioned.

Feed text is escaped here and nowhere else. A week's card has one identity (title and timestamp,
the week's start), with Teshin's part or without, and no other week's card shares it.
"""

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import replace

from amir import persona
from amir.alerts.names import code_words, is_name, mission_names, node_text, tidy
from amir.baro.names import ItemNameIndex
from amir.publishing.cards import Card, CardField
from amir.publishing.sanitize import feed_text
from amir.worldstate.official import ArchonWeek, CircuitWeek
from amir.worldstate.wfcd import ArchonPlaces, SteelPath, next_reward

log = logging.getLogger(__name__)

ROTATIONS_COLOR = 0x6F8396
FOOTER_LABEL = "Weekly rotations"


# The shard each Archon brings, by the official feed's boss code (the wiki's Archon Hunt page,
# read 2026-12-09: Amar Crimson, Nira Amber, Boreal Azure). Name the shard,
# not the Archon. A boss not here is not shown.
ARCHON_SHARDS = {
    "SORTIE_BOSS_AMAR": "Crimson Archon Shard",
    "SORTIE_BOSS_NIRA": "Amber Archon Shard",
    "SORTIE_BOSS_BOREAL": "Azure Archon Shard",
}
_PLANET = re.compile(r"^(.*\S)\s+\(([^()]+)\)$")


def archon_text(
    archon: ArchonWeek | None, places: ArchonPlaces | None, index: ItemNameIndex
) -> str | None:
    """The week's Archon Hunt as "Amber Archon Shard." and, on the next line, "Spy on Elara, ...
    (Jupiter).", or None if any part has no name: never a code or
    a guess. The places come from the item list; their
    planet from the community feed, for the same week only."""
    if archon is None or not archon.missions:
        return None
    shard = ARCHON_SHARDS.get(archon.boss)
    table = mission_names()
    names = [table.get(mission) for mission, _ in archon.missions]
    nodes = [node_text(node, None, index) for _, node in archon.missions]
    if shard is None or not all(names) or not all(nodes):
        return None
    planet = ""
    if places is not None and places.activation == archon.activation:
        found = [_PLANET.match(place) for place in places.places]
        if len(found) == len(nodes) and all(found):
            planets = {m.group(2) for m in found}
            if [m.group(1) for m in found] == nodes and len(planets) == 1:
                planet = f" ({planets.pop()})"
    parts = ", ".join(f"{name} on {node}" for name, node in zip(names, nodes, strict=True))
    return feed_text(f"{shard}.\n{parts}{planet}.")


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


def extra_cards(archon: str | None, descendia: Sequence[str]) -> list[Card]:
    """The week's own boxes under its card, in the same message (a box's title is drawn larger
    than a field's): the Archon Hunt, then Descendia's rewards."""
    boxes = []
    if archon:
        boxes.append(
            Card(title=persona.ROTATIONS_ARCHON, description=archon, color=ROTATIONS_COLOR)
        )
    if descendia:
        boxes.append(
            Card(
                title=persona.ROTATIONS_DESCENDIA,
                description="\n".join(descendia),
                color=ROTATIONS_COLOR,
            )
        )
    return boxes


def week_message(card: Card, extras: Sequence[Card]) -> list[Card]:
    """The week's message: its card, then its boxes, the footer moved to the last of them. The
    card keeps its title and timestamp, by which the post is recognised in the channel."""
    if not extras:
        return [card]
    *between, last = extras
    return [replace(card, footer=None), *between, replace(last, footer=card.footer)]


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
