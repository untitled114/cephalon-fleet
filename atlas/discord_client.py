"""Atlas's Discord client: it talks only to the owner, in DMs, and sends from the outbox.

Anything that is not a DM from the owner is ignored: no reply, and the log line carries no
content (his own messages, which every DM he sends comes back as, only at DEBUG). The owner's
DMs go to `on_command` (the "accept" command) and its reply is sent straight back. Queued
alerts leave through one send per tick of the send loop.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import discord

from atlas.outbox import Outbox

log = logging.getLogger(__name__)

HISTORY_LIMIT = 50
# A row that waits because the DM history cannot be read is named at warning this often.
WAITING_WARN_EVERY = timedelta(hours=1)
COMMAND_FAILED = "I could not do that; the details are in my log."

OnCommand = Callable[[str], Awaitable[str | None]]


class AtlasClient(discord.Client):
    def __init__(
        self,
        owner_id: int,
        outbox: Outbox,
        on_command: OnCommand | None,
        send_every: timedelta,
    ):
        # No privileged intent: a DM to the bot carries its content without Message Content,
        # so logging in never depends on a developer-portal setting. DMs only: no guild
        # message reaches him (nor a log line for each).
        intents = discord.Intents.default()
        intents.dm_messages = True
        intents.message_content = False
        intents.guild_messages = False
        super().__init__(intents=intents)
        self._owner_id = owner_id
        self._outbox = outbox
        self._on_command = on_command
        self._send_every = send_every
        self._atlas_id: int | None = None
        self._channel = None
        self._settled = False
        self._send_task: asyncio.Task | None = None
        self._warned_waiting: dict[str, datetime] = {}  # row key -> when it was last named

    async def _dm_channel(self):
        """The owner's DM channel, opened once."""
        if self._channel is None:
            owner = await self.fetch_user(self._owner_id)
            self._channel = await owner.create_dm()
        return self._channel

    async def on_ready(self) -> None:
        """Settle what a crash left half-sent, then start the send loop (once, whatever
        the number of reconnects)."""
        self._atlas_id = self.user.id if self.user is not None else self._atlas_id
        await self._settle()
        if self._send_task is None:
            self._send_task = asyncio.create_task(self._send_loop())

    async def _history(self, channel) -> list[tuple[int, str]]:
        """(message id, text) of Atlas's own messages among the DM's last HISTORY_LIMIT."""
        return [
            (m.id, m.content)
            async for m in channel.history(limit=HISTORY_LIMIT)
            if m.author.id == self._atlas_id
        ]

    async def _settle(self) -> bool:
        if self._settled:
            return True
        try:
            channel = await self._dm_channel()
            self._outbox.settle_on_start(await self._history(channel))
        except Exception as exc:
            log.warning("could not settle the outbox yet: %s", type(exc).__name__)
            return False
        self._settled = True
        return True

    async def tick(self) -> None:
        """One send attempt: at most one row, and only once the settle has happened. A row
        whose earlier send failed is looked for in the DM history first: Discord may have
        taken it though the send answered with an error. Found, it is recorded as sent with
        that message; not found, it is sent; if the history cannot be read, it waits for its
        next retry like a failed send. It is never sent blind, so it waits as long as the
        history cannot be read: the log names it at warning once per WAITING_WARN_EVERY."""
        if not await self._settle():
            return
        row = self._outbox.claim_next()
        if row is None:
            return
        try:
            channel = await self._dm_channel()
            if row.attempts:
                try:
                    history = await self._history(channel)
                except Exception as exc:
                    self._waiting(row, exc)
                    self._record(row, self._outbox.failed, exc)
                    return
                found = self._outbox.found_in(row, history)
                if found is not None:
                    log.info("outbox: %s was found in the DMs after a failed send", row.key)
                    self._record(row, self._outbox.sent, found)
                    return
            message = await channel.send(row.text)
        except Exception as exc:
            log.warning("send for %s failed (%s); it will be retried", row.key, type(exc).__name__)
            self._record(row, self._outbox.failed, exc)
            return
        self._record(row, self._outbox.sent, message.id)

    def _waiting(self, row, error: BaseException) -> None:
        """A retry that cannot look for its earlier send: at warning once per
        WAITING_WARN_EVERY for the row, at debug in between."""
        now = self._outbox.now()
        last = self._warned_waiting.get(row.key)
        due = last is None or now - last >= WAITING_WARN_EVERY
        if due:
            self._warned_waiting[row.key] = now
        log.log(
            logging.WARNING if due else logging.DEBUG,
            "outbox: %s waits: the DM history cannot be read (%s) to look for its earlier "
            "send, and it is never sent blind",
            row.key,
            type(error).__name__,
        )

    def _record(self, row, write, *args) -> None:
        """Record how a send went. A store error leaves the row "sending": the next tick settles
        it again against the DM history (sent if Discord took it, else queued), as a start
        does. No other row is mid-send then: one loop sends one row at a time."""
        try:
            write(row, *args)
        except Exception as exc:
            self._settled = False
            log.error(
                "outbox: could not record the send of %s (%s); it is settled at the next tick",
                row.key,
                type(exc).__name__,
            )

    async def close(self) -> None:
        """Stop the send loop, then close the connection. A restarted client is a new one, so
        two send loops never run at once."""
        if self._send_task is not None:
            self._send_task.cancel()
            self._send_task = None
        await super().close()

    async def _send_loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:  # a bad tick must not end the loop
                log.error("send loop tick failed: %s", type(exc).__name__)
            await asyncio.sleep(self._send_every.total_seconds())

    async def on_message(self, message) -> None:
        if message.author.id == self._atlas_id:
            # Every DM Atlas sends comes back to him: no INFO line for each.
            log.debug("ignored my own message")
            return
        if message.guild is not None or message.author.id != self._owner_id:
            log.info("ignored a message")
            return
        if self._on_command is None:
            return
        try:
            reply = await self._on_command(message.content)
        except Exception as exc:
            log.error("the owner's command failed: %s", type(exc).__name__)
            reply = COMMAND_FAILED
        if reply is not None:
            await message.channel.send(reply)
