"""Real weeks of the Circuit and of Teshin's list, and the pieces around them, shared by the
rotations tests (plain functions and classes are imported from here)."""

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from amir.baro.names import ItemNameIndex
from amir.config.settings import RotationsSettings
from amir.publishing.cards import Card
from amir.publishing.gate import ChannelKey, GatedWriter, TransientPublishError
from amir.publishing.outbox import OutboxWorker
from amir.rotations.service import RotationsService
from amir.storage.db import Database
from amir.storage.repos import OutboxRepo, OutboxRow, PreviewRepo, RotationPostRepo
from amir.worldstate.official import CircuitWeek, parse_circuit
from amir.worldstate.wfcd import SteelPath, parse_item_names, parse_steel_path

from ..fake_channel import FakeChannel

CAPTURED = Path(__file__).parent.parent / "fixtures" / "captured"
ARCHIVED = "2026-11-30/wfcd_rotations_archived.json"

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
SECOND = timedelta(seconds=1)
DAY = timedelta(days=1)

START = datetime(2026, 11, 30, tzinfo=UTC)  # Sunday 19:00 in New York, in winter
END = datetime(2026, 12, 7, tzinfo=UTC)
WEEK = "1795996800"
KEY = f"rotations:{WEEK}"
RETRY = f"{KEY}:retry1"
OCT_START = datetime(2026, 10, 26, tzinfo=UTC)  # Sunday 20:00 in New York, in summer
OCT_KEY = "rotations:1792972800"
BEFORE_START = datetime(2026, 10, 19, tzinfo=UTC)  # the week before that one
BEFORE_KEY = "rotations:1792368000"

TITLE = "This week's rotations"
TOO_LATE = "too late to send: its week had ended or was about to"
OFF = "not sent: the weekly rotations are switched off or have no channel"
DOWN = TransientPublishError("503 Service Unavailable")


def read(name: str) -> bytes:
    return (CAPTURED / name).read_bytes()


def _circuit(name: str, now: datetime) -> CircuitWeek:
    week = parse_circuit(read(name), now)
    assert week is not None
    return week


def _steel(name: str) -> SteelPath:
    steel = parse_steel_path(read(name))
    assert steel is not None
    return steel


# This week, as both feeds had it on 2026-11-30.
CIRCUIT = _circuit("2026-11-30/circuit_2026-11-30.json", START)
STEEL = _steel("2026-11-30/wfcd_steelpath_2026-11-30.json")
# Two weeks in a row, as both feeds had them on 2026-10-24 and 2026-10-26.
OCT_CIRCUIT = _circuit("2026-10-26/official_worldstate.json", OCT_START)
OCT_STEEL = _steel("2026-10-26/wfcd_pc.json")
BEFORE_CIRCUIT = _circuit("2026-10-24/official_worldstate_baro_present.json", BEFORE_START)
BEFORE_STEEL = _steel("2026-10-24/wfcd_pc_baro_present.json")


def archived() -> list[dict[str, Any]]:
    """Five archived copies of the community feed, 2023 to 2025."""
    return json.loads(read(ARCHIVED))["copies"]


@pytest.fixture(scope="session")
def index() -> ItemNameIndex:
    """The whole item list, as it was on 2026-10-24."""
    return ItemNameIndex(parse_item_names(read("2026-10-24/wfcd_items_names.json")))


@dataclass
class Rig:
    db: Database
    clock: Any
    index: ItemNameIndex
    enabled: bool = True
    has_channel: bool = True
    # Descendia's lines are left out here: these tests are about the post's other parts
    # (tests/rotations/test_archon.py shows them).
    settings: RotationsSettings = field(
        default_factory=lambda: RotationsSettings(enabled=True, descendia=[])
    )
    channel: FakeChannel = field(default_factory=lambda: FakeChannel(ChannelKey.ROTATIONS))
    report: Any = None  # what the wiki page says about Acrithis, as read last

    def __post_init__(self) -> None:
        self.previews = PreviewRepo(self.db, self.clock)
        writer = GatedWriter(self.channel, self.previews, enabled=self.enabled)
        self.outbox = OutboxRepo(self.db, self.clock)
        self.posts = RotationPostRepo(self.db)
        self.worker = OutboxWorker(self.outbox, writer, self.clock)
        self.service = RotationsService(
            self.outbox,
            self.posts,
            writer,
            self.settings,
            self.clock,
            has_channel=self.has_channel,
            acrithis=self._read_again,
        )

    def _read_again(self) -> Any:
        """The report as a reader that has just found the page unchanged gives it."""
        return self.report and replace(self.report, read=self.clock.now())

    def at(self, when: datetime) -> "Rig":
        """Move the frozen clock to `when` (never back)."""
        ahead = (when - self.clock.now()).total_seconds()
        assert ahead >= 0
        self.clock.advance(ahead)
        return self

    async def tick(self, circuit: CircuitWeek | None, steel: SteelPath | None) -> None:
        """One poll. The outbox has not had its turn yet: the process may still stop."""
        await self.service.tick(circuit, steel, self.index)

    async def poll(self, circuit: CircuitWeek | None, steel: SteelPath | None) -> None:
        """One poll, after which the outbox drains, as it does every few seconds."""
        await self.tick(circuit, steel)
        await self.worker.drain_once()

    async def poll_until(
        self, until: datetime, circuit: CircuitWeek | None, steel: SteelPath | None
    ) -> None:
        """Poll every five minutes, the outbox draining every thirty seconds."""
        while self.clock.now() < until:
            await self.poll(circuit, steel)
            for _ in range(9):
                self.clock.advance(30)
                await self.worker.drain_once()
            self.clock.advance(30)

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

    async def stored(self, week: str = WEEK):
        return await self.posts.get(week)

    async def previewed_edits(self) -> list[tuple[int, Card]]:
        """(message id, card) of every edit recorded as a preview, newest first."""
        return [
            (row["payload"]["message_id"], Card.from_dict(card))
            for row in await self.previews.recent(50)
            if row["action"] == "edit"
            for card in row["payload"]["cards"]
        ]

    def posts_out(self) -> list[tuple[str, datetime | None]]:
        """(title, timestamp) of every message sent, as it was sent."""
        return [
            (card.title, card.timestamp) for _, cards in self.channel.messages for card in cards
        ]


@pytest.fixture
def rig(db, make_clock, index):
    """A rig whose clock starts at `start`."""

    def build(start: datetime, **kwargs: Any) -> Rig:
        return Rig(db, make_clock(start), index, **kwargs)

    return build


def has_teshin(card: Card) -> bool:
    return any("Steel Essence" in f.value for f in card.fields)
