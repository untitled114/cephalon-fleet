"""Axiom's DMs to his operators, each sent only if that operator wants it."""

import asyncio
import logging

import aiohttp
import discord

from . import posts

log = logging.getLogger("axiom.operators")

DISCORD_LIMIT = 2000

# What a DM can fail with: Discord's own answer, or the network.
FAILURES = (discord.DiscordException, aiohttp.ClientError, OSError)


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Cut text into Discord-sized chunks, at a newline where one falls inside the limit."""
    if len(text) <= limit:
        return [text]
    chunks = []
    text = text.lstrip("\n")  # Discord refuses an empty message
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut == -1:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return chunks + [text] if text else chunks


class Operators:
    """Sends to every operator; a post tied to a feature skips anyone who switched it off."""

    def __init__(self, bot: discord.Client, admin_ids: set[int]):
        self.bot = bot
        self.ids = admin_ids

    @property
    def first(self) -> int:
        """One of the operators (0 when none)."""
        return next(iter(self.ids), 0)

    def wants(self, feature: str) -> bool:
        """Whether any operator wants this feature's posts."""
        return any(posts.wants(user_id, feature) for user_id in self.ids)

    async def first_user(self) -> discord.User | None:
        """That operator, whose DMs carry the day's cards; None when none is set. Raises discord
        errors: a card round tries again next time."""
        if not self.first:
            return None
        return self.bot.get_user(self.first) or await self.bot.fetch_user(self.first)

    async def _each(self, feature: str | None):
        for user_id in self.ids:
            if feature and not await asyncio.to_thread(posts.wants, user_id, feature):
                continue
            try:
                user = await self.bot.fetch_user(user_id)
            except FAILURES as error:
                log.warning(f"DM to {user_id} failed: {error}")
            else:
                yield user

    async def send(self, text: str, feature: str | None = None) -> int:
        """DM text to every operator who wants it; how many it reached in full."""
        reached = 0
        async for user in self._each(feature):
            try:
                for chunk in split_message(text):
                    await user.send(chunk)
            except FAILURES as error:
                log.warning(f"DM to {user.id} failed: {error}")
            else:
                reached += 1
        return reached

    async def send_embed(self, embed: discord.Embed, feature: str | None = None) -> None:
        async for user in self._each(feature):
            try:
                await user.send(embed=embed)
            except FAILURES as error:
                log.warning(f"Embed DM to {user.id} failed: {error}")
