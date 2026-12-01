"""Axiom's DMs to his operators: a long post goes out in Discord-sized pieces, cut at a line break
where one falls inside the limit; a post tied to a feature goes to each operator who wants it; a
DM that Discord refuses is logged and the rest still go. The posts are real (the injury report
Axiom writes from recorded rows, ESPN's recorded answers), so is the operator's settings read, and
Discord's refusals are its own documented errors.

No capture recorded a stored setting switched off, so skipping an operator who switched a
feature off is not tested here.
"""

import threading

import aiohttp
import discord
import pytest
import time_machine

from axiom_core import db, http, injuries, posts
from axiom_core.operators import DISCORD_LIMIT, Operators, split_message
from tests.axiom.machinery import fakes
from tests.axiom.machinery.conftest import FIXTURE, body, capture, moment


def _injury_report(replay_of) -> str:
    """The injury report Axiom writes from a real day's rows: well past one message."""
    recorded = capture("game_day_before_the_games")
    replay_of(FIXTURE / "game_day_before_the_games.json")
    with time_machine.travel(moment(recorded), tick=False):
        return injuries.injury_section()


def _game() -> discord.Embed:
    """A post titled with a real game's name, as ESPN wrote it."""
    board = body(capture("pregame_an_hour_before_the_seven_oclock_tips"), http.ESPN_SCOREBOARD_URL)
    return discord.Embed(title=board["events"][0]["name"])


def test_a_long_post_is_cut_at_the_last_line_break_that_fits(replay_of):
    report = _injury_report(replay_of)
    assert len(report) > DISCORD_LIMIT

    pieces = split_message(report)

    assert len(pieces) > 1 and all(len(piece) <= DISCORD_LIMIT for piece in pieces)
    assert "\n".join(pieces) == report
    for piece, after in zip(pieces, pieces[1:], strict=False):  # the next line did not fit
        assert len(piece) + 1 + len(after.split("\n", 1)[0]) >= DISCORD_LIMIT


def test_a_post_without_line_breaks_is_cut_at_the_limit():
    text = capture("game_day_before_the_games")["http"][0]["body"]  # ESPN's answer: a single line
    assert "\n" not in text and len(text) > DISCORD_LIMIT

    pieces = split_message(text)

    assert "".join(pieces) == text
    assert all(len(piece) == DISCORD_LIMIT for piece in pieces[:-1])


def test_no_piece_is_ever_empty():
    """Discord refuses an empty message. Injected: line breaks before and inside ESPN's answer."""
    text = capture("game_day_before_the_games")["http"][0]["body"]
    for spoiled in ("\n" + text, "\n\n\n" + text, text[:2000] + "\n\n\n" + text[2000:4100]):
        pieces = split_message(spoiled)
        assert all(piece.strip() and len(piece) <= DISCORD_LIMIT for piece in pieces)
        assert "".join(pieces).replace("\n", "") == spoiled.replace("\n", "")


def test_a_short_post_is_one_message():
    reply = capture("schedule_in_the_off_season")["expected"]

    assert split_message(reply) == [reply]


async def test_an_operator_who_wants_a_post_gets_every_piece(replay_of):
    report = _injury_report(replay_of)
    recorded = capture("slash_settings_alerts_off")  # the operator's settings, read before saving
    replay_of(FIXTURE / "slash_settings_alerts_off.json")
    bot = fakes.Bot()

    with time_machine.travel(moment(recorded), tick=False):
        await Operators(bot, {fakes.OPERATOR}).send(report, feature="alerts")

    assert bot.outbox == [{"to": fakes.OPERATOR, "text": p} for p in split_message(report)]


async def test_a_post_for_everyone_goes_out_without_reading_settings(monkeypatch):
    bot, game = fakes.Bot(), _game()

    def read(*args):
        raise AssertionError("a post for everyone read an operator's settings")

    monkeypatch.setattr(db, "execute_query", read)
    await Operators(bot, {fakes.OPERATOR}).send_embed(game)

    assert bot.outbox == [{"to": fakes.OPERATOR, "embeds": [game.to_dict()]}]


async def test_the_first_operator_is_fetched_when_discord_has_not_cached_him():
    user = await Operators(fakes.Bot(), {fakes.OPERATOR}).first_user()

    assert user.id == fakes.OPERATOR


async def test_without_operators_nobody_is_first():
    nobody = Operators(fakes.Bot(), set())

    assert nobody.first == 0 and await nobody.first_user() is None


class _Discord(fakes.Bot):
    """Knows the operator only, and answers as Discord does: an unknown user, a closed DM."""

    def __init__(self, dms_open: bool = True):
        super().__init__()
        self.dms_open = dms_open

    async def fetch_user(self, user_id: int) -> fakes.User:
        if user_id != fakes.OPERATOR:
            raise fakes.unknown_user()
        user = await super().fetch_user(user_id)
        if not self.dms_open:

            async def refused(content=None, *, embed=None):
                raise fakes.cannot_dm()

            user.send = refused
        return user


def _logged(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records]


async def test_a_user_discord_does_not_know_is_logged_and_the_rest_still_get_it(caplog):
    reply, bot = capture("schedule_in_the_all_star_break")["expected"], _Discord()

    await Operators(bot, {fakes.STRANGER, fakes.OPERATOR}).send(reply)

    assert bot.outbox == [{"to": fakes.OPERATOR, "text": reply}]
    assert _logged(caplog) == [
        f"DM to {fakes.STRANGER} failed: 404 Not Found (error code: 10013): Unknown User"
    ]


@pytest.mark.parametrize("fails", ["fetch_user", "send"])
async def test_a_network_failure_is_logged_and_the_rest_still_get_it(monkeypatch, caplog, fails):
    reply, bot = capture("schedule_in_the_all_star_break")["expected"], fakes.Bot()
    fetch = bot.fetch_user
    error = aiohttp.ServerDisconnectedError()

    async def fetch_user(user_id):  # failure injection: the connection drops for one operator
        if user_id != fakes.STRANGER:
            return await fetch(user_id)
        if fails == "fetch_user":
            raise error
        user = await fetch(user_id)

        async def dropped(*args, **kwargs):
            raise error

        user.send = dropped
        return user

    monkeypatch.setattr(bot, "fetch_user", fetch_user)
    operators = Operators(bot, {fakes.STRANGER, fakes.OPERATOR})

    assert await operators.send(reply) == 1
    await operators.send_embed(_game())

    assert bot.outbox == [
        {"to": fakes.OPERATOR, "text": reply},
        {"to": fakes.OPERATOR, "embeds": [_game().to_dict()]},
    ]
    assert [line.count(str(fakes.STRANGER)) for line in _logged(caplog)] == [1, 1]


async def test_settings_are_read_off_the_event_loop(monkeypatch):
    read_in = []

    def wants(user_id, feature):
        read_in.append(threading.get_ident())
        return True

    monkeypatch.setattr(posts, "wants", wants)
    await Operators(fakes.Bot(), {fakes.OPERATOR}).send_embed(_game(), feature="alerts")

    assert read_in and read_in[0] != threading.get_ident()


async def test_a_closed_dm_is_logged(caplog):
    reply, operators = capture("schedule_in_the_all_star_break")["expected"], {fakes.OPERATOR}
    refused = "failed: 403 Forbidden (error code: 50007): Cannot send messages to this user"

    await Operators(_Discord(dms_open=False), operators).send(reply)
    await Operators(_Discord(dms_open=False), operators).send_embed(_game())

    assert _logged(caplog) == [
        f"DM to {fakes.OPERATOR} {refused}",
        f"Embed DM to {fakes.OPERATOR} {refused}",
    ]
