"""Axiom's scheduled posts. Each job runs once per call; the loops here decide when.

A job reads what it needs, DMs the operators through Operators, and records what it sent in
Memory (this process) and axiom_posts (read after a restart; a write that fails only warns). A post
sent through claims.py is claimed before it is sent, so one sender holds it at a time.
"""

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..clock import eastern_now, eastern_today, seconds_until
from ..operators import Operators

log = logging.getLogger("axiom.jobs")

Job = Callable[[], Awaitable[None]]

# After a daily job fails, its loop waits this long before it looks again, never a tight retry.
RETRY_AFTER_FAILURE = 900


@dataclass
class Memory:
    """What this process has already sent. The day's sets reset when the Eastern date changes; what
    `kept` holds does not."""

    day: str = ""
    alerts: set[str] = field(default_factory=set)
    pregame: set[str] = field(default_factory=set)
    briefs: set[str] = field(default_factory=set)
    _kept: dict[str, set[str]] = field(default_factory=dict)

    def kept(self, name: str) -> set[str]:
        """A job's own set, under its own name, for what it must not send twice on any day."""
        return self._kept.setdefault(name, set())

    def new_day(self) -> None:
        today = eastern_today().isoformat()
        if self.day != today:
            for sent in (self.alerts, self.pregame, self.briefs):
                sent.clear()
            self.day = today


@dataclass
class Axiom:
    """What every job works with: who to tell and what he has sent."""

    operators: Operators
    brain: Any
    started_at: dt.datetime
    memory: Memory = field(default_factory=Memory)


async def run(job: Job) -> bool:
    """Run one job; a failure is logged with its traceback and never stops the loop."""
    try:
        await job()
    except Exception:
        log.exception(f"Job {getattr(job, '__qualname__', job)} failed")
        return False
    return True


async def every(bot, seconds: float, job: Job, memory: Memory, first_delay: float = 0) -> None:
    """Run job every `seconds` once the bot is ready, after an initial delay."""
    await bot.wait_until_ready()
    await asyncio.sleep(first_delay)
    while not bot.is_closed():
        await asyncio.sleep(seconds)
        if bot.is_closed():
            break
        memory.new_day()
        await run(job)


async def daily(
    bot, name: str, hour: int, minute: int, job: Job, memory: Memory, due_now=None
) -> None:
    """Run job at hour:minute Eastern each day; `due_now()` True runs it at once (a catch-up). After
    a job that failed, or is still due after it ran, the loop waits before it looks again: what is
    still due then runs, anything else waits for its next day."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        if not (due_now and due_now()):
            now = eastern_now()
            wait = seconds_until(now, hour, minute)
            at = now.timestamp() + wait
            log.info(f"{name}: next in {wait / 3600:.1f}h")
            while wait > 0:
                await asyncio.sleep(wait)
                if bot.is_closed():
                    return
                wait = at - eastern_now().timestamp()  # the rest, if it ended early by the clock
        memory.new_day()
        if not await run(job) or (due_now and due_now()):
            await asyncio.sleep(RETRY_AFTER_FAILURE)
