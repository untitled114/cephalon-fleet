"""What a service may still do about a post the outbox is done with: look for it in the channel
(an attempt that failed may have landed) and edit it.

Each search or edit may take `DISCORD_DEADLINE`. No transaction spans one. The first that stalls
(no answer in time, or a failure that may pass) is the tick's last, so a stall costs one wait.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import count

from amir.publishing.cards import Card
from amir.publishing.gate import ChannelKey, GatedWriter, MessageMissing, PublishError
from amir.storage.repos import OutboxRepo, OutboxRow

# Seconds an edit or a search of the channel may take.
DISCORD_DEADLINE = 30.0


def may_pass(exc: Exception) -> bool:
    """Whether trying again later may succeed. Only Discord's own refusals are known not to."""
    return not isinstance(exc, PublishError) or exc.transient


class FollowUp:
    """The searches and edits of one service in one channel. Log lines call a post `what`."""

    def __init__(
        self,
        outbox: OutboxRepo,
        writer: GatedWriter,
        channel: ChannelKey,
        log: logging.Logger,
        *,
        what: str,
        search_limit: int,
    ) -> None:
        self._outbox = outbox
        self._writer = writer
        self._channel = channel
        self._log = log
        self._what = what
        self._search_limit = search_limit
        self.stalled = False  # Discord stalled in this tick
        # What stalled when; nothing but `stalled_last` depends on it.
        self._stalls: dict[str, int] = {}
        self._stall_numbers = count(1)

    def new_tick(self) -> None:
        self.stalled = False

    def stalled_last(self, key: str) -> int:
        """Sorts what stalled last to the end: none is kept waiting by another for long."""
        return self._stalls.get(key, 0)

    def has_post(self, row: OutboxRow) -> bool:
        """Whether there is a post to edit. With publishing off, a previewed post's edit is a
        preview as well."""
        return row.status == "sent" or (row.status == "previewed" and not self._writer.enabled)

    async def look_up(
        self,
        key: str,
        latest: OutboxRow,
        landed: Callable[[int], Awaitable[None]],
        *,
        for_the_end: bool = False,
    ) -> OutboxRow | None:
        """The latest of a post's rows, which failed, after a search of the channel: settled as
        sent if the post is there after all (`landed` stores its id in the same transaction),
        else as it was. None: nobody could look. `for_the_end` takes a refusal for an answer,
        since nothing is to be posted."""
        if not self._writer.enabled:
            return None  # the gate finds nothing then, whatever the channel holds
        if self.stalled:
            return None
        identities = {Card.from_dict(card).identity() for card in latest.payload["cards"]}
        try:
            async with self._discord(key):
                found = await self._writer.find_recent(
                    self._channel, identities, self._search_limit
                )
        except Exception as exc:
            if for_the_end and not may_pass(exc):
                return latest
            self._log.warning(
                "%s not looked up key=%s error=%s; trying again on the next tick",
                self._what,
                latest.dedup_key,
                type(exc).__name__,
            )
            return None
        if found is None:
            return latest
        async with self._outbox.db.transaction():
            await self._outbox.settle_found(latest.id, found)
            await landed(found)
        self._log.info(
            "%s found in the channel key=%s message_id=%s", self._what, latest.dedup_key, found
        )
        return replace(latest, status="sent", message_id=found)

    async def edit(
        self, key: str, message_id: int | None, card: Card, extra: Sequence[Card] = ()
    ) -> bool:
        """Edit a post: `card`, then the `extra` cards that share its message. False: it failed,
        and may succeed on a later tick."""
        if self.stalled:
            return False
        try:
            async with self._discord(key):
                await self._writer.edit(self._channel, message_id or 0, cards=[card, *extra])
        except MessageMissing:
            self._log.info("%s is gone key=%s; left alone", self._what, key)
            return True
        except Exception as exc:
            error = type(exc).__name__
            if not may_pass(exc):
                # Baro's rule too: a refusal would only be repeated every tick.
                self._log.error("%s not edited key=%s error=%s; giving up", self._what, key, error)
                return True
            self._log.warning(
                "%s not edited key=%s error=%s; trying again on the next tick",
                self._what,
                key,
                error,
            )
            return False
        self._log.info("%s edited key=%s", self._what, key)
        return True

    @asynccontextmanager
    async def _discord(self, key: str) -> AsyncIterator[None]:
        """One edit or search, within the deadline. If it stalls, it is this tick's last."""
        try:
            async with asyncio.timeout(DISCORD_DEADLINE):
                yield
        except Exception as exc:
            if may_pass(exc):
                self.stalled = True
                self._stalls[key] = next(self._stall_numbers)
            raise
