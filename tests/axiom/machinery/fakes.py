"""Axiom's machinery at its edges: Discord (users, a bot that finds them, a DM channel) and
psycopg2. Each fake records what it was asked, as plain data, and answers only with what a test
hands it."""

from types import SimpleNamespace

import discord
import psycopg2

# Example IDs from Discord's own documentation: an operator, anyone else, and Axiom's own
# application (a bot user's ID is its application's); a sent message carries the example
# snowflake too.
OPERATOR = 175928847299117063
STRANGER = 80351110224678912
BOT = 172150183260323840
MESSAGE_ID = 175928847299117063


# ── Discord ──────────────────────────────────────────────────────────────────────────────────────


def payload(content=None, embed=None) -> dict:
    sent = {}
    if content is not None:
        sent["text"] = content
    if embed is not None:
        sent["embeds"] = [embed.to_dict()]
    return sent


class User:
    def __init__(self, user_id: int, outbox: list):
        self.id = user_id
        self._outbox = outbox

    async def send(self, content=None, *, embed=None):
        self._outbox.append({"to": self.id, **payload(content, embed)})


class Bot:
    """Finds users for Operators; every DM lands in .outbox."""

    def __init__(self):
        self.outbox: list[dict] = []

    def get_user(self, user_id: int) -> None:
        return None  # never in discord.py's cache: Operators fetches the user

    async def fetch_user(self, user_id: int) -> User:
        return User(user_id, self.outbox)


class _Answer:
    """The parts of Discord's HTTP answer discord.py reads when it raises."""

    def __init__(self, status: int, reason: str):
        self.status, self.reason = status, reason


def cannot_dm() -> discord.Forbidden:
    """Discord's answer to a DM the user doesn't accept (its JSON error code 50007)."""
    return discord.Forbidden(
        _Answer(403, "Forbidden"), {"code": 50007, "message": "Cannot send messages to this user"}
    )


def unknown_user() -> discord.NotFound:
    """Discord's answer for a user it doesn't know (its JSON error code 10013)."""
    return discord.NotFound(_Answer(404, "Not Found"), {"code": 10013, "message": "Unknown User"})


class Channel:
    """An operator's DM channel: what was sent to it, its history, and a send that can fail."""

    def __init__(self, history=(), fail_on: int | None = None):
        self.sent: list[discord.Embed] = []
        self._history, self._fail_on = list(history), fail_on
        self.read_after = None

    async def send(self, embed):
        if self._fail_on is not None and len(self.sent) == self._fail_on:
            raise cannot_dm()
        self.sent.append(embed)
        return SimpleNamespace(id=MESSAGE_ID)

    def history(self, after=None, oldest_first=None, limit=None):
        self.read_after = after

        async def read():
            for message in self._history:
                yield message

        return read()


def message(author_id: int, embed: discord.Embed):
    return SimpleNamespace(author=SimpleNamespace(id=author_id), embeds=[embed], id=MESSAGE_ID)


# ── psycopg2 ─────────────────────────────────────────────────────────────────────────────────────


class Driver:
    """psycopg2 at its edge: records each statement, answers fetchone from a queue."""

    def __init__(self, answers=(), fail=None, rowcount=1):
        self.statements, self.answers, self.fail = [], list(answers), fail
        self.options, self.rowcount = None, rowcount

    def connect(self, **kwargs):
        self.options = kwargs.get("options")
        return _Connection(self)


class _Connection:
    def __init__(self, driver):
        self.driver = driver
        self.autocommit = False

    def cursor(self):
        return _Cursor(self.driver)

    def close(self):
        pass


class _Cursor:
    def __init__(self, driver):
        self.driver, self.rowcount = driver, driver.rowcount

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        if self.driver.fail:
            raise self.driver.fail
        self.driver.statements.append((" ".join(query.split()), params))

    def fetchone(self):
        return self.driver.answers.pop(0) if self.driver.answers else None


def driver(monkeypatch, db_login, **kwargs) -> Driver:
    """The fake driver, with example login settings."""
    fake = Driver(**kwargs)
    monkeypatch.setattr(psycopg2, "connect", fake.connect)
    return fake
