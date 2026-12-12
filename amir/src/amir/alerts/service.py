"""Warframe's gift alerts in the news channel: one first post a set, edited when the set grows and
once it is over, and a last call, edited once the set is over.

Each tick takes one poll of the official feed (None: it could not be read). A set new to the
database is stored and its first post queued in one transaction, so a set posts once, whatever
restarts. From then on everything is read from the database and the outbox:

- A set whose tag the settings do not name, and an untagged one, is posted if it runs at least
  `unknown_min_run_hours`, up to `unknown_weekly_sets` of a tag (or of none) in any seven days, the
  longest of those that come together first. Sets nobody was shown do not count. A further one is
  stored as held: it is never posted, not later either. Logged once a run: such a tag, posted or
  not; an untagged alert that is too short; a known event's that runs as long as a gift.
- Alerts that were posted are not posted again when their tag changes: the set they were posted
  as goes on.
- A first post the outbox gave up on is queued again, under a new key, at most once every
  `requeue_hours` while the set is live. Sent or previewed, it is handled.
- A set that runs longer than `last_call_min_run_hours` gets one last call in the window from
  `last_call_hours` to `last_call_until_hours` before its end; it is queued again like a first
  post, inside that window. A first post that only goes out inside the window, or less than
  `late_min_hours` ahead of it, stands in for the call.
- Before anything is queued again, the channel's last `search_limit` messages are searched for it:
  an attempt that failed may have landed. Found, the outbox row is settled as sent. While nobody
  can look, it waits, and so does a call that depends on the answer.
- No post is queued while the latest readable poll lacked the set (`listed`). An unreadable poll
  changes nothing, so an outage of the feed loses none.
- No post goes out after a set's end or just before it. With `late_min_hours` or less left, no
  first post is queued, and those still pending are settled as failed; so are pending last calls
  with less than `last_call_until_hours` left. Both happen at startup and on every tick.
- Switched off, a tick reads and writes nothing, and startup settles every pending post.
- A set, or an alert a set gains, with a place or a reward that the community feed lists but
  cannot name, and no list knows, is not stored and not posted: never a code or a gap where a name
  goes (on Tau's release day, when no list knew its new rewards and places). A mission type no list
  names never holds a set: the card leaves the mission out. Every poll checks it again, and it is
  posted once named, under the rules above. One never named while it could still be posted is
  logged once.
- A set that gains an alert has its new list stored at once and its first post edited once that
  is out (`edit_due`). One that loses an alert, or all of them, is left as it is.
- At its end a set's first post is edited to say so (`first_over`), then its last call if one went
  out, and the set is closed (`ended_done`), with or without the feed. A post that is gone is left
  alone.

An edit is tried once a tick for as long as it may still succeed, up to `edit_give_up_days` past
the end; with publishing off it is only a preview, and that is final. No transaction spans an edit
or a search. The first that stalls is the tick's last (see `FollowUp`), so a stall costs one wait;
queueing and storing go on, and the next tick comes to the set that stalled after the others.

One set's failure never stops the others, nor does one in sorting the poll's list; the first one
is raised once all have had their turn, so the poll lists it. A set whose stored text is damaged is
logged once and skipped, and closed at its end.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import count

from amir import persona
from amir.alerts.cards import (
    ShownGift,
    ShownSet,
    call_card,
    call_ended_card,
    ended_card,
    first_card,
    show,
    unknown_missions,
    unnamed,
)
from amir.alerts.sets import AlertSet, first_short_untagged, group, long_events, unknown_tags
from amir.baro.names import ItemNameIndex
from amir.clock import Clock
from amir.config.settings import AlertsSettings
from amir.publishing.cards import Card
from amir.publishing.followup import FollowUp
from amir.publishing.gate import ChannelKey, GatedWriter
from amir.storage.repos import AlertSetRepo, OutboxRepo, OutboxRow, StoredAlertSet
from amir.worldstate.official import OfficialAlert
from amir.worldstate.wfcd import AlertText

log = logging.getLogger(__name__)

OUTBOX_KIND = "alert"
TOO_LATE_ERROR = "too late to send: its set had ended or was about to"
OFF_ERROR = "not sent: gift alerts are switched off"

# The outbox keys end in one of these, the retries numbered from 1. A call's start with _CALL.
_FIRST, _RETRY = "first", "retry"
_CALL, _CALL_RETRY = "call", "callretry"
_WEEK = timedelta(days=7)


def _row_key(set_key: str, post: str) -> str:
    return f"{OUTBOX_KIND}:{set_key}:{post}"


def _set_key(row_key: str) -> str:
    return row_key.removeprefix(f"{OUTBOX_KIND}:").rpartition(":")[0]


def _is_call(row_key: str) -> bool:
    return row_key.rpartition(":")[2].startswith(_CALL)


def post_of(row_key: str) -> str:
    """The post a row is for: the key of its first row, whether this is that or a retry."""
    return _row_key(_set_key(row_key), _CALL if _is_call(row_key) else _FIRST)


def _in_turn(live: Sequence[AlertSet]) -> list[AlertSet]:
    """Those of which only so many are posted: the longest first, then the one that ends first. The
    gifts keep their places among them."""
    limited = iter(sorted((s for s in live if s.is_limited), key=lambda s: (-s.run, s.expiry)))
    return [next(limited) if found.is_limited else found for found in live]


class AlertsService:
    def __init__(
        self,
        outbox: OutboxRepo,
        sets: AlertSetRepo,
        writer: GatedWriter,
        settings: AlertsSettings,
        clock: Clock,
        *,
        notify: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self._outbox = outbox
        self._sets = sets
        self._writer = writer
        self._settings = settings
        self._clock = clock
        self.enabled = settings.enabled
        self._last_call = timedelta(hours=settings.last_call_hours)
        self._last_call_until = timedelta(hours=settings.last_call_until_hours)
        self._last_call_min_run = timedelta(hours=settings.last_call_min_run_hours)
        self._late_min = timedelta(hours=settings.late_min_hours)
        self._requeue = timedelta(hours=settings.requeue_hours)
        self._edit_give_up = timedelta(days=settings.edit_give_up_days)
        self._unknown_min_run = timedelta(hours=settings.unknown_min_run_hours)
        self._unreadable: set[str] = set()  # sets whose damaged text was logged
        self._noted: set[tuple[str, str]] = set()  # what of the feed's was logged: (kind, tag)
        self._unnamed: set[str] = set()  # sets and growths waiting for names, logged once
        self._community_read = True  # whether this tick's community feed could be read
        self._notify = notify
        self._missions_told: set[str] = set()  # mission types no list names, told once a run
        self._followup = FollowUp(
            outbox,
            writer,
            ChannelKey.NEWS,
            log,
            what="alert post",
            search_limit=settings.search_limit,
        )

    async def startup(self) -> None:
        """Settle the pending posts of sets that ended meanwhile, or are about to; while alerts
        are switched off, all of them. Switched on again, a set still live is posted like one
        whose post failed.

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
            log.warning("alert posts not sent while alerts are switched off count=%d", settled)

    async def tick(
        self,
        alerts: Sequence[OfficialAlert] | None,
        texts: Mapping[str, AlertText] | None,
        index: ItemNameIndex,
        *,
        whole: bool = True,
    ) -> None:
        """Queue and edit whatever is due. `alerts` is None when the feed could not be read, and
        `texts` when the community feed could not be read.

        `whole` is False when some entries could not be read: `alerts` then holds only the
        readable ones, and a set's absence from it is no evidence that it is gone."""
        if not self.enabled:
            return
        # None: the community feed could not be read, and no part waits for names this tick.
        self._community_read = texts is not None
        texts = texts or {}
        now = self._clock.now()
        self._followup.new_tick()
        failures: list[Exception] = []
        # First, and again at the end: what follows may take a while.
        await self._isolated("(late posts)", self._settle_late(now), failures)
        listed: set[str] | None = None
        live = None
        if alerts is not None:
            await self._isolated("(unknown tags)", self._note_unknown(alerts), failures)
            live = await self._isolated("(list)", self._live(alerts, now), failures)
        if live is not None:
            listed = {found.key for found in live}
            for found in _in_turn(live):
                met = self._meet(found, texts, index, now, listed)
                await self._isolated(found.key, met, failures)
            if not whole:
                # The readable entries still post; what is not among them is not gone.
                listed |= {s.key for s in await self._sets.open() if s.listed}
        for stored in sorted(
            await self._sets.open(), key=lambda s: self._followup.stalled_last(s.key)
        ):
            # The clock anew: an edit or a search for another set may have taken a while.
            follow = self._follow(stored, listed, self._clock.now())
            await self._isolated(stored.key, follow, failures)
        await self._isolated("(late posts)", self._settle_late(self._clock.now()), failures)
        if failures:
            raise failures[0]

    async def _isolated[T](
        self, key: str, step: Awaitable[T], failures: list[Exception]
    ) -> T | None:
        try:
            return await step
        except Exception as exc:
            log.warning("alert set failed key=%s error=%s", key, type(exc).__name__)
            failures.append(exc)
            return None

    async def _live(self, alerts: Sequence[OfficialAlert], now: datetime) -> list[AlertSet]:
        return group(
            alerts,
            now,
            tags=self._settings.tags,
            include_untagged=self._settings.include_untagged,
            event_tags=self._settings.event_tags,
            unknown_min_run=self._unknown_min_run,
        )

    async def _note_unknown(self, alerts: Sequence[OfficialAlert]) -> None:
        """Say once that there is a tag the settings do not name, so it can be named in them, and
        that an alert is not posted which may be a gift."""
        lists = {"tags": self._settings.tags, "event_tags": self._settings.event_tags}
        for tag, alert in unknown_tags(alerts, **lists).items():
            self._note(
                "unknown alert tag=%.80r run_hours=%.1f: posted from %d hours on; name it in"
                " alerts.tags or alerts.event_tags",
                tag,
                alert,
            )
        for tag, alert in long_events(alerts, **lists, at_least=self._unknown_min_run).items():
            self._note(
                "event alert not posted tag=%.80r run_hours=%.1f, which is %d hours or more; if it"
                " is a gift, name the tag in alerts.tags",
                tag,
                alert,
            )
        short = first_short_untagged(alerts, less_than=self._unknown_min_run)
        if short is not None and self._settings.include_untagged:
            self._note(
                "untagged alert not posted tag=%.80r run_hours=%.1f: posted from %d hours on",
                "",
                short,
            )

    def _note(self, line: str, tag: str, alert: OfficialAlert) -> None:
        if (line, tag) in self._noted:
            return
        self._noted.add((line, tag))
        hours = (alert.expiry - alert.activation) / timedelta(hours=1)
        log.warning(line, alert.tag, hours, self._settings.unknown_min_run_hours)

    async def _meet(
        self,
        found: AlertSet,
        texts: Mapping[str, AlertText],
        index: ItemNameIndex,
        now: datetime,
        listed: set[str],
    ) -> None:
        """Store a live set that is new and queue its first post, unless it is all but over.
        One that is stored already may have grown. One that was stored under another tag goes on
        as that: its key is added to `listed`."""
        if found.activation > now:
            return
        stored = await self._sets.get(found.key)
        if stored is not None:
            if not stored.held:
                await self._grow(stored, found, texts, index)
            return
        ids = {alert.id for alert in found.alerts}
        for other in await self._sets.sharing(found.activation, found.expiry):
            same_run = (other.activation, other.expiry) == (found.activation, found.expiry)
            if same_run and not other.held and ids <= set(other.alert_ids):
                listed.add(other.key)
                return
        left = found.expiry - now
        if left <= self._late_min:
            if found.key in self._unnamed:
                self._unnamed.discard(found.key)
                log.warning("alert set never named while it could be posted key=%s", found.key)
            return
        missing = unnamed(found.alerts, texts if self._community_read else None, index)
        if missing:
            self._wait_for_names(found.key, missing)
            return
        if found.key in self._unnamed:
            self._unnamed.discard(found.key)
            log.info("alert set named key=%s", found.key)
        await self._tell_missions(found.alerts, texts if self._community_read else None)
        held = found.is_limited and await self._is_enough(found, now)
        async with self._sets.db.transaction():
            shown = show(
                found, texts, index, nth=await self._free_number(found), strict=self._community_read
            )
            await self._sets.add(
                key=found.key,
                tag=found.tag,
                activation=found.activation,
                expiry=found.expiry,
                shown=shown.to_dict(),
                alert_ids=[alert.id for alert in found.alerts],
                call_done=left < self._last_call + self._late_min,
                held=held,
                seen_at=now,
            )
            if not held:
                await self._enqueue(_row_key(found.key, _FIRST), first_card(shown))
        if held:
            log.warning(
                "alert set held key=%s: %d of its tag, or of none, were posted in seven days",
                found.key,
                self._settings.unknown_weekly_sets,
            )

    async def _is_enough(self, found: AlertSet, now: datetime) -> bool:
        """Whether as many sets of an unknown tag, or of none, as may be were posted lately: it
        may turn out to be a daily routine."""
        lately = await self._sets.posted_after(found.tag, now - _WEEK)
        shown = [stored.key for stored in lately if await self._was_shown(stored, now)]
        return len(shown) >= self._settings.unknown_weekly_sets

    async def _was_shown(self, stored: StoredAlertSet, now: datetime) -> bool:
        """Whether a set's first post went out or still may; a preview is shown to nobody."""
        rows = await self._outbox.starting_with(_row_key(stored.key, ""))
        statuses = [row.status for row in rows if not _is_call(row.dedup_key)]
        if not {"sent", "pending", "sending"}.isdisjoint(statuses):
            return True
        return stored.expiry > now and statuses[-1:] == ["failed"]  # it is tried again

    async def _free_number(self, found: AlertSet) -> int:
        """The lowest number no set of the same name has, among those sharing a start or an end."""
        name = persona.alert_title(found.tag, 0)
        taken = {
            shown.nth
            for stored in await self._sets.sharing(found.activation, found.expiry)
            if not stored.held
            and persona.alert_title(stored.tag, 0) == name
            and (shown := self._shown(stored)) is not None
        }
        return next(n for n in count() if n not in taken)

    async def _grow(
        self,
        stored: StoredAlertSet,
        found: AlertSet,
        texts: Mapping[str, AlertText],
        index: ItemNameIndex,
    ) -> None:
        """Store the new list of a set that gained an alert. A list that only got shorter (one
        entry could not be read, say) changes nothing."""
        shown = self._shown(stored)
        known = self._known(stored, shown) if shown is not None else None
        if shown is None or known is None or all(a.id in known for a in found.alerts):
            return
        new = [a for a in found.alerts if a.id not in known]
        missing = unnamed(new, texts if self._community_read else None, index)
        if missing:
            self._wait_for_names(f"{stored.key}+", missing)
            return
        await self._tell_missions(new, texts if self._community_read else None)
        grown = show(found, texts, index, nth=shown.nth, strict=self._community_read)
        # What was shown stands unless the community feed lists that alert: never a worse name.
        gifts = tuple(
            gift if alert.id in texts else known.get(alert.id, gift)
            for alert, gift in zip(found.alerts, grown.gifts, strict=True)
        )
        await self._sets.grow(
            stored.key,
            shown=replace(grown, gifts=gifts).to_dict(),
            alert_ids=[alert.id for alert in found.alerts],
        )
        log.info("alert set grew key=%s gifts=%d", stored.key, len(gifts))

    async def _tell_missions(
        self, alerts: Sequence[OfficialAlert], texts: Mapping[str, AlertText] | None
    ) -> None:
        """Say once a run, and DM the owner, for each mission type no list names: its alerts
        are posted without it until its name is added from the patch notes."""
        for code in unknown_missions(alerts, texts):
            if code in self._missions_told:
                continue
            self._missions_told.add(code)
            log.warning("alert mission type has no name code=%s: posted without it", code)
            if self._notify is None:
                continue
            try:
                await self._notify(persona.alert_unknown_mission(code))
            except Exception:
                log.exception("owner not told of mission type code=%s", code)

    def _wait_for_names(self, key: str, missing: list[str]) -> None:
        if key not in self._unnamed:
            self._unnamed.add(key)
            log.info("alert set waits for names key=%s unnamed=%s", key, ", ".join(missing[:6]))

    def _shown(self, stored: StoredAlertSet) -> ShownSet | None:
        """The stored text, or None (logged once a run) if no card can be made of it."""

        def read() -> ShownSet:
            shown = ShownSet.from_dict(stored.shown)
            for build in (first_card, call_card, ended_card, call_ended_card):
                build(shown)
            return shown

        return self._read(stored.key, "text", read)

    def _known(self, stored: StoredAlertSet, shown: ShownSet) -> dict[str, ShownGift] | None:
        """The stored gifts by alert id, or None (logged once a run) if they do not match."""
        return self._read(
            stored.key,
            "list of alert ids",
            lambda: dict(zip(stored.alert_ids, shown.gifts, strict=True)),
        )

    def _read[T](self, key: str, what: str, read: Callable[[], T]) -> T | None:
        try:
            return read()
        except Exception as exc:  # damaged text can fail in any way
            if key not in self._unreadable:
                self._unreadable.add(key)
                log.error(
                    "alert set skipped key=%s: its stored %s is damaged (%s)",
                    key,
                    what,
                    type(exc).__name__,
                )
            return None

    async def _follow(self, stored: StoredAlertSet, listed: set[str] | None, now: datetime) -> None:
        """See to a stored set: its message ids, its end, and what is due until then."""
        rows = await self._outbox.starting_with(_row_key(stored.key, ""))
        firsts = [row for row in rows if not _is_call(row.dedup_key)]
        calls = [row for row in rows if _is_call(row.dedup_key)]
        sent = next((row.message_id for row in firsts if row.status == "sent"), None)
        if stored.first_message_id is None and sent is not None:
            await self._sets.save_first_message(stored.key, sent)
            stored = replace(stored, first_message_id=sent)
        called = next((row.message_id for row in calls if row.status == "sent"), None)
        if stored.call_message_id is None and called is not None:
            await self._sets.save_call_message(stored.key, called)
            stored = replace(stored, call_message_id=called)
        if stored.expiry <= now:
            await self._end(stored, firsts, calls, now)
            return
        is_listed = stored.listed if listed is None else stored.key in listed
        if is_listed != stored.listed:
            await self._sets.set_listed(stored.key, is_listed)
            log.info("alert set key=%s listed=%s", stored.key, is_listed)
        shown = self._shown(stored)
        if shown is None:
            return
        # Posts before edits: an edit that stalls is the tick's last Discord work.
        if is_listed:
            first = await self._see_to_first(stored, shown, firsts, now)
            if first is not None:
                await self._see_to_call(stored, shown, first, calls, now)
        if stored.edit_due:
            await self._show_growth(stored, shown, firsts[-1])

    async def _see_to_first(
        self, stored: StoredAlertSet, shown: ShownSet, firsts: Sequence[OutboxRow], now: datetime
    ) -> OutboxRow | None:
        """Queue a failed first post again if it is due and really is not out. Returns the latest
        row, or None while nobody can tell whether that one landed."""
        latest = firsts[-1]
        left = stored.expiry - now
        due = now - latest.created_at >= self._requeue and left > self._late_min
        if latest.status != "failed" or not (due or self._call_due(stored, left)):
            return latest
        looked = await self._look_up(stored.key, firsts)
        if looked is None or looked.status != "failed" or not due:
            return looked
        async with self._sets.db.transaction():
            await self._enqueue(_row_key(stored.key, f"{_RETRY}{len(firsts)}"), first_card(shown))
            if stored.edit_due:
                await self._sets.mark_edited(stored.key)  # the retry shows the whole list
        return looked

    async def _see_to_call(
        self,
        stored: StoredAlertSet,
        shown: ShownSet,
        first: OutboxRow,
        calls: Sequence[OutboxRow],
        now: datetime,
    ) -> None:
        """Queue the last call if it is due, or again if it failed and really is not out. `first`
        is the latest row of the first post."""
        left = stored.expiry - now
        if self._call_due(stored, left):
            # A first post that goes out, or went out, about then says all the call would.
            stands_in = (
                first.status not in ("sent", "previewed")
                or first.updated_at > stored.expiry - self._last_call - self._late_min
            )
            async with self._sets.db.transaction():
                if not stands_in:
                    await self._enqueue(_row_key(stored.key, _CALL), call_card(shown))
                await self._sets.mark_call_done(stored.key)
            return
        if not calls or calls[-1].status != "failed" or not self._in_call_window(left):
            return
        if now - calls[-1].created_at < self._requeue:
            return
        looked = await self._look_up(stored.key, calls)
        if looked is not None and looked.status == "failed":
            await self._enqueue(
                _row_key(stored.key, f"{_CALL_RETRY}{len(calls)}"), call_card(shown)
            )

    def _call_due(self, stored: StoredAlertSet, left: timedelta) -> bool:
        return (
            not stored.call_done
            and stored.expiry - stored.activation > self._last_call_min_run
            and self._in_call_window(left)
        )

    def _in_call_window(self, left: timedelta) -> bool:
        return self._last_call_until <= left <= self._last_call

    async def _look_up(
        self, set_key: str, rows: Sequence[OutboxRow], *, for_the_end: bool = False
    ) -> OutboxRow | None:
        """The latest of a post's rows, which failed, after a search of the channel (see
        `FollowUp.look_up`). A post that is there after all has its id stored."""
        latest = rows[-1]

        async def landed(message_id: int) -> None:
            if _is_call(latest.dedup_key):
                await self._sets.save_call_message(set_key, message_id)
            else:
                await self._sets.save_first_message(set_key, message_id)

        return await self._followup.look_up(set_key, latest, landed, for_the_end=for_the_end)

    async def _show_growth(self, stored: StoredAlertSet, shown: ShownSet, first: OutboxRow) -> None:
        """Edit the first post of a set that has grown since. One not out yet may still go out
        with the old list, and one that failed may be found: both wait."""
        if first.status in ("pending", "sending", "failed"):
            return
        if self._followup.has_post(first) and not await self._edit_first(stored, first_card(shown)):
            return
        await self._sets.mark_edited(stored.key)

    async def _end(
        self,
        stored: StoredAlertSet,
        firsts: Sequence[OutboxRow],
        calls: Sequence[OutboxRow],
        now: datetime,
    ) -> None:
        """Say on a set's posts that it is over, the first post first, then close the set."""
        shown = self._shown(stored)
        if not stored.first_over:
            if not await self._see_out(stored, firsts, shown and ended_card(shown), now):
                return
            if calls:
                await self._sets.mark_first_over(stored.key)
        if calls and not await self._see_out(stored, calls, shown and call_ended_card(shown), now):
            return
        await self._sets.mark_ended(stored.key)
        log.info("alert set ended key=%s", stored.key)

    async def _see_out(
        self, stored: StoredAlertSet, rows: Sequence[OutboxRow], card: Card | None, now: datetime
    ) -> bool:
        """Turn one post of a set that has ended into `card` (None: the set's text is damaged, so
        it is left as it is). True: nothing is left to do about it."""
        if rows[-1].status in ("pending", "sending"):
            return False  # settled by a later tick, or by a restart
        if card is None:
            return True
        if self._followup.stalled:
            return False  # its own try comes in a later tick
        if await self._show_end(stored, rows, card):
            return True
        if now - stored.expiry < self._edit_give_up:
            return False
        log.error(
            "alert post not marked as over key=%s: giving up %d days after its end",
            stored.key,
            self._edit_give_up.days,
        )
        return True

    async def _show_end(
        self, stored: StoredAlertSet, rows: Sequence[OutboxRow], card: Card
    ) -> bool:
        """Edit the post, if there is one. False: it may succeed on a later tick."""
        latest = rows[-1]
        is_call = _is_call(latest.dedup_key)
        message_id = stored.call_message_id if is_call else stored.first_message_id
        if latest.status == "failed" and self._writer.enabled:
            looked = await self._look_up(stored.key, rows, for_the_end=True)
            if looked is None:
                return False
            latest, message_id = looked, looked.message_id
        return not self._followup.has_post(latest) or await self._followup.edit(
            stored.key, message_id, card
        )

    async def _edit_first(self, stored: StoredAlertSet, card: Card) -> bool:
        """Edit a set's first post. False: it failed, and may succeed on a later tick."""
        return await self._followup.edit(stored.key, stored.first_message_id, card)

    async def _settle_late(self, now: datetime) -> None:
        late = []
        for row in await self._outbox.pending(OUTBOX_KIND):
            stored = await self._sets.get(_set_key(row.dedup_key))
            if stored is not None and self._too_late(row.dedup_key, stored.expiry - now):
                late.append(row.dedup_key)
        if late:
            settled = await self._outbox.fail_pending(late, TOO_LATE_ERROR)
            log.warning("alert posts too late to send count=%d", settled)

    def _too_late(self, row_key: str, left: timedelta) -> bool:
        if left <= timedelta(0):
            return True
        if _is_call(row_key):
            return left < self._last_call_until
        return left <= self._late_min

    async def _enqueue(self, key: str, card: Card) -> None:
        payload = {"cards": [card.to_dict()], "text": None, "role_ping_id": None}
        if await self._outbox.enqueue(OUTBOX_KIND, key, ChannelKey.NEWS, payload):
            log.info("alert post queued key=%s", key)
