"""Tell the owner when a news source keeps failing, and when it answers again.

A source is failing while its last poll recorded an error. Once it has been failing for
failing_alert_minutes since its last success (or has never answered), the owner gets one DM;
when it answers again, one more. Nothing is repeated while the state holds, and a DM that
could not be sent is tried again at the next check. Which sources were reported lives in
memory: after a restart a source still failing is reported once more.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from amir.clock import Clock
from amir.config.settings import NewsSettings, NewsSourceSettings
from amir.storage.repos import SourceState, SourceStateRepo

log = logging.getLogger(__name__)

Send = Callable[[str], Awaitable[bool]]


def _since(state: SourceState) -> str:
    if state.last_success_at is None:
        return "it never answered"
    return f"<t:{int(state.last_success_at.timestamp())}:f>"


def failing_text(src: NewsSourceSettings, state: SourceState) -> str:
    return (
        f"News source `{src.id}` ({src.label}) has been failing since {_since(state)}: "
        f"{state.last_error}. Its news is not reaching the channel."
    )


def recovered_text(src: NewsSourceSettings) -> str:
    return f"News source `{src.id}` ({src.label}) answers again."


class SourceWatch:
    def __init__(
        self,
        states: SourceStateRepo,
        settings: NewsSettings,
        clock: Clock,
        send: Send,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._states = states
        self._settings = settings
        self._clock = clock
        self._send = send
        self._sleep = sleep
        self._reported: set[str] = set()

    async def run(self) -> None:
        while True:
            await self.check()
            await self._sleep(self._settings.watch_interval_seconds)

    async def check(self) -> list[str]:
        """Send what is due now; returns the texts that went out."""
        limit = timedelta(minutes=self._settings.failing_alert_minutes)
        now = self._clock.now()
        sent: list[str] = []
        for src in self._settings.sources:
            if not src.enabled:
                continue
            state = await self._states.get(src.id)
            if state.last_error is not None and src.id not in self._reported:
                if state.last_success_at is None or now - state.last_success_at >= limit:
                    if await self._deliver(failing_text(src, state)):
                        self._reported.add(src.id)
                        sent.append(failing_text(src, state))
            elif state.last_error is None and src.id in self._reported:
                if await self._deliver(recovered_text(src)):
                    self._reported.discard(src.id)
                    sent.append(recovered_text(src))
        return sent

    async def _deliver(self, text: str) -> bool:
        try:
            return await self._send(text)
        except Exception:
            log.exception("news source DM could not be sent")
            return False
