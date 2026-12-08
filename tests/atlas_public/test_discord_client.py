"""The owner-only Discord client, on findings the real snapshot check builds from the
recordings and a code double for the DM channel (no network)."""

import asyncio
import contextlib
import logging
import sqlite3
from datetime import timedelta

from atlas.discord_client import AtlasClient

from .helpers import TAKEN, Channel, Msg, text_of
from .recorded import ATLAS_ID, MESSAGE_IDS, OUTBOX_BACKOFF, OWNER_ID, STRANGER_ID

FOUND = MESSAGE_IDS[-1]  # a recorded number standing in for a finding id


async def _ret(value):
    return value


def make_client(box, channel, on_command=None, owner=OWNER_ID, every=timedelta(seconds=5)):
    client = AtlasClient(owner, box, on_command, every)
    client._dm_channel = lambda: _ret(channel)
    client._atlas_id = channel.atlas_id
    return client


async def test_the_client_sends_a_queued_dm_to_the_owner_once(box, journal):
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    await client.tick()
    await client.tick()
    assert channel.sent == [text_of(journal)]
    assert box.get("journal").state == "sent"
    assert box.get("journal").message_id == channel.stored[0].id


async def test_a_tick_sends_at_most_one_row(box, findings):
    channel = Channel()
    client = make_client(box, channel)
    box.queue("a", text_of(findings["journal"]))
    box.queue("b", text_of(findings["container:batch"]))
    await client.tick()
    assert len(channel.sent) == 1
    await client.tick()
    assert len(channel.sent) == 2


async def test_a_client_send_that_fails_is_retried_and_sent_once(box, journal, clock):
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    channel.fail_with = ConnectionError("discord is down")
    await client.tick()
    assert channel.sent == [] and box.get("journal").state == "queued"
    channel.fail_with = None
    await client.tick()
    assert channel.sent == []  # still inside the backoff
    clock.advance(seconds=OUTBOX_BACKOFF[0].total_seconds() + 1)
    await client.tick()
    clock.advance(days=1)
    await client.tick()
    assert channel.sent == [text_of(journal)]


async def test_no_send_before_the_settle_and_a_failed_settle_is_retried(box, journal):
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    cut = box.claim_next()  # left "sending" by a crash; Discord had already taken it
    await channel.send(cut.text)
    calls = []
    real_history = channel.history

    async def flaky(limit):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError()
        async for m in real_history(limit):
            yield m

    channel.history = flaky
    await client.on_ready()  # the settle fails: logged, nothing is sent
    await client.tick()  # settles now, finds the message, sends nothing
    assert channel.sent == [cut.text]  # only the pre-crash send
    assert box.get("journal").state == "sent"
    client._send_task.cancel()


async def test_a_dm_from_anyone_else_is_ignored(box, caplog):
    assert STRANGER_ID not in (OWNER_ID, ATLAS_ID)
    channel = Channel()
    seen = []

    async def on_command(text):
        seen.append(text)
        return "done"

    client = make_client(box, channel, on_command)
    stranger_dm = Msg(MESSAGE_IDS[0], f"accept {FOUND} because", STRANGER_ID, channel=channel)
    owner_in_guild = Msg(
        MESSAGE_IDS[1], f"accept {FOUND} because", OWNER_ID, guild=object(), channel=channel
    )
    atlas_own = Msg(MESSAGE_IDS[2], f"accept {FOUND} because", channel.atlas_id, channel=channel)
    with caplog.at_level("INFO"):
        for m in (stranger_dm, owner_in_guild, atlas_own):
            await client.on_message(m)
    assert seen == [] and channel.sent == []
    assert "ignored a message" in caplog.text and f"accept {FOUND}" not in caplog.text


async def test_the_owner_command_gets_a_direct_reply(box):
    channel = Channel()
    seen = []

    async def on_command(text):
        seen.append(text)
        return f"accepted {FOUND}"

    client = make_client(box, channel, on_command)
    await client.on_message(
        Msg(MESSAGE_IDS[0], f"accept {FOUND} known drift", OWNER_ID, channel=channel)
    )
    assert seen == [f"accept {FOUND} known drift"] and channel.sent == [f"accepted {FOUND}"]


async def test_a_command_with_no_reply_or_no_handler_says_nothing(box):
    channel = Channel()

    async def quiet(text):
        return None

    for handler in (quiet, None):
        client = make_client(box, channel, handler)
        await client.on_message(Msg(MESSAGE_IDS[0], "hello", OWNER_ID, channel=channel))
    assert channel.sent == []


async def test_a_command_that_raises_gets_a_plain_reply_without_the_error_text(box, caplog):
    channel = Channel()

    async def broken(text):
        raise RuntimeError("secret detail")

    client = make_client(box, channel, broken)
    await client.on_message(Msg(MESSAGE_IDS[0], f"accept {FOUND}", OWNER_ID, channel=channel))
    assert channel.sent == ["I could not do that; the details are in my log."]
    assert "secret detail" not in caplog.text and "RuntimeError" in caplog.text


async def test_on_ready_settles_once_then_starts_the_send_loop_once(box, journal):
    channel = Channel()
    client = make_client(box, channel, every=timedelta(milliseconds=5))
    box.queue("journal", text_of(journal))
    await client.on_ready()
    first = client._send_task
    await client.on_ready()  # a reconnect fires on_ready again
    assert client._send_task is first
    for _ in range(100):
        if channel.sent:
            break
        await asyncio.sleep(0.01)
    assert channel.sent == [text_of(journal)]
    first.cancel()


async def test_the_send_loop_survives_a_failing_tick(box, journal):
    channel = Channel()
    client = make_client(box, channel, every=timedelta(milliseconds=5))
    calls = []
    real_tick = client.tick

    async def tick():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("db locked")
        await real_tick()

    client.tick = tick
    box.queue("journal", text_of(journal))
    await client.on_ready()
    for _ in range(100):
        if channel.sent:
            break
        await asyncio.sleep(0.01)
    assert channel.sent == [text_of(journal)]
    client._send_task.cancel()


async def test_the_real_dm_channel_comes_from_the_owner_user(box):
    channel = Channel()

    class User:
        async def create_dm(self):
            return channel

    client = AtlasClient(OWNER_ID, box, None, timedelta(seconds=5))
    asked = []

    async def fetch_user(uid):
        asked.append(uid)
        return User()

    client.fetch_user = fetch_user
    assert await client._dm_channel() is channel
    assert await client._dm_channel() is channel  # cached
    assert asked == [OWNER_ID]


def discord_default_with_dms_only():
    import discord

    intents = discord.Intents.default()
    intents.dm_messages, intents.message_content, intents.guild_messages = True, False, False
    return intents


async def test_the_client_asks_for_no_privileged_intent(box):
    """A DM to the bot carries its content without the Message Content intent, so login
    never depends on a portal setting."""
    client = AtlasClient(OWNER_ID, box, None, timedelta(seconds=5))
    assert client.intents.dm_messages
    assert client.intents.message_content is False
    assert client.intents.guild_messages is False  # DMs only: no line per guild message
    assert not client.intents.members and not client.intents.presences
    assert client.intents == discord_default_with_dms_only()
    assert client._atlas_id is None


async def test_nothing_is_sent_while_the_settle_keeps_failing(box, journal):
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))

    async def down(limit):
        raise TimeoutError()
        yield  # pragma: no cover  (makes this an async generator)

    channel.history = down
    await client.tick()
    assert channel.sent == [] and box.get("journal").state == "queued"


# ---- Atlas's own messages, and a send whose record failed ---------------------------------


def client_lines(caplog) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "atlas.discord_client"]


async def test_atlas_own_messages_are_ignored_at_debug_and_anyone_elses_at_info(
    box, journal, caplog
):
    """Every DM Atlas sends comes back to him as a message. His own (a real
    sent DM, from the channel double) costs no INFO line; a stranger's (the same message, its
    author failure-injected to the owner's id plus one) still does."""
    channel = Channel()
    seen = []

    async def on_command(text):
        seen.append(text)
        return "done"

    client = make_client(box, channel, on_command)
    box.queue("journal", text_of(journal))
    await client.tick()
    (own,) = channel.stored
    assert own.author.id == ATLAS_ID
    with caplog.at_level(logging.DEBUG, logger="atlas.discord_client"):
        await client.on_message(own)
    assert client_lines(caplog) == [(logging.DEBUG, "ignored my own message")]
    caplog.clear()
    stranger = Msg(own.id, own.content, STRANGER_ID, channel=channel)
    with caplog.at_level(logging.DEBUG, logger="atlas.discord_client"):
        await client.on_message(stranger)
    assert client_lines(caplog) == [(logging.INFO, "ignored a message")]
    assert seen == [] and channel.sent == [text_of(journal)]


def fail_once(box, name):
    """The outbox's `name` write raises the store's error once (failure injection), as a
    locked or full database would; then it works again."""
    real, calls = getattr(box, name), []

    def write(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    setattr(box, name, write)
    return calls


async def tick_as_the_send_loop_does(client):
    """One send-loop tick: an error is logged and the loop goes on (as _send_loop does)."""
    with contextlib.suppress(Exception):  # the loop swallows every tick error
        await client.tick()


async def test_a_sent_dm_whose_record_failed_is_settled_at_the_next_tick(box, journal):
    """Discord took the DM but recording it failed, so its row stayed
    "sending". The next tick settles it again against the DM history (not only a restart):
    marked sent with that message's id, and never sent twice."""
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    fail_once(box, "sent")
    await tick_as_the_send_loop_does(client)
    assert box.get("journal").state == "sending" and channel.sent == [text_of(journal)]
    await tick_as_the_send_loop_does(client)
    done = box.get("journal")
    assert (done.state, done.message_id) == ("sent", channel.stored[0].id)
    await tick_as_the_send_loop_does(client)
    assert channel.sent == [text_of(journal)]


async def test_a_failed_send_whose_retry_record_failed_goes_out_at_the_next_tick(
    box, journal, caplog
):
    """The send failed and so did re-queueing it: the row stayed "sending", in no DM. The next
    tick finds it nowhere in the history, queues it again due now and sends it, once."""
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    channel.fail_with = ConnectionError("discord is down")
    fail_once(box, "failed")
    await tick_as_the_send_loop_does(client)
    assert box.get("journal").state == "sending" and channel.sent == []
    channel.fail_with = None
    await tick_as_the_send_loop_does(client)
    await tick_as_the_send_loop_does(client)
    assert channel.sent == [text_of(journal)] and box.get("journal").state == "sent"
    assert "OperationalError" in caplog.text and text_of(journal) not in caplog.text


class TakenThenFailed(Channel):
    """A channel whose send fails after Discord took the message (failure injection: the
    answer to the send is lost, a timeout or a dropped connection, though the DM is there)."""

    def __init__(self):
        super().__init__()
        self.lost = []

    async def send(self, text):
        if not self.lost:
            message = await super().send(text)
            self.lost.append(message)
            raise ConnectionError("the answer to the send was lost")
        return await super().send(text)


async def test_a_send_that_failed_after_discord_took_it_is_found_not_sent_again(
    box, journal, clock
):
    channel = TakenThenFailed()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    await client.tick()
    assert box.get("journal").state == "queued" and channel.sent == [text_of(journal)]
    clock.advance(seconds=OUTBOX_BACKOFF[0].total_seconds())
    await client.tick()
    done = box.get("journal")
    assert (done.state, done.message_id) == ("sent", channel.lost[0].id)
    clock.advance(days=1)
    await client.tick()
    assert channel.sent == [text_of(journal)]  # in the DMs once


async def test_a_retry_whose_history_cannot_be_read_waits_its_next_turn(box, journal, clock):
    """The send failed; when its retry comes, the DM history cannot be read (injected): the
    retry is not sent blind, it waits the next backoff and looks again."""
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    channel.fail_with = ConnectionError("discord is down")
    await client.tick()
    channel.fail_with = None
    client._settled = True
    real_history, reads = channel.history, []

    async def unreadable(limit):
        reads.append(limit)
        if len(reads) == 1:
            raise TimeoutError()
        async for m in real_history(limit):
            yield m

    channel.history = unreadable
    clock.advance(seconds=OUTBOX_BACKOFF[0].total_seconds())
    await client.tick()
    row = box.get("journal")
    assert (row.state, row.attempts, row.last_error_type) == ("queued", 2, "TimeoutError")
    assert channel.sent == []
    clock.advance(seconds=OUTBOX_BACKOFF[1].total_seconds())
    await client.tick()
    assert channel.sent == [text_of(journal)] and box.get("journal").state == "sent"


async def test_a_retry_that_cannot_look_is_named_once_an_hour_while_it_waits(
    box, journal, clock, caplog
):
    """The send failed; the DM history then cannot be read (injected) at every retry, so the
    row waits as long as that lasts. The log names it at warning on its first such retry and
    again once an hour has passed, not at every retry in between."""
    channel = Channel()
    client = make_client(box, channel)
    box.queue("journal", text_of(journal))
    channel.fail_with = ConnectionError("discord is down")
    await client.tick()
    channel.fail_with = None
    client._settled = True

    async def unreadable(limit):
        raise TimeoutError()
        yield  # an async generator, as the channel's history is

    channel.history = unreadable
    caplog.clear()
    retries = []
    hour = timedelta(hours=1)
    with caplog.at_level(logging.DEBUG, logger="atlas.discord_client"):
        # retry until one falls an hour after the first, and one more after it
        while len(retries) < 2 or retries[-2] - retries[0] < hour:
            clock.at = box.get("journal").next_try
            retries.append(clock.at - TAKEN)
            await client.tick()
    warned = [
        r.created
        for r in caplog.records
        if r.levelno == logging.WARNING and "journal" in r.getMessage()
    ]
    assert retries[-2] - retries[0] >= hour > retries[-3] - retries[0]
    assert len(warned) == 2
    assert all(
        "history cannot be read" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
    )
    assert channel.sent == [] and box.get("journal").state == "queued"
