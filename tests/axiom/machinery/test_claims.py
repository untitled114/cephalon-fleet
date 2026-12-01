"""A post's claim in axiom_posts: claimed before it is sent, recorded once out, released on failure,
so one sender holds a post at a time. The driver is faked at psycopg2.connect.

The data is real, from two captures of one evening (cut copies, provenance in each): when the first
was read, axiom_posts held no row for that night's first pre-game post; when the second was, it did,
and that row's id is the one a claim gets back here. The post's message is titled with the game's
own name on ESPN's scoreboard; it records no entries. Discord's refusals are its own documented
errors.
"""

import asyncio
import json
import threading
import time

import discord
import psycopg2
import pytest
import time_machine

from axiom_core import claims, http
from tests.axiom.machinery import fakes
from tests.axiom.machinery.conftest import body, capture, moment
from tests.axiom.replay import decode

TRIGGER = "bot"  # the trigger axiom_posts records for Axiom's own posts (posts.record_post)
REFUSED = psycopg2.OperationalError("could not connect to server: Connection refused")

BEFORE = capture("pregame_an_hour_before_the_seven_oclock_tips")
AFTER = capture("pregame_once_axiom_has_posted_it")


def _post() -> tuple[str, str, int]:
    """The post recorded between the two captures: its day, its type and its id."""
    for read in AFTER["queries"]:
        if "FROM axiom_posts" in read["query"] and read["rows"]:
            run_date, post_type = decode(read["params"])
            return run_date, post_type, read["rows"][0]["id"]
    raise AssertionError("the later capture recorded no post")


RUN_DATE, POST_TYPE, POST_ID = _post()
NOW = moment(BEFORE)


def _messages(count: int = 1) -> list[discord.Embed]:
    """The post's messages, titled with that night's games as ESPN named them, its own first."""
    events = body(BEFORE, http.ESPN_SCOREBOARD_URL)["events"]
    ours = next(e for e in events if f"pregame:{e['id']}" == POST_TYPE)
    games = [ours, *(e for e in events if e is not ours)]
    return [discord.Embed(title=game["name"]) for game in games[:count]]


def test_a_claim_gets_the_posts_id_and_a_second_claim_is_taken(monkeypatch, db_login):
    reads = [q for q in BEFORE["queries"] if "FROM axiom_posts" in q["query"]]
    assert [q["rows"] for q in reads if decode(q["params"]) == (RUN_DATE, POST_TYPE)] == [[]]
    driver = fakes.driver(monkeypatch, db_login, answers=[(POST_ID,), None])

    with time_machine.travel(NOW, tick=False):
        assert claims.claim_post(RUN_DATE, POST_TYPE, TRIGGER) == POST_ID
        assert claims.claim_post(RUN_DATE, POST_TYPE, TRIGGER) is None  # its row is there now

    assert driver.statements[0] == (
        "INSERT INTO axiom.axiom_posts (run_date, post_type, trigger, sent_at) VALUES (%s, %s, "
        "%s, %s) "
        "ON CONFLICT (run_date, post_type) DO NOTHING RETURNING id",
        (RUN_DATE, POST_TYPE, TRIGGER, NOW),
    )
    assert "-c timezone=America/New_York" in driver.options


def test_an_unclaimed_post_has_no_claim_to_read(monkeypatch, db_login):
    driver = fakes.driver(monkeypatch, db_login)  # no row, as at the first capture

    assert claims.day_card_claim(RUN_DATE, POST_TYPE) is None
    assert driver.statements == [
        (
            "SELECT id, trigger, message_id, sent_at FROM axiom.axiom_posts "
            "WHERE run_date = %s AND post_type = %s",
            (RUN_DATE, POST_TYPE),
        )
    ]


def test_a_sent_post_records_its_message(monkeypatch, db_login):
    driver = fakes.driver(monkeypatch, db_login)

    with time_machine.travel(NOW, tick=False):
        claims.complete_post(POST_ID, [], fakes.MESSAGE_ID)

    query, (sent, message_id, sent_at, post_id) = driver.statements[0]
    assert query.startswith("UPDATE axiom.axiom_posts SET ") and query.endswith(" WHERE id = %s")
    assert (message_id, sent_at, post_id) == (str(fakes.MESSAGE_ID), NOW, POST_ID)
    assert json.loads(sent) == []


def test_recording_a_sent_post_never_raises(monkeypatch, db_login, caplog):
    fakes.driver(monkeypatch, db_login, fail=REFUSED)  # failure injection: the database is down

    claims.complete_post(POST_ID, [], fakes.MESSAGE_ID)

    assert "Recording the sent card failed (the card was sent)" in caplog.text


def test_a_release_drops_only_its_own_unsent_claim(monkeypatch, db_login):
    driver = fakes.driver(monkeypatch, db_login)

    claims.release_post(POST_ID)

    assert driver.statements == [
        ("DELETE FROM axiom.axiom_posts WHERE id = %s AND message_id IS NULL", (POST_ID,))
    ]


def test_a_release_that_fails_says_the_claim_blocks_other_senders(monkeypatch, db_login, caplog):
    fakes.driver(monkeypatch, db_login, fail=REFUSED)  # failure injection: the database is down

    claims.release_post(POST_ID)

    assert f"Releasing card claim {POST_ID} failed; it blocks other senders" in caplog.text


def test_a_stale_claim_is_released_only_if_its_senders_and_unsent(monkeypatch, db_login):
    driver = fakes.driver(monkeypatch, db_login)

    with time_machine.travel(NOW, tick=False):
        claims.release_stale_claim(RUN_DATE, POST_TYPE, TRIGGER)

    assert driver.statements == [
        (
            "DELETE FROM axiom.axiom_posts WHERE run_date = %s AND post_type = %s AND trigger = %s "
            "AND message_id IS NULL AND sent_at < %s",
            (RUN_DATE, POST_TYPE, TRIGGER, NOW - claims.STALE_CLAIM),
        )
    ]


def _send(channel, messages):
    return claims.send_claimed_card(channel.send, RUN_DATE, POST_TYPE, TRIGGER, [], messages)


def _verbs(driver) -> list[str]:
    return [query.split()[0] for query, _ in driver.statements]


async def test_a_claimed_post_is_sent_and_recorded(monkeypatch, db_login):
    driver, channel, (message,) = (
        fakes.driver(monkeypatch, db_login, answers=[(POST_ID,)]),
        fakes.Channel(),
        _messages(),
    )

    assert await _send(channel, message) == "sent"  # one embed, as a card of one message

    assert channel.sent == [message] and _verbs(driver) == ["INSERT", "UPDATE"]


async def test_a_post_another_sender_claimed_is_not_sent(monkeypatch, db_login):
    driver, channel = fakes.driver(monkeypatch, db_login), fakes.Channel()

    assert await _send(channel, _messages()) == "taken"

    assert channel.sent == [] and _verbs(driver) == ["INSERT"]


async def test_a_send_that_fails_first_releases_the_claim(monkeypatch, db_login):
    driver = fakes.driver(monkeypatch, db_login, answers=[(POST_ID,)])
    channel = fakes.Channel(fail_on=0)  # failure injection: Discord refuses the first message

    with pytest.raises(discord.Forbidden):
        await _send(channel, _messages(2))

    assert channel.sent == [] and _verbs(driver) == ["INSERT", "DELETE"]


async def test_a_send_that_fails_part_way_records_what_went_out(monkeypatch, db_login):
    driver = fakes.driver(monkeypatch, db_login, answers=[(POST_ID,)])
    channel, messages = fakes.Channel(fail_on=1), _messages(2)  # the second message is refused

    with pytest.raises(discord.Forbidden):
        await _send(channel, messages)

    assert channel.sent == messages[:1] and _verbs(driver) == ["INSERT", "UPDATE"]
    assert driver.statements[-1][1][1] == str(fakes.MESSAGE_ID)


async def test_a_cancelled_send_releases_the_claim(monkeypatch, db_login):
    driver = fakes.driver(monkeypatch, db_login, answers=[(POST_ID,)])

    async def cancelled(embed):  # failure injection: the task is cancelled mid-send
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await claims.send_claimed_card(cancelled, RUN_DATE, POST_TYPE, TRIGGER, [], _messages())

    assert _verbs(driver) == ["INSERT", "DELETE"]


def _slow_claim(monkeypatch):
    """The real claim, held in its thread: started says it began, go lets it on, done says it
    returned."""
    claim, started, go, done = claims.claim_post, *(threading.Event() for _ in range(3))

    def held(*args):
        started.set()
        go.wait(5)
        try:
            return claim(*args)
        finally:
            done.set()

    monkeypatch.setattr(claims, "claim_post", held)
    return started, go, done


async def _until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it never happened")


async def test_a_send_cancelled_while_it_claims_leaves_no_claim(monkeypatch, db_login):
    driver, channel = fakes.driver(monkeypatch, db_login, answers=[(POST_ID,)]), fakes.Channel()
    started, go, _ = _slow_claim(monkeypatch)
    task = asyncio.create_task(_send(channel, _messages()))
    await asyncio.to_thread(started.wait, 5)

    task.cancel()  # failure injection: before the claim's thread has inserted its row
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()

    await _until(lambda: _verbs(driver) == ["INSERT", "DELETE"])
    assert channel.sent == []


async def test_a_send_cancelled_as_its_claim_returns_leaves_no_claim(monkeypatch, db_login):
    driver, channel = fakes.driver(monkeypatch, db_login, answers=[(POST_ID,)]), fakes.Channel()
    started, go, done = _slow_claim(monkeypatch)
    task = asyncio.create_task(_send(channel, _messages()))
    await asyncio.to_thread(started.wait, 5)

    go.set()
    done.wait(5)  # the loop is held: the row is in, and the task hasn't heard of it
    time.sleep(0.05)
    task.cancel()  # failure injection
    with pytest.raises(asyncio.CancelledError):
        await task

    await _until(lambda: _verbs(driver) == ["INSERT", "DELETE"])
    assert channel.sent == []


async def test_a_cancelled_send_leaves_another_senders_claim_alone(monkeypatch, db_login):
    driver, channel = fakes.driver(monkeypatch, db_login), fakes.Channel()  # taken: no id
    started, go, done = _slow_claim(monkeypatch)
    task = asyncio.create_task(_send(channel, _messages()))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()  # failure injection
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()
    await asyncio.to_thread(done.wait, 5)
    await asyncio.sleep(0.05)

    assert _verbs(driver) == ["INSERT"] and channel.sent == []


@pytest.mark.parametrize("empty", [list, lambda: iter([])])
async def test_a_post_without_messages_is_refused_before_it_is_claimed(
    monkeypatch, db_login, empty
):
    driver, channel = fakes.driver(monkeypatch, db_login, answers=[(POST_ID,)]), fakes.Channel()

    with pytest.raises(ValueError, match="no messages"):
        await _send(channel, empty())

    assert driver.statements == []


def test_a_sent_post_whose_claim_is_gone_says_so(monkeypatch, db_login, caplog):
    fakes.driver(monkeypatch, db_login, rowcount=0)  # failure injection: no row to record it on

    claims.complete_post(POST_ID, [], fakes.MESSAGE_ID)

    assert f"The sent card's claim {POST_ID} is gone; nothing records it" in caplog.text


async def test_without_a_claim_nothing_is_sent(monkeypatch, db_login):
    fakes.driver(monkeypatch, db_login, fail=REFUSED)  # failure injection: the database is down
    channel = fakes.Channel()

    with pytest.raises(psycopg2.OperationalError):
        await _send(channel, _messages())

    assert channel.sent == []


async def test_a_sent_post_is_found_in_the_dms_by_its_title():
    ours, other = _messages(2)
    channel = fakes.Channel(
        history=[
            fakes.message(fakes.OPERATOR, ours),  # the operator's, not Axiom's
            fakes.message(fakes.BOT, other),  # Axiom's, another title
            fakes.message(fakes.BOT, ours),
        ]
    )

    found = await claims.find_sent_card(channel, fakes.BOT, NOW, (ours.title,))

    assert found.embeds == [ours] and found.author.id == fakes.BOT and channel.read_after == NOW


async def test_a_post_not_in_the_dms_is_not_found():
    ours, other = _messages(2)
    channel = fakes.Channel(history=[fakes.message(fakes.BOT, other)])

    assert await claims.find_sent_card(channel, fakes.BOT, NOW, (ours.title,)) is None
