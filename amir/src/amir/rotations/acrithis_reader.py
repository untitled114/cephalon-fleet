"""Reads the wiki's page about Acrithis's weekly offers now and then.

The page is asked for only if it changed since the last good read. A failure keeps what was read
before: a report says itself which week it is for, and when it was last really read, so one that
could not be read again is not shown as settled. The first failure in a row is a warning here; the
fetcher logs each of its own retries.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Protocol

from amir.clock import Clock
from amir.config.settings import RotationsSettings
from amir.net.http import FetchError, FetchResult
from amir.rotations.acrithis import Report, parse_report

log = logging.getLogger(__name__)

# Seconds one read may take: the HTTP timeouts only bound silence, not a slow download.
DEADLINE = 120.0


class _Fetcher(Protocol):
    async def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult: ...


class AcrithisReader:
    def __init__(
        self,
        fetcher: _Fetcher,
        settings: RotationsSettings,
        clock: Clock,
        *,
        has_channel: bool,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._fetcher = fetcher
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self._etag: str | None = None
        self._last_modified: str | None = None
        self._failing = False
        self.enabled = settings.enabled and settings.acrithis and has_channel
        self.report: Report | None = None  # the last one read

    async def run(self) -> None:
        while self.enabled:
            await self.poll_once()
            await self._sleep(self._settings.acrithis_poll_minutes * 60)

    async def poll_once(self) -> None:
        asked = self._clock.now()  # an answer may be as old as the question
        try:
            async with asyncio.timeout(DEADLINE):
                result = await self._fetcher.fetch(
                    self._settings.acrithis_url,
                    etag=self._etag,
                    last_modified=self._last_modified,
                )
            if not result.not_modified:
                self.report = parse_report(
                    result.body or b"", last_modified=result.last_modified, read=asked
                )
                self._etag, self._last_modified = result.etag, result.last_modified
            elif self.report is not None:
                self.report = replace(self.report, read=asked)
        except Exception as exc:
            kind = exc.kind if isinstance(exc, FetchError) else type(exc).__name__
            level = logging.DEBUG if self._failing else logging.WARNING
            log.log(level, "Acrithis's page not read kind=%s", kind)
            self._failing = True
            return
        if self._failing:
            log.info("Acrithis's page read again")
        self._failing = False
