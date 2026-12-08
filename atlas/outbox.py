"""Atlas's durable DM outbox: every alert is stored before it is sent, and never dropped.

Rows live in the "outbox" table of the store's own database file. One row per key, ever.
States: queued -> sending -> sent. A failed send goes back to queued with a growing delay;
there is no terminal failure state, because a dropped alert is the one thing Atlas must not
do. A crash mid-send, or a store error recording how a send went, leaves a row "sending";
settle_on_start looks for its text in the owner's DM history before anything is sent again
(Amir's reconcile). The client runs it at its start, and at the next tick after such a store
error. A send that failed may still have reached Discord, so before its retry the client looks
for its text in the same history (found_in) and sends it only if it is not there.

So a change is DMed once, as far as the DM history can show: a message beyond the history's
last HISTORY_LIMIT messages (discord_client) cannot be found, and its row is sent again.
"""

import logging
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from atlas.secrets import carries_secret_value
from atlas.store import EST, Store

log = logging.getLogger(__name__)

# Discord rejects a longer message, which would fail and retry forever.
DISCORD_LIMIT = 2000

WITHHELD = (
    "A message for {key} was withheld because it looked like it carried a secret value; "
    "check the log and the store."
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE, text TEXT NOT NULL,
    state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    next_try TEXT NOT NULL, message_id INTEGER, last_error_type TEXT,
    created_at TEXT NOT NULL, sent_at TEXT
);
"""
_COLUMNS = "id, key, text, state, attempts, next_try, message_id, last_error_type"
_PART = re.compile(r"(.*)#(\d+)")  # "<key>#<n>": part n of a split text


@dataclass(frozen=True)
class OutboxRow:
    id: int
    key: str
    text: str
    state: str
    attempts: int
    next_try: datetime
    message_id: int | None
    last_error_type: str | None


def _row(r: tuple) -> OutboxRow:
    return OutboxRow(*r[:5], datetime.fromisoformat(r[5]), r[6], r[7])


def _base(key: str) -> str:
    """The key a row belongs to: "<key>" for "<key>#<n>", else the key itself."""
    part = _PART.fullmatch(key)
    return part.group(1) if part else key


def split_text(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Parts of at most `limit` characters that rejoin to `text`, cut at line ends.
    A single line longer than the limit is cut at the limit; nothing is dropped."""
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            parts.append(current)
            current = ""
        current += line
    return [*parts, current] if current else parts


def _now() -> datetime:
    return datetime.now(EST)


class Outbox:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], datetime] = _now,
        label: str = "",
        *,
        backoff: tuple[timedelta, ...],
    ):
        """`label` starts every text sent: each part of a split one and the withheld notice
        too (the "[shadow] " label in shadow mode; empty otherwise). `backoff`: the waits after
        the 1st, 2nd, ... failed send of a row; every later failure waits the last one."""
        self._store = store
        self._clock = clock
        self.label = label
        self.backoff_steps = tuple(backoff)
        conn = store.connect()
        try:
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    def now(self) -> datetime:
        """The outbox's clock (Eastern)."""
        return self._clock()

    def backoff(self, attempts: int) -> timedelta:
        """The wait after the `attempts`-th failed send (1-based)."""
        return self.backoff_steps[min(attempts, len(self.backoff_steps)) - 1]

    def _stamp(self) -> str:
        at = self._clock()
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("the clock must be timezone-aware (America/New_York)")
        return at.astimezone(EST).isoformat()

    def queue(self, key: str, text: str, conn: sqlite3.Connection | None = None) -> bool:
        """Store a DM under `key`. False if the key was already used (any state, sent too).

        Text that carries a secret name next to a value is never stored: a fixed notice that
        names only the key goes in its place, and the key is logged. That still returns True.

        A text over DISCORD_LIMIT is stored as parts "<key>#1".."#n", sent in order, each
        starting with the label. The guard runs on the whole text first. Re-queueing the key is
        a no-op once "<key>#1" exists.

        With `conn` (a store record's `then`), the rows are written in that open transaction:
        they land with the change that asked for them, or not at all."""
        if carries_secret_value(text):
            log.error("outbox: the text for %s looked like it carried a secret; withheld", key)
            text = WITHHELD.format(key=key)
        stamp = self._stamp()
        body = text.removeprefix(self.label)
        parts = [self.label + part for part in split_text(body, DISCORD_LIMIT - len(self.label))]
        keyed = (
            [(key, self.label + body)]
            if len(parts) <= 1
            else [(f"{key}#{n}", part) for n, part in enumerate(parts, 1)]
        )
        rows = [(k, t, stamp, stamp) for k, t in keyed]
        if conn is not None:
            return self._insert(conn, key, rows)
        own = self._store.connect()
        try:
            with own:
                own.execute("BEGIN IMMEDIATE")
                return self._insert(own, key, rows)
        finally:
            own.close()

    @staticmethod
    def _insert(conn: sqlite3.Connection, key: str, rows: list[tuple]) -> bool:
        if conn.execute("SELECT 1 FROM outbox WHERE key IN (?, ?)", (key, f"{key}#1")).fetchone():
            return False
        conn.executemany(
            "INSERT INTO outbox (key, text, state, next_try, created_at) "
            "VALUES (?, ?, 'queued', ?, ?)",
            rows,
        )
        return True

    def claim_next(self) -> OutboxRow | None:
        """Move the oldest queued row that is due to "sending" and return it, else None.

        A part of a split text waits while an earlier part of it is unsent (being sent, or
        waiting for its retry), so the parts go out in order."""
        now = datetime.fromisoformat(self._stamp())
        conn = self._store.connect()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    f"SELECT {_COLUMNS} FROM outbox WHERE state IN ('queued', 'sending') "
                    "ORDER BY id"
                ).fetchall()
                held: set[str] = set()  # keys with an earlier part still unsent
                for row in map(_row, rows):
                    base = _base(row.key)
                    if base in held:
                        continue
                    if row.state == "queued" and row.next_try <= now:
                        conn.execute("UPDATE outbox SET state='sending' WHERE id=?", (row.id,))
                        return replace(row, state="sending")
                    held.add(base)
                return None
        finally:
            conn.close()

    def sent(self, row: OutboxRow, message_id: int) -> None:
        self._update(
            "UPDATE outbox SET state='sent', message_id=?, sent_at=? WHERE id=?",
            (message_id, self._stamp(), row.id),
        )

    def failed(self, row: OutboxRow, error: BaseException) -> None:
        """Re-queue after a failed send. Only the error's type name is kept, never its text."""
        attempts = row.attempts + 1
        retry = (datetime.fromisoformat(self._stamp()) + self.backoff(attempts)).isoformat()
        self._update(
            "UPDATE outbox SET state='queued', attempts=?, next_try=?, last_error_type=? "
            "WHERE id=?",
            (attempts, retry, type(error).__name__, row.id),
        )

    def settle_on_start(self, history: Iterable[tuple[int, str]]) -> None:
        """Settle rows a crash left "sending". `history` is (message id, text) of the last
        messages Atlas wrote to the owner. A row whose exact text is there is sent with that
        message's id; any other goes back to queued, due now."""
        by_text: dict[str, list[int]] = {}
        for mid, text in sorted(history):
            by_text.setdefault(text, []).append(mid)  # oldest first; pop() takes the newest
        stamp = self._stamp()
        conn = self._store.connect()
        try:
            with conn:
                # A message another row already owns is not evidence for this one, and each
                # message settles at most one row.
                owned = {
                    mid
                    for (mid,) in conn.execute(
                        "SELECT message_id FROM outbox WHERE state='sent' AND message_id NOT NULL"
                    )
                }
                for text, ids in by_text.items():
                    by_text[text] = [mid for mid in ids if mid not in owned]
                pending = conn.execute(
                    "SELECT id, key, text FROM outbox WHERE state='sending' ORDER BY id"
                ).fetchall()
                for rid, key, text in pending:
                    if by_text.get(text):
                        conn.execute(
                            "UPDATE outbox SET state='sent', message_id=?, sent_at=? WHERE id=?",
                            (by_text[text].pop(), stamp, rid),
                        )
                        log.info("outbox: %s was found in the DMs after a cut-off send", key)
                    else:
                        conn.execute(
                            "UPDATE outbox SET state='queued', next_try=? WHERE id=?",
                            (stamp, rid),
                        )
                        log.info("outbox: %s was not in the DMs; queued again", key)
        finally:
            conn.close()

    def found_in(self, row: OutboxRow, history: Iterable[tuple[int, str]]) -> int | None:
        """The id of the newest message in `history` ((message id, text) of the last messages
        Atlas wrote to the owner) whose text is the row's and that no sent row owns: an earlier
        send of this row that Discord took though it answered with an error. None if there is
        none (beyond the history read, a message cannot be found)."""
        conn = self._store.connect()
        try:
            owned = {
                mid
                for (mid,) in conn.execute(
                    "SELECT message_id FROM outbox WHERE state='sent' AND message_id NOT NULL"
                )
            }
        finally:
            conn.close()
        ids = [mid for mid, text in history if text == row.text and mid not in owned]
        return max(ids, default=None)

    def used(self, key: str, conn: sqlite3.Connection | None = None) -> bool:
        """Whether `key` was queued already, whole or in parts (any state). With `conn`, as
        that transaction sees it."""
        return self._exists("SELECT 1 FROM outbox WHERE key IN (?, ?)", (key, f"{key}#1"), conn)

    def used_prefix(self, prefix: str, conn: sqlite3.Connection | None = None) -> bool:
        """Whether any key starting with `prefix` was queued (any state)."""
        return self._exists(
            "SELECT 1 FROM outbox WHERE substr(key, 1, ?) = ? LIMIT 1", (len(prefix), prefix), conn
        )

    def _exists(self, sql: str, args: tuple, conn: sqlite3.Connection | None = None) -> bool:
        if conn is not None:
            return conn.execute(sql, args).fetchone() is not None
        own = self._store.connect()
        try:
            return own.execute(sql, args).fetchone() is not None
        finally:
            own.close()

    def get(self, key: str) -> OutboxRow | None:
        conn = self._store.connect()
        try:
            raw = conn.execute(f"SELECT {_COLUMNS} FROM outbox WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
        return None if raw is None else _row(raw)

    def _update(self, sql: str, args: tuple) -> None:
        conn = self._store.connect()
        try:
            with conn:
                conn.execute(sql, args)
        finally:
            conn.close()
