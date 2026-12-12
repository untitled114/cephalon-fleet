"""Repositories over the SQLite schema. Parameterized SQL only."""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast, get_args

import aiosqlite

from amir.clock import Clock, SystemClock
from amir.news.model import NewsItem
from amir.publishing.gate import ChannelKey
from amir.storage.db import Database, from_db_time, to_db_time

PreviewAction = Literal["send", "edit"]
OutboxStatus = Literal["pending", "sending", "sent", "previewed", "failed"]

# Per channel: while gated every cycle flip is a preview, and those must never push out the
# news and Baro previews the owner has to approve.
MAX_PREVIEWS = 500


class PreviewRepo:
    """What Amir would have posted while publishing is disabled; keeps the newest 500 rows of
    each channel."""

    def __init__(self, db: Database, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    async def add(self, channel: str, action: PreviewAction, payload: dict[str, Any]) -> None:
        payload_json = json.dumps(payload, ensure_ascii=False)
        created_at = to_db_time(self._clock.now())
        async with self._db.transaction() as conn:
            await conn.execute(
                "INSERT INTO previews (created_at, channel, action, payload_json)"
                " VALUES (?, ?, ?, ?)",
                (created_at, str(channel), action, payload_json),
            )
            await conn.execute(
                "DELETE FROM previews WHERE channel = ? AND id NOT IN"
                " (SELECT id FROM previews WHERE channel = ? ORDER BY id DESC LIMIT ?)",
                (str(channel), str(channel), MAX_PREVIEWS),
            )

    async def count(self) -> int:
        async with self._db.conn.execute("SELECT COUNT(*) FROM previews") as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def recent(self, limit: int) -> list[dict[str, Any]]:
        """Newest first: id, created_at (aware UTC), channel, action, payload (decoded)."""
        async with self._db.conn.execute(
            "SELECT id, created_at, channel, action, payload_json FROM previews"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "id": row["id"],
                "created_at": from_db_time(row["created_at"]),
                "channel": row["channel"],
                "action": row["action"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]


_SELECT_OUTBOX = (
    "SELECT id, kind, dedup_key, channel, payload_json, status, attempts, next_attempt_at,"
    " message_id, last_error, created_at, updated_at FROM outbox"
)


@dataclass(frozen=True)
class OutboxRow:
    """One outbox row; `payload` is the decoded {"cards", "text", "role_ping_id"} dict."""

    id: int
    kind: str
    dedup_key: str
    channel: ChannelKey
    payload: dict[str, Any]
    status: OutboxStatus
    attempts: int
    next_attempt_at: datetime | None
    message_id: int | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


def _outbox_row(row: aiosqlite.Row) -> OutboxRow:
    return OutboxRow(
        id=row["id"],
        kind=row["kind"],
        dedup_key=row["dedup_key"],
        channel=ChannelKey(row["channel"]),
        payload=json.loads(row["payload_json"]),
        status=row["status"],
        attempts=row["attempts"],
        next_attempt_at=from_db_time(row["next_attempt_at"]),
        message_id=row["message_id"],
        last_error=row["last_error"],
        created_at=cast(datetime, from_db_time(row["created_at"])),
        updated_at=cast(datetime, from_db_time(row["updated_at"])),
    )


class OutboxRepo:
    """Durable queue of channel posts, one row per dedup key.

    Lifecycle: pending -> sending -> sent | previewed | failed, or back to pending for a retry;
    while publishing is off, pending -> previewed directly. Every write is its own short
    transaction (joining the caller's, if one is open), so none spans a Discord call.
    """

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    @property
    def db(self) -> Database:
        """The database, so a caller can wrap several repos' writes in one transaction."""
        return self._db

    async def enqueue(
        self, kind: str, dedup_key: str, channel: ChannelKey, payload: dict[str, Any]
    ) -> bool:
        """Queue a post. Returns False, changing nothing, when `dedup_key` already exists."""
        channel_key = ChannelKey(channel)
        if channel_key is ChannelKey.VOICE_LOG:
            raise ValueError("voice-log lines are never written to SQLite")
        payload_json = json.dumps(payload, ensure_ascii=False)
        now = self._now()
        return await self._write(
            "INSERT INTO outbox (kind, dedup_key, channel, payload_json, status, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?) ON CONFLICT (dedup_key) DO NOTHING",
            (kind, dedup_key, channel_key.value, payload_json, now, now),
        )

    async def due(self, now: datetime, limit: int = 20) -> list[OutboxRow]:
        """Pending rows whose next attempt is not in the future, oldest first."""
        # to_db_time always writes UTC isoformat ("...+00:00"), so text order is time order.
        return await self._select(
            _SELECT_OUTBOX + " WHERE status = 'pending'"
            " AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id LIMIT ?",
            (to_db_time(now), limit),
        )

    async def get_by_key(self, key: str) -> OutboxRow | None:
        rows = await self._select(_SELECT_OUTBOX + " WHERE dedup_key = ?", (key,))
        return rows[0] if rows else None

    async def starting_with(self, prefix: str) -> list[OutboxRow]:
        """Every row whose dedup key starts with `prefix` (taken literally), oldest first."""
        return await self._select(
            _SELECT_OUTBOX + " WHERE substr(dedup_key, 1, length(?)) = ? ORDER BY id",
            (prefix, prefix),
        )

    async def pending(self, kind: str) -> list[OutboxRow]:
        """Every pending row of one kind, due or backing off, oldest first."""
        return await self._select(
            _SELECT_OUTBOX + " WHERE status = 'pending' AND kind = ? ORDER BY id", (kind,)
        )

    async def counts_by_status(self) -> dict[OutboxStatus, int]:
        """How many rows are in each status: every status, zeros included, in lifecycle order."""
        async with self._db.conn.execute(
            "SELECT status, COUNT(*) FROM outbox GROUP BY status"
        ) as cur:
            rows = await cur.fetchall()
        counts: dict[OutboxStatus, int] = dict.fromkeys(get_args(OutboxStatus), 0)
        counts.update({row[0]: int(row[1]) for row in rows})
        return counts

    async def inflight(self) -> list[OutboxRow]:
        """Rows left 'sending', e.g. by a crash during the Discord call."""
        return await self._select(_SELECT_OUTBOX + " WHERE status = 'sending' ORDER BY id", ())

    async def mark_sending(self, row_id: int) -> bool:
        """Claim a pending row and count the attempt. False if it is no longer pending."""
        return await self._write(
            "UPDATE outbox SET status = 'sending', attempts = attempts + 1, updated_at = ?"
            " WHERE id = ? AND status = 'pending'",
            (self._now(), row_id),
        )

    async def claim_previewed(self, row_id: int) -> bool:
        """Publishing off: settle a pending row as previewed in one write, counting the attempt.

        Made before the preview is recorded, so the row never sits in 'sending' where a restart
        with publishing on could replay it. False if the row is no longer pending.
        """
        return await self._write(
            "UPDATE outbox SET status = 'previewed', attempts = attempts + 1, updated_at = ?"
            " WHERE id = ? AND status = 'pending'",
            (self._now(), row_id),
        )

    async def mark_sent(self, row_id: int, message_id: int | None) -> None:
        await self._write(
            "UPDATE outbox SET status = 'sent', message_id = ?, updated_at = ? WHERE id = ?",
            (message_id, self._now(), row_id),
        )

    async def mark_previewed(self, row_id: int) -> None:
        await self._write(
            "UPDATE outbox SET status = 'previewed', updated_at = ? WHERE id = ?",
            (self._now(), row_id),
        )

    async def mark_retry(self, row_id: int, error: str, next_at: datetime) -> None:
        await self._write(
            "UPDATE outbox SET status = 'pending', last_error = ?, next_attempt_at = ?,"
            " updated_at = ? WHERE id = ?",
            (error, to_db_time(next_at), self._now(), row_id),
        )

    async def mark_failed(self, row_id: int, error: str) -> None:
        await self._write(
            "UPDATE outbox SET status = 'failed', last_error = ?, updated_at = ? WHERE id = ?",
            (error, self._now(), row_id),
        )

    async def settle_found(self, row_id: int, message_id: int) -> bool:
        """A failed row whose post turned out to be in the channel after all: it is sent. Its
        time stays that of its last attempt, by when the post must have landed. False, changing
        nothing, if the row is not failed."""
        return await self._write(
            "UPDATE outbox SET status = 'sent', message_id = ? WHERE id = ? AND status = 'failed'",
            (message_id, row_id),
        )

    async def replace_payload(self, row_id: int, payload: dict[str, Any]) -> None:
        """Keep what a post shows since it was edited, in place of what was sent."""
        await self._write(
            "UPDATE outbox SET payload_json = ? WHERE id = ?",
            (json.dumps(payload, ensure_ascii=False), row_id),
        )

    async def fail_pending(self, keys: Iterable[str], error: str) -> int:
        """Settle the still pending rows among `keys` as failed; returns how many there were."""
        async with self._db.transaction():
            settled = [
                await self._write(
                    "UPDATE outbox SET status = 'failed', last_error = ?, updated_at = ?"
                    " WHERE dedup_key = ? AND status = 'pending'",
                    (error, self._now(), key),
                )
                for key in keys
            ]
        return sum(settled)

    async def statuses(self, kind: str) -> list[tuple[str, OutboxStatus]]:
        """(dedup key, status) of every row of one kind, oldest first."""
        async with self._db.conn.execute(
            "SELECT dedup_key, status FROM outbox WHERE kind = ? ORDER BY id", (kind,)
        ) as cur:
            rows = await cur.fetchall()
        return [(row["dedup_key"], row["status"]) for row in rows]

    async def fail_all_pending(self, kind: str, error: str) -> int:
        """Settle every pending row of one kind as failed; returns how many there were."""
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                "UPDATE outbox SET status = 'failed', last_error = ?, updated_at = ?"
                " WHERE kind = ? AND status = 'pending'",
                (error, self._now(), kind),
            )
            return cur.rowcount

    def _now(self) -> str:
        return to_db_time(self._clock.now())

    async def _select(self, sql: str, params: tuple[Any, ...]) -> list[OutboxRow]:
        async with self._db.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [_outbox_row(row) for row in rows]

    async def _write(self, sql: str, params: tuple[Any, ...]) -> bool:
        """One statement in its own short transaction; True if it changed exactly one row."""
        async with self._db.transaction() as conn:
            cur = await conn.execute(sql, params)
            return cur.rowcount == 1


@dataclass(frozen=True)
class SourceState:
    """Polling state of one news source; the defaults describe a source never polled."""

    source_id: str
    etag: str | None = None
    last_modified: str | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    baseline_done: bool = False


class SourceStateRepo:
    """Per-source conditional-request validators, poll outcome and baseline flag.

    Each write is an upsert in its own short transaction, joining the caller's if one is open.
    """

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    async def get(self, source_id: str) -> SourceState:
        async with self._db.conn.execute(
            "SELECT etag, last_modified, last_attempt_at, last_success_at, last_error,"
            " baseline_done FROM source_state WHERE source_id = ?",
            (source_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return SourceState(source_id)
        return SourceState(
            source_id=source_id,
            etag=row["etag"],
            last_modified=row["last_modified"],
            last_attempt_at=from_db_time(row["last_attempt_at"]),
            last_success_at=from_db_time(row["last_success_at"]),
            last_error=row["last_error"],
            baseline_done=bool(row["baseline_done"]),
        )

    async def record_attempt(self, source_id: str) -> None:
        await self._write(
            "INSERT INTO source_state (source_id, last_attempt_at) VALUES (?, ?)"
            " ON CONFLICT (source_id) DO UPDATE SET last_attempt_at = excluded.last_attempt_at",
            (source_id, self._now()),
        )

    async def record_success(
        self, source_id: str, etag: str | None, last_modified: str | None
    ) -> None:
        """Store the validators to send next time and clear any recorded error."""
        await self._write(
            "INSERT INTO source_state (source_id, etag, last_modified, last_success_at,"
            " last_error) VALUES (?, ?, ?, ?, NULL) ON CONFLICT (source_id) DO UPDATE SET"
            " etag = excluded.etag, last_modified = excluded.last_modified,"
            " last_success_at = excluded.last_success_at, last_error = NULL",
            (source_id, etag, last_modified, self._now()),
        )

    async def record_error(self, source_id: str, msg: str) -> None:
        await self._write(
            "INSERT INTO source_state (source_id, last_error) VALUES (?, ?)"
            " ON CONFLICT (source_id) DO UPDATE SET last_error = excluded.last_error",
            (source_id, msg),
        )

    async def mark_baseline_done(self, source_id: str) -> None:
        await self._write(
            "INSERT INTO source_state (source_id, baseline_done) VALUES (?, 1)"
            " ON CONFLICT (source_id) DO UPDATE SET baseline_done = 1",
            (source_id,),
        )

    def _now(self) -> str:
        return to_db_time(self._clock.now())

    async def _write(self, sql: str, params: tuple[Any, ...]) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(sql, params)


NewsItemStatus = Literal["baseline", "filtered", "queued"]


class NewsItemRepo:
    """Every news item ever seen, per source: the durable dedup record."""

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    @property
    def db(self) -> Database:
        """The database, so a caller can wrap several repos' writes in one transaction."""
        return self._db

    async def exists(self, source_id: str, external_id: str) -> bool:
        return await self._any(
            "SELECT 1 FROM news_items WHERE source_id = ? AND external_id = ? LIMIT 1",
            (source_id, external_id),
        )

    async def titles_queued_since(self, since: datetime, *, other_than: str) -> list[str]:
        """Titles of items queued for posting by sources other than `other_than` since `since`."""
        async with self._db.conn.execute(
            "SELECT title FROM news_items WHERE status = 'queued' AND source_id != ?"
            " AND first_seen_at >= ? AND title IS NOT NULL",
            (other_than, to_db_time(since)),
        ) as cur:
            return [row[0] for row in await cur.fetchall()]

    async def url_seen(self, canonical_url: str) -> bool:
        """True if any source already has an item at this URL. An empty URL is never seen."""
        if not canonical_url:
            return False
        return await self._any(
            "SELECT 1 FROM news_items WHERE canonical_url = ? LIMIT 1", (canonical_url,)
        )

    async def add(self, item: NewsItem, status: NewsItemStatus) -> None:
        published_at = None if item.published_at is None else to_db_time(item.published_at)
        async with self._db.transaction() as conn:
            await conn.execute(
                "INSERT INTO news_items (source_id, external_id, canonical_url, title,"
                " published_at, first_seen_at, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item.source_id,
                    item.external_id,
                    item.canonical_url or None,
                    item.title,
                    published_at,
                    to_db_time(self._clock.now()),
                    status,
                ),
            )

    async def _any(self, sql: str, params: tuple[Any, ...]) -> bool:
        async with self._db.conn.execute(sql, params) as cur:
            return await cur.fetchone() is not None


class BaroVisitRepo:
    """Per-visit flags, keyed by the visit's activation; today, whether late stock was posted."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        """The database, so a caller can wrap several repos' writes in one transaction."""
        return self._db

    async def stock_posted(self, activation: datetime) -> bool:
        async with self._db.conn.execute(
            "SELECT stock_posted FROM baro_visits WHERE activation = ?",
            (to_db_time(activation),),
        ) as cur:
            row = await cur.fetchone()
        return bool(row and row["stock_posted"])

    async def mark_stock_posted(self, activation: datetime) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                "INSERT INTO baro_visits (activation, stock_posted) VALUES (?, 1)"
                " ON CONFLICT (activation) DO UPDATE SET stock_posted = 1",
                (to_db_time(activation),),
            )


_SELECT_ALERT_SET = (
    "SELECT key, tag, activation, expiry, shown_json, alert_ids, first_message_id,"
    " call_message_id, listed, call_done, ended_done, edit_due, first_over, held FROM alert_sets"
)


@dataclass(frozen=True)
class StoredAlertSet:
    """One alert set: `shown` is the text its posts show, `listed` whether the latest readable
    poll had it, `first_message_id` and `call_message_id` its first post and its last call once
    they are known to be sent, `edit_due` whether the first was made before the set grew,
    `first_over` whether nothing is left to do about it after the end. `alert_ids` and `shown`'s
    gifts go in step. A `held` set is never posted.

    The JSON is decoded when it is read, so one damaged row never hides the others."""

    key: str
    tag: str | None
    activation: datetime
    expiry: datetime
    shown_json: str
    alert_ids_json: str
    first_message_id: int | None
    call_message_id: int | None
    listed: bool
    call_done: bool
    ended_done: bool
    edit_due: bool
    first_over: bool
    held: bool = False

    @property
    def shown(self) -> dict[str, Any]:
        return json.loads(self.shown_json)

    @property
    def alert_ids(self) -> tuple[str, ...]:
        return tuple(json.loads(self.alert_ids_json))


def _alert_set(row: aiosqlite.Row) -> StoredAlertSet:
    return StoredAlertSet(
        key=row["key"],
        tag=row["tag"],
        activation=cast(datetime, from_db_time(row["activation"])),
        expiry=cast(datetime, from_db_time(row["expiry"])),
        shown_json=row["shown_json"],
        alert_ids_json=row["alert_ids"],
        first_message_id=row["first_message_id"],
        call_message_id=row["call_message_id"],
        listed=bool(row["listed"]),
        call_done=bool(row["call_done"]),
        ended_done=bool(row["ended_done"]),
        edit_due=bool(row["edit_due"]),
        first_over=bool(row["first_over"]),
        held=bool(row["held"]),
    )


class AlertSetRepo:
    """Alert sets that were posted or held, kept because an ended alert leaves the feed. Rows are
    never deleted, so a restart never takes a set that was posted for a new one."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        """The database, so a caller can wrap several repos' writes in one transaction."""
        return self._db

    async def get(self, key: str) -> StoredAlertSet | None:
        rows = await self._select(" WHERE key = ?", (key,))
        return rows[0] if rows else None

    async def open(self) -> list[StoredAlertSet]:
        """Sets whose end has not been dealt with, oldest first."""
        return await self._select(" WHERE ended_done = 0 ORDER BY activation, key", ())

    async def sharing(self, activation: datetime, expiry: datetime) -> list[StoredAlertSet]:
        """Sets that start at `activation` or end at `expiry`, oldest first."""
        return await self._select(
            " WHERE activation = ? OR expiry = ? ORDER BY activation, key",
            (to_db_time(activation), to_db_time(expiry)),
        )

    async def add(
        self,
        *,
        key: str,
        tag: str | None,
        activation: datetime,
        expiry: datetime,
        shown: Mapping[str, Any],
        alert_ids: Iterable[str],
        call_done: bool,
        held: bool = False,
        seen_at: datetime | None = None,
    ) -> None:
        """Store a set that is posted or, if `held`, is not: nothing is left to do about it."""
        await self._write(
            "INSERT INTO alert_sets (key, tag, activation, expiry, shown_json, alert_ids,"
            " call_done, ended_done, held, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                tag,
                to_db_time(activation),
                to_db_time(expiry),
                json.dumps(shown, ensure_ascii=False),
                json.dumps(list(alert_ids)),
                int(call_done),
                int(held),
                int(held),
                None if seen_at is None else to_db_time(seen_at),
            ),
        )

    async def posted_after(self, tag: str | None, when: datetime) -> list[StoredAlertSet]:
        """The sets of a tag (None: the untagged ones) that were met after `when`, and not held."""
        return await self._select(
            " WHERE tag IS ? AND held = 0 AND seen_at > ? ORDER BY activation, key",
            (tag, to_db_time(when)),
        )

    async def held_since(self, when: datetime) -> int:
        """How many sets were held at `when` or later."""
        return await self._count("held = 1 AND seen_at >= ?", (to_db_time(when),))

    async def set_listed(self, key: str, listed: bool) -> None:
        await self._write("UPDATE alert_sets SET listed = ? WHERE key = ?", (int(listed), key))

    async def mark_call_done(self, key: str) -> None:
        await self._write("UPDATE alert_sets SET call_done = 1 WHERE key = ?", (key,))

    async def grow(self, key: str, *, shown: Mapping[str, Any], alert_ids: Iterable[str]) -> None:
        """Store a set's new list, which its first post does not show yet."""
        await self._write(
            "UPDATE alert_sets SET shown_json = ?, alert_ids = ?, edit_due = 1 WHERE key = ?",
            (json.dumps(shown, ensure_ascii=False), json.dumps(list(alert_ids)), key),
        )

    async def mark_edited(self, key: str) -> None:
        """The first post shows the whole list, or never will."""
        await self._write("UPDATE alert_sets SET edit_due = 0 WHERE key = ?", (key,))

    async def mark_first_over(self, key: str) -> None:
        """The first post says that the set is over, or never will."""
        await self._write("UPDATE alert_sets SET first_over = 1 WHERE key = ?", (key,))

    async def mark_ended(self, key: str) -> None:
        """The set's end has been dealt with."""
        await self._write("UPDATE alert_sets SET ended_done = 1 WHERE key = ?", (key,))

    async def save_first_message(self, key: str, message_id: int) -> None:
        await self._write(
            "UPDATE alert_sets SET first_message_id = ? WHERE key = ?", (message_id, key)
        )

    async def save_call_message(self, key: str, message_id: int) -> None:
        await self._write(
            "UPDATE alert_sets SET call_message_id = ? WHERE key = ?", (message_id, key)
        )

    async def _count(self, where: str, params: tuple[Any, ...]) -> int:
        async with self._db.conn.execute(
            f"SELECT COUNT(*) FROM alert_sets WHERE {where}", params
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def _select(self, where: str, params: tuple[Any, ...]) -> list[StoredAlertSet]:
        async with self._db.conn.execute(_SELECT_ALERT_SET + where, params) as cur:
            rows = await cur.fetchall()
        return [_alert_set(row) for row in rows]

    async def _write(self, sql: str, params: tuple[Any, ...]) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(sql, params)


@dataclass(frozen=True)
class StoredRotationPost:
    """One week's rotations post: `message_id` once it is known to be sent, `complete` once it
    shows Teshin's part or never will. `week` is when the week began, in epoch seconds."""

    week: str
    expiry: datetime
    message_id: int | None
    complete: bool


class RotationPostRepo:
    """The weeks that were posted. Rows are never deleted, so a restart never takes a week that
    was posted for a new one."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        """The database, so a caller can wrap several repos' writes in one transaction."""
        return self._db

    async def get(self, week: str) -> StoredRotationPost | None:
        posts = await self._select(" WHERE week = ?", week)
        return posts[0] if posts else None

    async def live(self, now: datetime) -> list[StoredRotationPost]:
        """Weeks that have not ended, oldest first."""
        return await self._select(" WHERE expiry > ? ORDER BY expiry, week", to_db_time(now))

    async def add(self, *, week: str, expiry: datetime, complete: bool) -> None:
        await self._write(
            "INSERT INTO rotation_posts (week, expiry, complete) VALUES (?, ?, ?)",
            (week, to_db_time(expiry), int(complete)),
        )

    async def save_message(self, week: str, message_id: int) -> None:
        await self._write(
            "UPDATE rotation_posts SET message_id = ? WHERE week = ?", (message_id, week)
        )

    async def mark_complete(self, week: str) -> None:
        await self._write("UPDATE rotation_posts SET complete = 1 WHERE week = ?", (week,))

    async def _select(self, where: str, param: str) -> list[StoredRotationPost]:
        async with self._db.conn.execute(
            "SELECT week, expiry, message_id, complete FROM rotation_posts" + where, (param,)
        ) as cur:
            rows = await cur.fetchall()
        return [
            StoredRotationPost(
                week=row["week"],
                expiry=cast(datetime, from_db_time(row["expiry"])),
                message_id=row["message_id"],
                complete=bool(row["complete"]),
            )
            for row in rows
        ]

    async def _write(self, sql: str, params: tuple[Any, ...]) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(sql, params)


class CycleCardRepo:
    """Per world: the living card's message id and the state and expiry it last showed."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, world: str) -> tuple[int | None, str | None, datetime | None]:
        """(message_id, last_state, last_expiry); all None for a world never shown."""
        async with self._db.conn.execute(
            "SELECT message_id, last_state, last_expiry FROM cycle_cards WHERE world = ?",
            (world,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None, None, None
        return row["message_id"], row["last_state"], from_db_time(row["last_expiry"])

    async def save(self, world: str, message_id: int, state: str, expiry: datetime) -> None:
        """A card was posted: remember its message id with what it shows."""
        await self._write(
            "INSERT INTO cycle_cards (world, message_id, last_state, last_expiry)"
            " VALUES (?, ?, ?, ?) ON CONFLICT (world) DO UPDATE SET"
            " message_id = excluded.message_id, last_state = excluded.last_state,"
            " last_expiry = excluded.last_expiry",
            (world, message_id, state, to_db_time(expiry)),
        )

    async def save_state(self, world: str, state: str, expiry: datetime) -> None:
        """Record what the card shows (or would show), keeping any stored message id."""
        await self._write(
            "INSERT INTO cycle_cards (world, last_state, last_expiry) VALUES (?, ?, ?)"
            " ON CONFLICT (world) DO UPDATE SET last_state = excluded.last_state,"
            " last_expiry = excluded.last_expiry",
            (world, state, to_db_time(expiry)),
        )

    async def _write(self, sql: str, params: tuple[Any, ...]) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(sql, params)


ITEM_NAMES_FETCHED_AT_KEY = "item_names_fetched_at"


class ItemNameRepo:
    """WFCD's item database (uniqueName -> name), cached so Baro's stock resolves while WFCD is
    down. The time of the last successful fetch is kept in `kv`."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def replace_all(self, names: Mapping[str, str], fetched_at: datetime) -> None:
        """Swap in a fresh copy of the database, all or nothing."""
        stamp = to_db_time(fetched_at)
        async with self._db.transaction() as conn:
            await conn.execute("DELETE FROM item_names")
            await conn.executemany(
                "INSERT INTO item_names (unique_name, name) VALUES (?, ?)", list(names.items())
            )
            await conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (ITEM_NAMES_FETCHED_AT_KEY, stamp),
            )

    async def all(self) -> dict[str, str]:
        async with self._db.conn.execute("SELECT unique_name, name FROM item_names") as cur:
            rows = await cur.fetchall()
        return {row["unique_name"]: row["name"] for row in rows}

    async def fetched_at(self) -> datetime | None:
        """When the cached names were fetched; None if they never were."""
        async with self._db.conn.execute(
            "SELECT value FROM kv WHERE key = ?", (ITEM_NAMES_FETCHED_AT_KEY,)
        ) as cur:
            row = await cur.fetchone()
        return from_db_time(row["value"]) if row else None


EXPORT_INDEX_KEY = "export_names_index"


class ExportNameRepo:
    """The official export's names, with the hash of the index they came from."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def replace_all(self, names: Mapping[str, str], index_hash: str) -> None:
        """Swap in the names of a new export, all or nothing."""
        async with self._db.transaction() as conn:
            await conn.execute("DELETE FROM export_names")
            await conn.executemany(
                "INSERT INTO export_names (unique_name, name) VALUES (?, ?)", list(names.items())
            )
            await conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (EXPORT_INDEX_KEY, index_hash),
            )

    async def all(self) -> dict[str, str]:
        async with self._db.conn.execute("SELECT unique_name, name FROM export_names") as cur:
            rows = await cur.fetchall()
        return {row["unique_name"]: row["name"] for row in rows}

    async def index_hash(self) -> str | None:
        """The hash of the index the stored names came from; None if there are none."""
        async with self._db.conn.execute(
            "SELECT value FROM kv WHERE key = ?", (EXPORT_INDEX_KEY,)
        ) as cur:
            row = await cur.fetchone()
        return row["value"] if row else None


VOICE_HOLD_KEY = "voice_hold"
VoiceHoldReason = Literal["kicked", "moved"]


@dataclass(frozen=True)
class VoiceHold:
    """A moderator kicked Amir out of voice or dragged him elsewhere, so he stays out until an
    admin brings him back. When and how, nothing else: never who."""

    since: datetime
    reason: VoiceHoldReason


class VoiceHoldRepo:
    """The voice hold, kept in `kv` so it survives restarts: the time it was set (ISO-8601 UTC)
    and the reason, as JSON. It holds no member data."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self) -> VoiceHold | None:
        async with self._db.conn.execute(
            "SELECT value FROM kv WHERE key = ?", (VOICE_HOLD_KEY,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        data = json.loads(row["value"])
        return VoiceHold(cast(datetime, from_db_time(data["since"])), data["reason"])

    async def save(self, hold: VoiceHold) -> None:
        """Keep `hold`, replacing any earlier one."""
        value = json.dumps({"since": to_db_time(hold.since), "reason": hold.reason})
        async with self._db.transaction() as conn:
            await conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (VOICE_HOLD_KEY, value),
            )

    async def clear(self) -> bool:
        """Lift the hold. True if there was one."""
        async with self._db.transaction() as conn:
            cur = await conn.execute("DELETE FROM kv WHERE key = ?", (VOICE_HOLD_KEY,))
            return cur.rowcount == 1
