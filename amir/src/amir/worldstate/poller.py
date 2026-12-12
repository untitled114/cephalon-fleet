"""World-state polling: feeds the cycle cards, Baro Ki'Teer, the gift alerts and the weekly
rotations, and caches WFCD's item names.

Each poll fetches the official world state and WFCD's concurrently. The cycle service is fed as
soon as WFCD answers, whatever the official fetch is doing; Baro, who needs both, comes after.
Every fetch has a deadline (`OFFICIAL_DEADLINE`, `WFCD_DEADLINE`, `ITEMS_DEADLINE`), because
the HTTP timeouts only bound silence, not a whole slow download. Everything is isolated: a source
that fails, overruns its deadline or sends an unusable body, or a service that raises, is logged
and listed in the poll's errors, and the rest still runs. WFCD's snapshots are passed through as
they come. They can be over an hour old; the cycle service ignores stale ones and rolls forward
locally.

The gift alerts, then the rotations, are fed last of all: they may have to wait for Discord. They
are fed on every poll, with None for a part that could not be read (and no texts), because what
they posted before may be due an edit or another try. While one is switched off, its parts of the
feeds are not read, so they are no errors either.

The item-name database (about 1.8 MB, and sometimes slow) is refreshed when it is
`items_refresh_hours` old, only after cycles and Baro are fed, so its slowness never delays them.
While the cache has never been filled it is fetched after cycles but before Baro (and the alerts
and rotations), on every poll until it succeeds: Baro's arrival card is queued once, and must not
miss the real item names.
A failed refresh of a filled cache keeps the cached names and is retried no sooner than
`ITEMS_RETRY_AFTER` later. The name index is built from the cache once, and rebuilt only after a
refresh replaces it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol

from amir.alerts.service import AlertsService
from amir.baro.names import ItemNameIndex
from amir.baro.service import BaroService
from amir.clock import Clock
from amir.config.settings import WorldStateSettings
from amir.cycles.service import CycleService
from amir.net.http import FetchError, FetchResult
from amir.publishing.sanitize import neutralise_mentions, truncate
from amir.rotations.service import RotationsService
from amir.storage.repos import ExportNameRepo, ItemNameRepo
from amir.worldstate.export import ExportNames
from amir.worldstate.official import (
    ArchonWeek,
    BaroVisit,
    CircuitWeek,
    OfficialAlert,
    WorldStateParseError,
    parse_alerts,
    parse_archon,
    parse_circuit,
    parse_void_trader,
)
from amir.worldstate.wfcd import (
    AlertText,
    ArchonPlaces,
    CycleSnapshot,
    SteelPath,
    parse_alert_texts,
    parse_archon_places,
    parse_baro_location,
    parse_cycles,
    parse_inventory_names,
    parse_item_names,
    parse_steel_path,
)

log = logging.getLogger(__name__)

# Seconds a whole fetch may take, retries included; past it the fetch is cancelled and recorded.
OFFICIAL_DEADLINE = 45.0
WFCD_DEADLINE = 45.0
ITEMS_DEADLINE = 120.0
ITEMS_RETRY_AFTER = timedelta(hours=1)
_ERROR_TEXT_LIMIT = 200
# Of the alerts that could not be read, how many are listed, and how much of each.
_SKIPPED_LISTED = 3
_SKIPPED_TEXT_LIMIT = 120

ItemsDue = Literal["first_fill", "refresh"]


class Fetcher(Protocol):
    async def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult: ...


@dataclass(frozen=True)
class PollSummary:
    """One poll's outcome. A source is ok when it was fetched and fully parsed."""

    official_ok: bool
    wfcd_ok: bool
    items_refreshed: bool
    errors: list[str]


@dataclass
class _Official:
    """One poll's reading; `alerts` is None when there is none, () when the feed lists none."""

    ok: bool = False
    visit: BaroVisit | None = None
    alerts: tuple[OfficialAlert, ...] | None = None
    # False when some alerts could not be read: `alerts` is then not the whole list.
    whole: bool = True
    circuit: CircuitWeek | None = None
    archon: ArchonWeek | None = None


@dataclass
class _Wfcd:
    ok: bool = False
    cycles: dict[str, CycleSnapshot] | None = None
    location: tuple[datetime, str] | None = None
    names: dict[str, str] = field(default_factory=dict)
    # None when the community feed's alerts could not be read: then no alert waits for names.
    texts: dict[str, AlertText] | None = None
    steel: SteelPath | None = None
    archon_places: ArchonPlaces | None = None


class WorldStatePoller:
    def __init__(
        self,
        fetcher: Fetcher,
        settings: WorldStateSettings,
        baro: BaroService,
        cycles: CycleService,
        names: ItemNameRepo,
        clock: Clock,
        *,
        alerts: AlertsService,
        rotations: RotationsService,
        export_names: ExportNameRepo | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._fetcher = fetcher
        self._settings = settings
        self._baro = baro
        self._cycles = cycles
        self._alerts = alerts
        self._rotations = rotations
        self._names = names
        self._export_names = export_names
        self._export = (
            None
            if export_names is None
            else ExportNames(fetcher, export_names, settings, clock, deadline=ITEMS_DEADLINE)
        )
        self._clock = clock
        self._sleep = sleep
        self._index: ItemNameIndex | None = None
        # After a failed refresh of a filled cache: no new attempt before this moment.
        self._items_retry_at: datetime | None = None
        self._last_summary: PollSummary | None = None
        self._last_visit: BaroVisit | None = None
        self._last_circuit: CircuitWeek | None = None

    @property
    def last_summary(self) -> PollSummary | None:
        """The latest poll's outcome; None before the first poll finishes."""
        return self._last_summary

    @property
    def last_visit(self) -> BaroVisit | None:
        """Baro's latest known visit, kept while later polls fail or list none."""
        return self._last_visit

    @property
    def last_circuit(self) -> CircuitWeek | None:
        """The Circuit's latest known week, kept likewise; None while rotations are off."""
        return self._last_circuit

    async def run(self) -> None:
        """Poll forever, sleeping `next_sleep_seconds()` between polls, until cancelled."""
        while True:
            delay = float(self._settings.interval_seconds)
            try:
                await self.poll_once()
                delay = self.next_sleep_seconds()
            except Exception as exc:
                log.error(
                    "world-state poll crashed error=%s; next poll in %ss",
                    type(exc).__name__,
                    delay,
                    exc_info=exc,
                )
            await self._sleep(delay)

    async def poll_once(self) -> PollSummary:
        official_errors: list[str] = []
        wfcd_errors: list[str] = []
        official, wfcd = await asyncio.gather(
            self._official(official_errors), self._wfcd_then_cycles(wfcd_errors)
        )
        if official.visit is not None:
            self._last_visit = official.visit
        if official.circuit is not None:
            self._last_circuit = official.circuit
        errors = official_errors + wfcd_errors
        due = await self._items_due(errors)
        items_refreshed = False
        if due == "first_fill":
            items_refreshed = await self._refresh_items(errors)
        if official.visit is not None:
            await self._feed_baro(official.visit, wfcd, errors)
        if due == "refresh":
            items_refreshed = await self._refresh_items(errors)
        await self._refresh_export(errors)
        await self._feed_alerts(official, wfcd, errors)
        await self._feed_rotations(official, wfcd, errors)
        summary = PollSummary(official.ok, wfcd.ok, items_refreshed, errors)
        self._last_summary = summary
        log.debug(
            "world-state poll official_ok=%s wfcd_ok=%s items_refreshed=%s errors=%d",
            official.ok,
            wfcd.ok,
            items_refreshed,
            len(errors),
        )
        return summary

    def next_sleep_seconds(self) -> float:
        """Until the next poll: the interval, or 5 s past the next cycle change if sooner."""
        interval = float(self._settings.interval_seconds)
        change_at = self._cycles.next_change_at()
        if change_at is None:
            return interval
        until = (change_at - self._clock.now()).total_seconds()
        return max(1.0, min(interval, until + self._settings.flip_refresh_delay_seconds))

    async def _official(self, errors: list[str]) -> _Official:
        body = await self._get(self._settings.official_url, OFFICIAL_DEADLINE)
        return self._read_official(body, errors)

    async def _wfcd_then_cycles(self, errors: list[str]) -> _Wfcd:
        body = await self._get(self._settings.wfcd_url, WFCD_DEADLINE)
        parsed = self._read_wfcd(body, errors)
        await self._feed_cycles(parsed.cycles, errors)
        return parsed

    async def _fetch_within(self, url: str, deadline: float) -> FetchResult:
        try:
            return await asyncio.wait_for(self._fetcher.fetch(url), deadline)
        except TimeoutError:
            raise TimeoutError(f"no answer within {deadline:g} s") from None

    async def _get(self, url: str, deadline: float) -> bytes | Exception:
        """The body, or the exception: one source failing never cancels the other's fetch."""
        try:
            result = await self._fetch_within(url, deadline)
        except Exception as exc:
            return exc
        return result.body or b""

    def _read_official(self, body: bytes | Exception, errors: list[str]) -> _Official:
        """Baro's part, the alerts and the Circuit are read separately, so each survives the
        others' errors."""
        parsed = _Official()
        if isinstance(body, Exception):
            self._failed(errors, "official", body)
            return parsed
        parsed.ok = True
        parsed.visit = self._part(parsed, errors, "official", lambda: parse_void_trader(body))
        if self._alerts.enabled:
            found = self._part(parsed, errors, "official alerts", lambda: parse_alerts(body))
            if found is not None:
                parsed.alerts = found.alerts
                parsed.whole = not found.skipped
                parsed.ok = parsed.ok and parsed.whole
                self._list_skipped(errors, found.skipped)
        if self._rotations.enabled:
            now = self._clock.now()
            parsed.circuit = self._part(
                parsed, errors, "official circuit", lambda: parse_circuit(body, now)
            )
            parsed.archon = self._part(
                parsed, errors, "official archon", lambda: parse_archon(body)
            )
        return parsed

    def _part[T](
        self, source: _Official | _Wfcd, errors: list[str], what: str, parse: Callable[[], T]
    ) -> T | None:
        """One part of a source, or None, its failure listed."""
        try:
            return parse()
        except Exception as exc:  # hostile bodies raise more than WorldStateParseError
            source.ok = False
            self._failed(errors, what, exc)
            return None

    def _list_skipped(self, errors: list[str], skipped: Sequence[str]) -> None:
        """The alerts that could not be read; a reason holds feed text."""
        for reason in skipped[:_SKIPPED_LISTED]:
            text = truncate(neutralise_mentions(" ".join(reason.split())), _SKIPPED_TEXT_LIMIT)
            self._failed(errors, "official alerts", WorldStateParseError(f"skipped {text}"))
        more = len(skipped) - _SKIPPED_LISTED
        if more > 0:
            exc = WorldStateParseError(f"and {more} more skipped")
            self._failed(errors, "official alerts", exc)

    def _read_wfcd(self, body: bytes | Exception, errors: list[str]) -> _Wfcd:
        """Every part is read separately, so each survives the others' errors."""
        parsed = _Wfcd()
        if isinstance(body, Exception):
            self._failed(errors, "wfcd", body)
            return parsed
        parsed.ok = True
        try:
            parsed.cycles, cycle_errors = parse_cycles(body, self._cycles.worlds)
            for text in cycle_errors:
                parsed.ok = False
                self._failed(errors, "wfcd cycles", WorldStateParseError(text))
        except Exception as exc:
            parsed.ok = False
            self._failed(errors, "wfcd cycles", exc)
        try:
            parsed.location = parse_baro_location(body)
            parsed.names = parse_inventory_names(body)
        except Exception as exc:
            parsed.ok = False
            parsed.location = None
            self._failed(errors, "wfcd baro", exc)
        if self._alerts.enabled:
            texts = self._part(parsed, errors, "wfcd alerts", lambda: parse_alert_texts(body))
            parsed.texts = texts
        if self._rotations.enabled:
            parsed.steel = self._part(
                parsed, errors, "wfcd steel path", lambda: parse_steel_path(body)
            )
            parsed.archon_places = self._part(
                parsed, errors, "wfcd archon", lambda: parse_archon_places(body)
            )
        return parsed

    async def _feed_cycles(
        self, snapshots: dict[str, CycleSnapshot] | None, errors: list[str]
    ) -> None:
        try:
            if snapshots is not None:
                await self._cycles.apply_snapshots(snapshots)
            await self._cycles.tick()
        except Exception as exc:
            self._failed(errors, "cycles", exc)

    async def _feed_baro(self, visit: BaroVisit, wfcd: _Wfcd, errors: list[str]) -> None:
        try:
            await self._baro.tick(visit, wfcd.location, wfcd.names, await self._name_index())
        except Exception as exc:
            self._failed(errors, "baro", exc)

    async def _feed_alerts(self, official: _Official, wfcd: _Wfcd, errors: list[str]) -> None:
        if not self._alerts.enabled:
            return
        try:
            await self._alerts.tick(
                official.alerts, wfcd.texts, await self._name_index(), whole=official.whole
            )
        except Exception as exc:
            self._failed(errors, "alerts", exc)

    async def _feed_rotations(self, official: _Official, wfcd: _Wfcd, errors: list[str]) -> None:
        if not self._rotations.enabled:
            return
        try:
            await self._rotations.tick(
                official.circuit,
                wfcd.steel,
                await self._name_index(),
                archon=official.archon,
                places=wfcd.archon_places,
            )
        except Exception as exc:
            self._failed(errors, "rotations", exc)

    async def _name_index(self) -> ItemNameIndex:
        if self._index is None:
            export = {} if self._export_names is None else await self._export_names.all()
            self._index = ItemNameIndex(await self._names.all(), export)
        return self._index

    async def _refresh_export(self, errors: list[str]) -> None:
        """The official export's names, checked every `export_check_minutes`, before the alerts
        and rotations are fed, so a name it brings serves them this very poll."""
        if self._export is None or not self._export.due():
            return
        try:
            if await self._export.refresh():
                self._index = None  # built again, with the new names
        except Exception as exc:
            self._failed(errors, "export names", exc)

    async def _items_due(self, errors: list[str]) -> ItemsDue | None:
        """Whether the item names should be fetched this poll, and if so, why."""
        try:
            fetched_at = await self._names.fetched_at()
        except Exception as exc:
            self._failed(errors, "items", exc)
            return None
        if fetched_at is None:
            return "first_fill"  # no backoff: every poll tries until the cache is filled
        now = self._clock.now()
        if self._items_retry_at is not None and now < self._items_retry_at:
            return None
        if now - fetched_at < timedelta(hours=self._settings.items_refresh_hours):
            return None
        return "refresh"

    async def _refresh_items(self, errors: list[str]) -> bool:
        """Fetch and cache the item names; True on success."""
        try:
            result = await self._fetch_within(self._settings.items_url, ITEMS_DEADLINE)
            names = parse_item_names(result.body or b"")
            if not names:
                # Never trade a working cache for an empty one.
                raise WorldStateParseError("item database lists no names")
            index = ItemNameIndex(names)
            await self._names.replace_all(names, self._clock.now())
        except Exception as exc:
            self._failed(errors, "items", exc)
            self._items_retry_at = self._clock.now() + ITEMS_RETRY_AFTER
            return False
        self._index = index
        self._items_retry_at = None
        log.info("item names refreshed count=%d", len(names))
        return True

    @staticmethod
    def _failed(errors: list[str], what: str, exc: Exception) -> None:
        """Log and record one failure. A source failing or overrunning is expected; anything else
        may be a bug, so its trace is kept."""
        expected = isinstance(exc, FetchError | WorldStateParseError | TimeoutError)
        text = f"{type(exc).__name__}: {exc}"[:_ERROR_TEXT_LIMIT]
        log.log(
            logging.WARNING if expected else logging.ERROR,
            "world-state %s failed error=%s",
            what,
            text,
            exc_info=None if expected else exc,
        )
        errors.append(f"{what}: {text}")
