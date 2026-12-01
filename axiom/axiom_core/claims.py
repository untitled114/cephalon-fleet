"""A card's claim in axiom_posts: claimed before it is sent, recorded once out, released on failure.

axiom_posts has UNIQUE (run_date, post_type), and every sender of a card claims it there. A claim
with no message_id is in flight and stops every other sender, so a sent card records its message
and a send that fails before anything went out releases its own claim. A card can still go out
twice: if its record is not written, if its send is cut off or answered with an error after Discord
took it, or if its sender is slower than STALE_CLAIM.
"""

import asyncio
import datetime as dt
import json
import logging
import threading

from . import db
from .clock import eastern_now

log = logging.getLogger("axiom.claims")

STALE_CLAIM = dt.timedelta(minutes=10)  # Axiom's own claim unsent this long: a sender died


def claim_post(run_date: str, post_type: str, trigger: str) -> int | None:
    """Claim (run_date, post_type): the claim's id, or None if it is taken.

    Raises on database errors: without a claim the card is not sent.
    """
    conn = db.write_connection("axiom")
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO axiom.axiom_posts (run_date, post_type, trigger, sent_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (run_date, post_type) DO NOTHING
                RETURNING id
                """,
                (run_date, post_type, trigger, eastern_now()),
            )
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        conn.close()


def complete_post(post_id: int, entries: list, message_id) -> None:
    """Record the sent card's entries and its message on its claim. The card is out: errors only
    warn."""
    try:
        conn = db.write_connection("axiom")
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE axiom.axiom_posts SET picks_sent = %s, message_id = %s, sent_at = %s "
                    "WHERE id = %s",
                    (json.dumps(entries), str(message_id), eastern_now(), post_id),
                )
                if cur.rowcount == 0:
                    log.warning(f"The sent card's claim {post_id} is gone; nothing records it")
        finally:
            conn.close()
    except Exception as error:
        log.warning(f"Recording the sent card failed (the card was sent): {error}")


def release_post(post_id: int) -> None:
    """Drop this sender's own unsent claim, so another sender can post the card."""
    try:
        conn = db.write_connection("axiom")
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM axiom.axiom_posts WHERE id = %s AND message_id IS NULL", (post_id,)
                )
        finally:
            conn.close()
    except Exception as error:
        log.error(f"Releasing card claim {post_id} failed; it blocks other senders: {error}")


def day_card_claim(run_date: str, post_type: str) -> dict | None:
    """A card's claim row for the day: id, trigger, message_id, sent_at; None if unclaimed."""
    conn = db.write_connection("axiom")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, trigger, message_id, sent_at FROM axiom.axiom_posts "
                "WHERE run_date = %s AND post_type = %s",
                (run_date, post_type),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    return dict(zip(("id", "trigger", "message_id", "sent_at"), row, strict=True)) if row else None


def release_stale_claim(run_date: str, post_type: str, trigger: str) -> None:
    """Drop Axiom's own claim (its trigger) left unsent for STALE_CLAIM; never anyone else's."""
    conn = db.write_connection("axiom")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM axiom.axiom_posts WHERE run_date = %s AND post_type = %s AND "
                "trigger = %s "
                "AND message_id IS NULL AND sent_at < %s",
                (run_date, post_type, trigger, eastern_now() - STALE_CLAIM),
            )
    finally:
        conn.close()


class _Claiming:
    """One claim made in a thread, which its sender may stop waiting for. Whoever is last to know,
    the thread or the sender, lets the claim go."""

    def __init__(self):
        self._lock, self._post_id, self._unwanted = threading.Lock(), None, False

    def claim(self, run_date: str, post_type: str, trigger: str) -> int | None:
        post_id = claim_post(run_date, post_type, trigger)
        with self._lock:
            self._post_id, unwanted = post_id, self._unwanted
        if unwanted and post_id is not None:
            release_post(post_id)
        return post_id

    def abandon(self) -> None:
        with self._lock:
            self._unwanted, post_id = True, self._post_id
        if post_id is not None:
            release_post(post_id)


async def send_claimed_card(send, run_date: str, post_type: str, trigger: str, entries, messages):
    """Claim the card, send its messages, record the first: "sent", or "taken" when another
    sender holds the claim. A send that fails before anything went out releases the claim; one
    that fails part-way records it as sent, and its other messages never go out. Either way the
    error is raised. A database error on the claim raises with nothing sent."""
    import discord

    if isinstance(messages, discord.Embed):
        messages = [messages]
    messages = list(messages)
    if not messages:
        raise ValueError("a card with no messages is not claimed")
    claiming = _Claiming()
    try:
        post_id = await asyncio.to_thread(claiming.claim, run_date, post_type, trigger)
    except asyncio.CancelledError:  # the thread goes on without this sender
        claiming.abandon()
        raise
    if post_id is None:
        return "taken"
    first = None
    try:
        for embed in messages:
            message = await send(embed=embed)
            first = first or message
    except BaseException:  # a cancelled task too: the claim must not stay unsent
        if first is None:
            release_post(post_id)
        else:
            complete_post(post_id, entries, first.id)
        raise
    await asyncio.to_thread(complete_post, post_id, entries, first.id)
    return "sent"


async def find_sent_card(channel, me_id: int, after: dt.datetime, titles: tuple[str, ...]):
    """Axiom's first card whose title is one of `titles`, among the 50 messages that follow `after`
    in an operator's DMs, or None."""
    async for message in channel.history(after=after, oldest_first=True, limit=50):
        if message.author.id == me_id and message.embeds and message.embeds[0].title in titles:
            return message
    return None
