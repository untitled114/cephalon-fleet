import tomllib
from datetime import timedelta
from pathlib import Path

from amir.config.settings import NewsSettings
from amir.news.watch import SourceWatch
from amir.storage.repos import SourceStateRepo

EXAMPLE_CONFIG = Path(__file__).resolve().parents[2] / "config" / "amir.example.toml"
NEWS = NewsSettings.model_validate(tomllib.loads(EXAMPLE_CONFIG.read_text("utf-8"))["news"])
FORUM = next(s for s in NEWS.sources if s.id == "forum-pc-updates")
# What a poll records when the forum answers 403 (a Cloudflare challenge).
FORBIDDEN = "http 403"
LIMIT = timedelta(minutes=NEWS.failing_alert_minutes)


class Inbox:
    """The owner's DMs; `answer` says whether Discord took the message."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.answer = True

    async def send(self, text: str) -> bool:
        if self.answer:
            self.sent.append(text)
        return self.answer


async def fails_after_success(db, clock) -> SourceStateRepo:
    states = SourceStateRepo(db, clock)
    await states.record_success(FORUM.id, None, None)
    await states.record_error(FORUM.id, FORBIDDEN)
    return states


async def test_example_alerts_after_an_hour() -> None:
    assert NEWS.failing_alert_minutes == 60
    assert NEWS.watch_interval_seconds == 60


async def test_no_dm_while_failing_less_than_the_limit(db, clock) -> None:
    states, inbox = await fails_after_success(db, clock), Inbox()
    clock.advance(LIMIT.total_seconds() - 1)
    assert await SourceWatch(states, NEWS, clock, inbox.send).check() == []


async def test_one_dm_once_failing_past_the_limit(db, clock) -> None:
    states, inbox = await fails_after_success(db, clock), Inbox()
    since = int(clock.now().timestamp())
    watch = SourceWatch(states, NEWS, clock, inbox.send)
    clock.advance(LIMIT.total_seconds())
    assert await watch.check() == inbox.sent
    (text,) = inbox.sent
    assert f"`{FORUM.id}`" in text and FORUM.label in text
    assert f"<t:{since}:f>" in text  # Discord shows it in the reader's own time
    assert FORBIDDEN in text
    clock.advance(3600)
    assert await watch.check() == []  # still failing: no second DM


async def test_recovery_dm_then_a_new_spell_alerts_again(db, clock) -> None:
    states, inbox = await fails_after_success(db, clock), Inbox()
    watch = SourceWatch(states, NEWS, clock, inbox.send)
    clock.advance(LIMIT.total_seconds())
    await watch.check()
    await states.record_success(FORUM.id, None, None)
    (recovered,) = await watch.check()
    assert f"`{FORUM.id}`" in recovered and "again" in recovered
    await states.record_error(FORUM.id, FORBIDDEN)
    clock.advance(LIMIT.total_seconds())
    assert len(await watch.check()) == 1
    assert len(inbox.sent) == 3


async def test_never_answered_source_alerts(db, clock) -> None:
    states, inbox = SourceStateRepo(db, clock), Inbox()
    await states.record_error(FORUM.id, FORBIDDEN)
    (text,) = await SourceWatch(states, NEWS, clock, inbox.send).check()
    assert "never answered" in text and FORBIDDEN in text


async def test_unsent_dm_is_tried_again(db, clock) -> None:
    states, inbox = await fails_after_success(db, clock), Inbox()
    watch = SourceWatch(states, NEWS, clock, inbox.send)
    clock.advance(LIMIT.total_seconds())
    inbox.answer = False
    assert await watch.check() == []
    inbox.answer = True
    assert len(await watch.check()) == 1


async def test_disabled_source_never_alerts(db, clock) -> None:
    states, inbox = await fails_after_success(db, clock), Inbox()
    news = NEWS.model_copy(update={"sources": [FORUM.model_copy(update={"enabled": False})]})
    clock.advance(LIMIT.total_seconds() * 10)
    assert await SourceWatch(states, news, clock, inbox.send).check() == []


async def test_run_checks_on_the_interval(db, clock) -> None:
    states, inbox = await fails_after_success(db, clock), Inbox()
    clock.advance(LIMIT.total_seconds())
    naps: list[float] = []

    async def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 2:
            raise StopAsyncIteration

    watch = SourceWatch(states, NEWS, clock, inbox.send, sleep=sleep)
    try:
        await watch.run()
    except StopAsyncIteration:
        pass
    assert naps == [NEWS.watch_interval_seconds] * 2
    assert len(inbox.sent) == 1
