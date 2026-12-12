"""The weekly rotations in their own channel: one post a week, made when the Circuit changes.

Each tick takes one poll: the Circuit's week from the official feed and Teshin's from the
community feed (None: it could not be read). A week new to the database is stored and its post
queued in one transaction, so a week posts once, whatever restarts. It waits for Teshin, and for a
Circuit that lists nothing yet, up to `wait_minutes` into the week, then posts what there is; Teshin
of another week is not here yet. A week with nothing at all is not posted, and is an error then.
One part's failure never stops the others; the first is raised at the end, so the poll lists it.
From then on everything is read from the database and the outbox, whose row holds the card, so
neither feed is needed again:

- A post the outbox gave up on is queued again, under a new key, at most once every
  `requeue_hours` while the week lasts. Sent or previewed, it is handled. Before that the channel's
  last `search_limit` messages are searched for it: an attempt that failed may have landed. Found,
  the outbox row is settled as sent. While nobody can look, it waits.
- The Archon Hunt and Descendia are boxes of their own after the week's card, in the same message;
  the footer moves to the last of them. Every edit sends them
  again as they were.
- Teshin's part that comes late is edited into a post that is out, and is in any retry. The edit is
  tried once a tick until the week's end; with publishing off it is only a preview. A post that
  is gone, or an edit that is refused, is left alone and counts as edited. The outbox row keeps
  the card as it should look.
- Acrithis's offers, if switched on, are edited in the same way once players' report of them is
  believed (`rotations.acrithis`), and again if it is corrected. What is shown is never taken away.
- No post goes out after its week or just before its end: with `late_min_hours` or less left none is
  queued, and one still pending is settled as failed, at startup and on every tick.

Switched off, or with no channel, a tick reads and writes nothing, so no week is used up, and
startup settles every pending post.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from amir.baro.names import ItemNameIndex
from amir.clock import Clock
from amir.config.settings import RotationsSettings
from amir.publishing.cards import Card
from amir.publishing.followup import FollowUp
from amir.publishing.gate import ChannelKey, GatedWriter
from amir.rotations.acrithis import Report, offers
from amir.rotations.cards import (
    acrithis_offers,
    archon_text,
    extra_cards,
    has_teshin,
    rotation_card,
    teshin_name,
    week_message,
    with_acrithis,
    with_teshin,
)
from amir.storage.repos import OutboxRepo, OutboxRow, RotationPostRepo, StoredRotationPost
from amir.worldstate.official import ArchonWeek, CircuitWeek, WorldStateParseError
from amir.worldstate.wfcd import ArchonPlaces, SteelPath

log = logging.getLogger(__name__)

OUTBOX_KIND = "rotations"
TOO_LATE_ERROR = "too late to send: its week had ended or was about to"
OFF_ERROR = "not sent: the weekly rotations are switched off or have no channel"


def _week(start: datetime) -> str:
    return str(int(start.timestamp()))


def _row_key(week: str) -> str:
    """The first post's outbox key; a retry's is the same with `:retryN` after it."""
    return f"{OUTBOX_KIND}:{week}"


def _week_of(row_key: str) -> str:
    return row_key.split(":")[1]


def post_of(row_key: str) -> str:
    """The post a row is for: the key of its first row, whether this is that or a retry."""
    return _row_key(_week_of(row_key))


class RotationsService:
    def __init__(
        self,
        outbox: OutboxRepo,
        posts: RotationPostRepo,
        writer: GatedWriter,
        settings: RotationsSettings,
        clock: Clock,
        *,
        has_channel: bool,
        acrithis: Callable[[], Report | None] = lambda: None,
    ) -> None:
        self._outbox = outbox
        self._posts = posts
        self._clock = clock
        self.enabled = settings.enabled and has_channel
        self._wait = timedelta(minutes=settings.wait_minutes)
        self._late_min = timedelta(hours=settings.late_min_hours)
        self._requeue = timedelta(hours=settings.requeue_hours)
        self._settings = settings
        self._acrithis = acrithis  # what players reported last, None while that is not known
        self._unknown: set[str] = set()  # the categories nobody knows that were logged
        self._followup = FollowUp(
            outbox,
            writer,
            ChannelKey.ROTATIONS,
            log,
            what="rotations post",
            search_limit=settings.search_limit,
        )

    async def startup(self) -> None:
        """Settle the pending posts of weeks that ended meanwhile, or are about to; while
        rotations are switched off or have no channel, all of them. Switched on again, a week
        that still lasts is posted like one whose post failed.

        Called after the outbox has reconciled what was in flight (that may make a row pending
        again) and before it starts draining.
        """
        if self.enabled:
            await self._settle_late(self._clock.now())
            return
        if not await self._outbox.pending(OUTBOX_KIND):
            return  # nothing to write, so no lock on the database is waited for
        settled = await self._outbox.fail_all_pending(OUTBOX_KIND, OFF_ERROR)
        if settled:
            log.warning(
                "rotations posts not sent while rotations are switched off or have no channel"
                " count=%d",
                settled,
            )

    async def tick(
        self,
        circuit: CircuitWeek | None,
        steel: SteelPath | None,
        index: ItemNameIndex,
        *,
        archon: ArchonWeek | None = None,
        places: ArchonPlaces | None = None,
    ) -> None:
        """Queue and edit whatever is due. A feed that could not be read is None; `archon` is the
        official feed's Archon Hunt and `places` the community feed's names of its places."""
        if not self.enabled:
            return
        now = self._clock.now()
        self._followup.new_tick()
        failures: list[Exception] = []
        await self._isolated("late posts", self._settle_late(now), failures)
        if steel is not None and not teshin_name(steel.name):
            steel = None
        if circuit is not None:
            await self._isolated(
                "new week", self._meet(circuit, steel, index, now, archon, places), failures
            )
        for post in await self._posts.live(now):
            await self._isolated(post.week, self._follow(post, steel, now), failures)
        if failures:
            raise failures[0]

    async def _isolated(self, what: str, step: Awaitable[None], failures: list[Exception]) -> None:
        try:
            await step
        except Exception as exc:
            log.warning("rotations failed part=%s error=%s", what, type(exc).__name__)
            failures.append(exc)

    async def _meet(
        self,
        circuit: CircuitWeek,
        steel: SteelPath | None,
        index: ItemNameIndex,
        now: datetime,
        archon: ArchonWeek | None = None,
        places: ArchonPlaces | None = None,
    ) -> None:
        """Store a week that is new and queue its post, unless it is all but over."""
        self._note_unknown(circuit)
        week = _week(circuit.activation)
        if circuit.activation > now or circuit.expiry - now <= self._late_min:
            return
        if await self._posts.get(week) is not None:
            return
        teshin = steel if steel is not None and _week(steel.activation) == week else None
        lists = rotation_card(circuit, None, index).fields
        if (teshin is None or not lists) and now - circuit.activation < self._wait:
            return
        if not rotation_card(circuit, teshin, index).fields:
            raise WorldStateParseError("this week's Circuit lists nothing, and Teshin is not here")
        hunt = archon if archon is not None and _week(archon.activation) == week else None
        line = archon_text(hunt, places, index)
        if hunt is not None and line is None:
            log.warning("archon hunt left out week=%s: a part has no name", week)
        card, *extras = week_message(
            rotation_card(circuit, teshin, index), extra_cards(line, self._settings.descendia)
        )
        async with self._posts.db.transaction():
            await self._posts.add(week=week, expiry=circuit.expiry, complete=teshin is not None)
            await self._enqueue(_row_key(week), card, extras)

    def _note_unknown(self, circuit: CircuitWeek) -> None:
        """Say once that the Circuit has a category he does not show."""
        for category in circuit.unknown:
            if category not in self._unknown:
                self._unknown.add(category)
                log.warning("unknown Circuit category=%.80r: left out", category)

    async def _follow(
        self, post: StoredRotationPost, steel: SteelPath | None, now: datetime
    ) -> None:
        """See to a stored week: its message id, its retries and the parts that come late."""
        key = _row_key(post.week)
        rows = [
            row
            for row in await self._outbox.starting_with(key)
            if row.dedup_key == key or row.dedup_key.startswith(f"{key}:")
        ]
        sent = next((row.message_id for row in rows if row.status == "sent"), None)
        if post.message_id is None and sent is not None:
            await self._posts.save_message(post.week, sent)
            post = replace(post, message_id=sent)
        missing = None  # Teshin's part, if it is known and the post lacks it
        if not post.complete and steel is not None and _week(steel.activation) == post.week:
            missing = steel
        latest = rows[-1]
        reported = await self._reported(post, now)
        if latest.status == "failed":
            latest = await self._see_to_failed(post, rows, steel, missing, reported, now)
            post = replace(post, message_id=latest.message_id)
        card = self._due(post, _card(latest), steel, missing, reported)
        if card is None or latest.status not in ("sent", "previewed"):
            return
        extras = _extras(latest)
        if self._followup.has_post(latest) and not await self._followup.edit(
            post.week, post.message_id, card, extras
        ):
            return
        async with self._posts.db.transaction():
            await self._outbox.replace_payload(latest.id, _payload(card, extras))
            if missing is not None:
                await self._posts.mark_complete(post.week)

    def _due(
        self,
        post: StoredRotationPost,
        shown: Card,
        steel: SteelPath | None,
        missing: SteelPath | None,
        reported: Sequence[str] | None,
    ) -> Card | None:
        """The card the post should show instead of `shown`, None if that is the one."""
        card = shown if missing is None else with_teshin(shown, missing)
        if reported is not None:
            card = with_acrithis(card, reported, self._settings.acrithis_url)
        if card == shown:
            return None
        if post.complete and not has_teshin(card):
            # Teshin was edited in by a version that did not keep the card: never without him.
            if steel is None or _week(steel.activation) != post.week:
                return None
            card = with_teshin(card, steel)
        return card

    async def _reported(self, post: StoredRotationPost, now: datetime) -> tuple[str, ...] | None:
        """The week's offers if players' report is believed. Whatever fails here costs the post
        nothing else."""
        if not self._settings.acrithis:
            return None
        try:
            report = self._acrithis()
            if report is None:
                return None
            start = datetime.fromtimestamp(int(post.week), tz=UTC)
            return offers(
                report,
                start=start,
                now=now,
                settle=timedelta(minutes=self._settings.acrithis_settle_minutes),
                known=self._settings.acrithis_known,
                min_known=self._settings.acrithis_min_known,
                previous=await self._shown_before(start),
            )
        except Exception as exc:
            log.warning("Acrithis's report not used error=%s", type(exc).__name__)
            return None

    async def _shown_before(self, start: datetime) -> frozenset[str] | None:
        """Acrithis's offers as the week before showed them, None if it showed none."""
        key = _row_key(_week(start - timedelta(weeks=1)))
        rows = await self._outbox.starting_with(key)
        return acrithis_offers(_card(rows[-1])) if rows else None

    async def _see_to_failed(
        self,
        post: StoredRotationPost,
        rows: Sequence[OutboxRow],
        steel: SteelPath | None,
        missing: SteelPath | None,
        reported: Sequence[str] | None,
        now: datetime,
    ) -> OutboxRow:
        """Queue a failed post again if it is due and really is not out. Returns the failed row,
        which is sent now if the post is out after all."""
        latest = rows[-1]
        if now - latest.created_at < self._requeue or post.expiry - now <= self._late_min:
            return latest

        async def landed(message_id: int) -> None:
            await self._posts.save_message(post.week, message_id)

        looked = await self._followup.look_up(post.week, latest, landed)
        if looked is None or looked.status == "sent":
            return looked or latest
        shown = _card(latest)
        card = self._due(post, shown, steel, missing, reported) or shown
        async with self._posts.db.transaction():
            await self._enqueue(f"{_row_key(post.week)}:retry{len(rows)}", card, _extras(latest))
            if missing is not None:
                await self._posts.mark_complete(post.week)
        return latest

    async def _settle_late(self, now: datetime) -> None:
        late = []
        for row in await self._outbox.pending(OUTBOX_KIND):
            post = await self._posts.get(_week_of(row.dedup_key))
            if post is not None and post.expiry - now <= self._late_min:
                late.append(row.dedup_key)
        if late:
            settled = await self._outbox.fail_pending(late, TOO_LATE_ERROR)
            log.warning("rotations posts too late to send count=%d", settled)

    async def _enqueue(self, key: str, card: Card, extras: Sequence[Card] = ()) -> None:
        payload = _payload(card, extras)
        if await self._outbox.enqueue(OUTBOX_KIND, key, ChannelKey.ROTATIONS, payload):
            log.info("rotations post queued key=%s", key)


def _payload(card: Card, extras: Sequence[Card] = ()) -> dict[str, Any]:
    return {"cards": [c.to_dict() for c in (card, *extras)], "text": None, "role_ping_id": None}


def _card(row: OutboxRow) -> Card:
    """The week's card: the first of its message, the one Teshin and Acrithis are edited into."""
    return Card.from_dict(row.payload["cards"][0])


def _extras(row: OutboxRow) -> list[Card]:
    """The boxes that share the week's message (none from 0.2 or earlier), kept as they are."""
    return [Card.from_dict(card) for card in row.payload["cards"][1:]]
