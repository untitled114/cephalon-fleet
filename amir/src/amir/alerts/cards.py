"""The cards about an alert set: the first post, the last call, and what each becomes once the
set is over. Pure: no I/O, no discord imports.

A card is built from a `ShownSet`, the plain text worked out when the set was first seen (and
again when it grew) and kept in the database, so a retry, the last call and the end need no feed.

Whatever the feeds hold, a card is made: a part that cannot be named is left out, a reward without
a name is called one, and a list too long for Discord says how many more there are.

Feed text is escaped here and nowhere else. No two cards share an identity (title, url,
timestamp), or one post could be taken for another: a set's cards have four different titles, and
sets that share a start or an end carry different numbers (`nth`), which their titles show. Titles
hold no feed text and stay the same when a set grows.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from amir import persona
from amir.alerts.names import (
    mission_named,
    mission_text,
    node_text,
    place_named,
    reward_named,
    reward_text,
)
from amir.alerts.sets import AlertSet
from amir.baro.names import ItemNameIndex
from amir.publishing.cards import DESCRIPTION, Card
from amir.publishing.sanitize import feed_text
from amir.worldstate.official import OfficialAlert
from amir.worldstate.wfcd import AlertText

log = logging.getLogger(__name__)

ALERT_COLOR = 0x7D6BB0
ALERT_ENDED_COLOR = 0x5C5C66
FOOTER_LABEL = "Gift alerts"
# How many rewards of one gift are named; no real one had more than two.
REWARDS_NAMED = 10


@dataclass(frozen=True)
class ShownGift:
    """One alert as plain text. A place or a mission nobody could name is ""."""

    place: str
    mission: str
    rewards: tuple[str, ...]
    credits: int


@dataclass(frozen=True)
class ShownSet:
    """What the posts about a set show, as plain text."""

    tag: str | None
    nth: int
    activation: datetime
    expiry: datetime
    gifts: tuple[ShownGift, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "activation": self.activation.isoformat(),
            "expiry": self.expiry.isoformat(),
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "ShownSet":
        return cls(
            tag=d["tag"],
            nth=d["nth"],
            activation=datetime.fromisoformat(d["activation"]),
            expiry=datetime.fromisoformat(d["expiry"]),
            gifts=tuple(
                ShownGift(g["place"], g["mission"], tuple(g["rewards"]), g["credits"])
                for g in d["gifts"]
            ),
        )


def show(
    found: AlertSet,
    texts: Mapping[str, AlertText],
    index: ItemNameIndex,
    *,
    nth: int,
    strict: bool = False,
) -> ShownSet:
    """Everything the posts need, in the best names known now. `strict` (the community feed was
    read): a mission type no list names is left out, never named from its code."""
    return ShownSet(
        tag=found.tag,
        nth=nth,
        activation=found.activation,
        expiry=found.expiry,
        gifts=tuple(_gift(alert, texts.get(alert.id), index, strict) for alert in found.alerts),
    )


def _gift(
    alert: OfficialAlert, text: AlertText | None, index: ItemNameIndex, strict: bool = False
) -> ShownGift:
    named = not strict or _known(alert, lambda: mission_named(alert.mission_type, text))
    return ShownGift(
        place=_named(alert, lambda: node_text(alert.node, text, index)),
        mission=_named(alert, lambda: mission_text(alert.mission_type, text)) if named else "",
        rewards=tuple(
            _named(alert, lambda r=reward: reward_text(r, text, index))
            or persona.ALERT_REWARD_UNKNOWN
            for reward in alert.rewards
        ),
        credits=alert.credits,
    )


def unnamed(
    alerts: Sequence[OfficialAlert], texts: Mapping[str, AlertText] | None, index: ItemNameIndex
) -> list[str]:
    """The codes of what nobody can name yet among `alerts`: places and rewards the community feed
    cannot name, whether it lists the alert yet or not, and no list knows (a mission type no list
    names never holds a set: the card leaves it out). A card with a code or a gap where a name goes
    is not posted.
    `texts` is None when the community feed could not be read: then nothing waits, and the cards
    name what they can, as before."""
    if texts is None:
        return []
    return [code for alert in alerts for code in _unnamed_parts(alert, texts.get(alert.id), index)]


def _unnamed_parts(alert: OfficialAlert, text: AlertText | None, index: ItemNameIndex) -> list[str]:
    missing: list[str] = []
    if not _known(alert, lambda: place_named(alert.node, text, index)):
        missing.append(alert.node)
    for reward in alert.rewards:
        if not _known(alert, lambda r=reward: reward_named(r, text, index)):
            missing.append(reward.item_type)
    return missing


def unknown_missions(
    alerts: Sequence[OfficialAlert], texts: Mapping[str, AlertText] | None
) -> list[str]:
    """The mission codes among `alerts` that no list names, while the community feed is read (a
    card leaves those missions out, and the owner is told once)."""
    if texts is None:
        return []
    return sorted(
        {
            a.mission_type
            for a in alerts
            if not _known(a, lambda a=a: mission_named(a.mission_type, texts.get(a.id)))
        }
    )


def _known(alert: OfficialAlert, check: Callable[[], bool]) -> bool:
    """A check of one part, or False: a part that fails to be checked is not known."""
    try:
        return check()
    except Exception as exc:
        log.error("alert part not checked alert=%.40r error=%s", alert.id, type(exc).__name__)
        return False


def _named(alert: OfficialAlert, name: Callable[[], str]) -> str:
    """One part of an alert, or "": a part that fails must not cost the set its post."""
    try:
        return name()
    except Exception as exc:
        log.error("alert part not named alert=%.40r error=%s", alert.id, type(exc).__name__)
        return ""


def first_card(shown: ShownSet) -> Card:
    return _card(
        shown,
        title=persona.alert_title(shown.tag, shown.nth),
        opening=persona.alert_opening(shown.tag, len(shown.gifts), _times(shown.expiry)),
        timestamp=shown.activation,
    )


def call_card(shown: ShownSet) -> Card:
    return _card(
        shown,
        title=persona.alert_call_title(shown.tag, shown.nth),
        opening=persona.alert_call_opening(len(shown.gifts), _times(shown.expiry)),
        timestamp=shown.expiry,
    )


def ended_card(shown: ShownSet) -> Card:
    """What the first post shows once the set is over."""
    return _card(
        shown,
        title=persona.alert_ended_title(shown.tag, shown.nth),
        opening=persona.alert_ended_opening(len(shown.gifts), _times(shown.expiry)),
        timestamp=shown.expiry,
        over=True,
    )


def call_ended_card(shown: ShownSet) -> Card:
    """What the last call shows once the set is over."""
    return _card(
        shown,
        title=persona.alert_call_ended_title(shown.tag, shown.nth),
        opening=persona.alert_call_ended_opening(len(shown.gifts), _times(shown.expiry)),
        timestamp=shown.expiry,
        over=True,
    )


def _card(
    shown: ShownSet, *, title: str, opening: str, timestamp: datetime, over: bool = False
) -> Card:
    return Card(
        title=title,
        description=_description(opening, shown.gifts, over=over),
        color=ALERT_ENDED_COLOR if over else ALERT_COLOR,
        timestamp=timestamp,
        footer=persona.footer(FOOTER_LABEL),
    )


def _description(opening: str, gifts: Sequence[ShownGift], *, over: bool) -> str:
    """One line for each gift; then their credits, if they all pay the same."""
    amounts = {gift.credits for gift in gifts}
    each = len(amounts) > 1 or not all(gift.rewards for gift in gifts)
    lines = [_gift_line(gift, with_credits=each) for gift in gifts]
    amount = 0 if each else gifts[0].credits
    ending = [persona.alert_credits_line(len(gifts), amount, over=over)] if amount > 0 else []
    room = DESCRIPTION - sum(len(part) + len("\n\n") for part in [opening, *ending])
    return "\n\n".join([opening, "\n".join(_fitting(lines, room)), *ending])


def _fitting(lines: Sequence[str], room: int) -> list[str]:
    """The lines, or those that leave room for saying how many more there are."""
    if sum(len(line) + 1 for line in lines) - 1 <= room:
        return list(lines)
    room -= len(persona.alert_more(len(lines)))
    kept: list[str] = []
    for line in lines:
        room -= len(line) + 1
        if room < 0:
            break
        kept.append(line)
    return [*kept, persona.alert_more(len(lines) - len(kept))]


def _gift_line(gift: ShownGift, *, with_credits: bool) -> str:
    amount = gift.credits if with_credits and gift.rewards else 0
    return persona.alert_gift_line(
        _rewards(gift), feed_text(gift.mission), feed_text(gift.place), amount
    )


def _rewards(gift: ShownGift) -> str:
    """An alert may pay several rewards, or (none seen yet) nothing but its credits."""
    names = [f"**{feed_text(name)}**" for name in gift.rewards[:REWARDS_NAMED]]
    more = len(gift.rewards) - len(names)
    if more:
        return f"{', '.join(names)} {persona.alert_more(more)}"
    if not names:
        only = persona.alert_credits(gift.credits) if gift.credits > 0 else None
        return f"**{only or persona.ALERT_REWARD_UNKNOWN}**"
    return " and ".join([", ".join(names[:-1]), names[-1]]) if len(names) > 1 else names[0]


def _times(dt: datetime) -> str:
    unix = int(dt.timestamp())
    return f"<t:{unix}:F> (<t:{unix}:R>)"
