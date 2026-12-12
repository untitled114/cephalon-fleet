"""Real alerts and the pieces around them, shared by the alert tests (plain functions and
classes are imported from here)."""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from amir.alerts.service import AlertsService
from amir.baro.names import ItemNameIndex
from amir.config.settings import AlertsSettings
from amir.publishing.cards import Card
from amir.publishing.gate import GatedWriter, TransientPublishError
from amir.publishing.outbox import OutboxWorker
from amir.storage.db import Database
from amir.storage.repos import AlertSetRepo, OutboxRepo, OutboxRow, PreviewRepo
from amir.worldstate.official import OfficialAlert, parse_alerts
from amir.worldstate.wfcd import parse_alert_texts, parse_item_names

from ..fake_channel import FakeChannel

CAPTURED = Path(__file__).parent.parent / "fixtures" / "captured" / "2026-11-30"
TODAY = "official_alerts_today.json"
NYX = "official_alerts_2024-12-12_nyx.json"
DAGATH = "official_alerts_2026-01-14_dagath.json"
UNTAGGED = "official_alerts_2025-01_untagged.json"
EVENTS = "official_alerts_with_events.json"
HISTORY = "official_alerts_reward_types.json"
EVENT_TAGS = {"JadeShadows", "RoadToTauEvent", "WaterFight"}

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
SECOND = timedelta(seconds=1)
POLL = timedelta(minutes=5)

NYX_SET = "LotusGift:1734051600:1734670740"
NYX_START = datetime(2024, 12, 13, 1, 0, tzinfo=UTC)
NYX_END = datetime(2024, 12, 20, 4, 59, tzinfo=UTC)
NYX_FIRST, NYX_CALL = f"alert:{NYX_SET}:first", f"alert:{NYX_SET}:call"
NYX_RETRY, NYX_RECALL = f"alert:{NYX_SET}:retry1", f"alert:{NYX_SET}:callretry1"

LONG_SET = "LotusGift:1794855600:1796065200"  # today's, 14 days, ends 2026-11-30 19:00 UTC
SHORT_SET = "LotusGift:1795809600:1796068800"  # today's, exactly 72 h, ends 20:00 UTC
LONG_END = datetime(2026, 11, 30, 19, 0, tzinfo=UTC)
SHORT_END = datetime(2026, 11, 30, 20, 0, tzinfo=UTC)

TOO_LATE = "too late to send: its set had ended or was about to"
OFF = "not sent: gift alerts are switched off"
TITLE, CALL_TITLE = "From the Lotus", "Last call from the Lotus"
ENDED_TITLE = "From the Lotus, now ended"
CALL_ENDED_TITLE = "Last call from the Lotus, now ended"
DOWN = TransientPublishError("503 Service Unavailable")


def alerts_in(name: str) -> tuple[OfficialAlert, ...]:
    alerts, skipped = parse_alerts((CAPTURED / name).read_bytes())
    assert skipped == ()
    return alerts


@pytest.fixture(scope="session")
def index() -> ItemNameIndex:
    return ItemNameIndex(parse_item_names((CAPTURED / "items_alert_names.json").read_bytes()))


@pytest.fixture(scope="session")
def texts():
    """The community feed's texts for today's four alerts."""
    return parse_alert_texts((CAPTURED / "wfcd_alerts_today.json").read_bytes())


@dataclass
class Rig:
    db: Database
    clock: Any
    enabled: bool = True
    settings: AlertsSettings = field(default_factory=lambda: AlertsSettings(enabled=True))
    channel: FakeChannel = field(default_factory=FakeChannel)

    def __post_init__(self) -> None:
        self.previews = PreviewRepo(self.db, self.clock)
        writer = GatedWriter(self.channel, self.previews, enabled=self.enabled)
        self.outbox = OutboxRepo(self.db, self.clock)
        self.sets = AlertSetRepo(self.db)
        self.worker = OutboxWorker(self.outbox, writer, self.clock)
        self.service = AlertsService(self.outbox, self.sets, writer, self.settings, self.clock)

    def at(self, when: datetime) -> "Rig":
        """Move the frozen clock to `when` (never back)."""
        ahead = (when - self.clock.now()).total_seconds()
        assert ahead >= 0
        self.clock.advance(ahead)
        return self

    async def tick(
        self, feed: Any, index: ItemNameIndex, texts: Any = None, *, whole: bool = True
    ) -> None:
        """One poll: the feed as a fixture, as alerts (() for none), or unreadable (None). The
        community feed's texts: none given, it could not be read. The outbox has not had its
        turn yet: the process may still stop in between."""
        alerts = alerts_in(feed) if isinstance(feed, str) else feed
        await self.service.tick(alerts, texts, index, whole=whole)

    async def poll(
        self, feed: Any, index: ItemNameIndex, texts: Any = None, *, whole: bool = True
    ) -> None:
        """One poll, after which the outbox drains, as it does every few seconds."""
        await self.tick(feed, index, texts, whole=whole)
        await self.worker.drain_once()

    async def restart(self, **changes: Any) -> "Rig":
        """A new process on the same database and channel, up to its first poll: what was in
        flight is reconciled, startup() runs, and the outbox drains before any poll ends."""
        new = replace(self, **changes)
        await new.worker.reconcile_inflight()
        await new.service.startup()
        await new.worker.drain_once()
        return new

    async def until_failed(self, key: str) -> None:
        """Let the outbox try a row until it gives up (about an hour), with no poll meanwhile."""
        while (await self.row(key)).status != "failed":
            self.clock.advance(30)
            await self.worker.drain_once()

    async def keys(self) -> list[str]:
        async with self.db.conn.execute("SELECT dedup_key FROM outbox ORDER BY id") as cur:
            return [row[0] for row in await cur.fetchall()]

    async def row(self, key: str) -> OutboxRow:
        row = await self.outbox.get_by_key(key)
        assert row is not None, key
        return row

    async def card(self, key: str) -> Card:
        (card,) = (await self.row(key)).payload["cards"]
        return Card.from_dict(card)


@pytest.fixture
def rig(db, make_clock):
    """A rig whose clock starts at `start`."""

    def build(start: datetime, **kwargs: Any) -> Rig:
        return Rig(db, make_clock(start), **kwargs)

    return build


async def poll_until(r: Rig, feed: Any, until: datetime, index: ItemNameIndex) -> None:
    """Poll every five minutes, the outbox draining every thirty seconds."""
    while r.clock.now() < until:
        await r.poll(feed, index)
        for _ in range(9):
            r.clock.advance(30)
            await r.worker.drain_once()
        r.clock.advance(30)


async def damage(r: Rig, key: str, value: str, column: str = "shown_json") -> None:
    async with r.db.transaction() as conn:
        await conn.execute(f"UPDATE alert_sets SET {column} = ? WHERE key = ?", (value, key))
