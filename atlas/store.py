"""Atlas's own SQLite store (WAL). One transaction per public call; record() lets its caller
write in that same transaction (the DM a change asks for, in the outbox beside it)."""

import hashlib
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from atlas.findings import Finding, Kind, Observation, Urgency

EST = ZoneInfo("America/New_York")
UTC = timezone.utc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_name TEXT NOT NULL, key TEXT NOT NULL,
    kind TEXT NOT NULL, urgency TEXT NOT NULL, owner TEXT NOT NULL,
    title TEXT NOT NULL, evidence TEXT NOT NULL, evidence_hash TEXT NOT NULL,
    affects TEXT NOT NULL, first_check TEXT NOT NULL,
    status TEXT NOT NULL, accepted_reason TEXT,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, recovered_at TEXT
);
CREATE INDEX IF NOT EXISTS findings_by_check ON findings (check_name, key, status);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_name TEXT NOT NULL, key TEXT NOT NULL, at TEXT NOT NULL, ok INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS observations_by_check ON observations (check_name, at);
CREATE INDEX IF NOT EXISTS observations_by_key ON observations (check_name, key, id);
CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_name TEXT NOT NULL, key TEXT NOT NULL, at TEXT NOT NULL, value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS readings_by_key ON readings (check_name, key, at);
CREATE INDEX IF NOT EXISTS observations_by_at ON observations (at);
CREATE INDEX IF NOT EXISTS readings_by_at ON readings (at);
"""
# The daily prune of one table. The text bound (`at < ?`) is what the index on `at` serves;
# julianday decides, as instants (see Store.prune).
PRUNE = "DELETE FROM {table} WHERE at < ? AND julianday(at) < julianday(?)"

_COLUMNS = (
    "id, check_name, key, kind, urgency, owner, title, evidence, evidence_hash, affects, "
    "first_check, status, accepted_reason, first_seen, last_seen, recovered_at"
)


def _iso(at: datetime, name: str = "at") -> str:
    _aware(at, name)
    return at.astimezone(EST).isoformat()


def _aware(at: datetime, name: str) -> None:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware (America/New_York), got a naive datetime")


def _parse(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text).astimezone(EST)


def _finding(row: tuple) -> Finding:
    fid, check, key, kind, urgency, owner, title, evidence, ehash, affects, first_check = row[:11]
    return Finding(
        check=check,
        key=key,
        ok=False,
        kind=Kind(kind),
        urgency=Urgency(urgency),
        owner=owner,  # a label as it was written: one taken off the watch list still loads
        title=title,
        evidence=evidence,
        affects=affects,
        first_check=first_check,
        id=fid,
        first_seen=_parse(row[13]),
        last_seen=_parse(row[14]),
        status=row[11],
        accepted_reason=row[12],
        evidence_hash=ehash,
        recovered_at=_parse(row[15]),
    )


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        conn = self.connect()
        try:
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    def connect(self) -> sqlite3.Connection:
        """A new connection to the store's file, in WAL mode. The caller closes it."""
        conn = sqlite3.connect(self.path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def record(
        self,
        obs: Observation,
        at: datetime,
        recover: bool = True,
        then: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> str:
        """Fold one observation in; returns opened, still_open, recovered, reopened, held or
        none. An ok with `recover` false is kept as a reading only: an open or accepted finding
        stays as it is ("held"; the runner's recovery hold has not passed yet).

        `then(conn, change)` runs inside the same transaction before it commits, on the same
        connection (it sees the change): what it writes lands with the change or, if it
        raises, neither does."""
        _aware(at, "at")
        conn = self.connect()
        try:
            with conn:
                change = self._fold_in(conn, obs, _iso(at), recover)
                if then is not None:
                    then(conn, change)
                return change
        finally:
            conn.close()

    @staticmethod
    def _fold_in(conn: sqlite3.Connection, obs: Observation, stamp: str, recover: bool) -> str:
        ehash = hashlib.sha256((obs.fingerprint or obs.evidence).encode()).hexdigest()
        conn.execute(
            "INSERT INTO observations (check_name, key, at, ok) VALUES (?, ?, ?, ?)",
            (obs.check, obs.key, stamp, int(obs.ok)),
        )
        cur = conn.execute(
            "SELECT id, status, evidence_hash FROM findings WHERE check_name=? AND key=? "
            "AND status IN ('open', 'accepted') ORDER BY id DESC LIMIT 1",
            (obs.check, obs.key),
        ).fetchone()
        if obs.ok:
            if cur is None:
                return "none"
            if not recover:
                return "held"
            conn.execute(
                "UPDATE findings SET status='recovered', last_seen=?, recovered_at=? WHERE id=?",
                (stamp, stamp, cur[0]),
            )
            # An accepted finding shows in no alert or digest: it recovers silently.
            return "none" if cur[1] == "accepted" else "recovered"
        if cur is None:
            conn.execute(
                "INSERT INTO findings (check_name, key, kind, urgency, owner, title, "
                "evidence, evidence_hash, affects, first_check, status, first_seen, "
                "last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                (
                    obs.check,
                    obs.key,
                    obs.kind.value,
                    obs.urgency.value,
                    obs.owner,
                    obs.title,
                    obs.evidence,
                    ehash,
                    obs.affects,
                    obs.first_check,
                    stamp,
                    stamp,
                ),
            )
            return "opened"
        fid, status, old_hash = cur
        if status == "accepted" and old_hash == ehash:
            conn.execute("UPDATE findings SET last_seen=? WHERE id=?", (stamp, fid))
            return "none"
        conn.execute(
            "UPDATE findings SET last_seen=?, title=?, evidence=?, evidence_hash=?, "
            "kind=?, urgency=?, owner=?, affects=?, first_check=?, status='open', "
            "accepted_reason=NULL WHERE id=?",
            (
                stamp,
                obs.title,
                obs.evidence,
                ehash,
                obs.kind.value,
                obs.urgency.value,
                obs.owner,
                obs.affects,
                obs.first_check,
                fid,
            ),
        )
        return "reopened" if status == "accepted" else "still_open"

    def open_findings(self) -> list[Finding]:
        """Findings with status open (accepted ones are not listed), oldest first."""
        return self._select("WHERE status='open' ORDER BY id", ())

    def tracked_findings(self) -> list[Finding]:
        """Open and accepted findings: everything still unrecovered, oldest first."""
        return self._select("WHERE status IN ('open', 'accepted') ORDER BY id", ())

    def findings_since(self, since: datetime) -> list[Finding]:
        """Open and recovered findings first seen at or after `since`, oldest first. Accepted
        ones are not listed, nor ones that recovered while accepted (they keep their reason):
        they show in no digest."""
        _aware(since, "since")
        found = self._select(
            "WHERE status IN ('open', 'recovered') AND accepted_reason IS NULL ORDER BY id", ()
        )
        return [f for f in found if f.first_seen.astimezone(UTC) >= since.astimezone(UTC)]

    def latest(self, check: str, key: str) -> tuple[datetime, bool] | None:
        """The last observation recorded for this check and key: (when, ok), or None."""
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT at, ok FROM observations WHERE check_name=? AND key=? "
                "ORDER BY id DESC LIMIT 1",
                (check, key),
            ).fetchone()
        finally:
            conn.close()
        return None if row is None else (_parse(row[0]), bool(row[1]))

    def get(self, finding_id: int) -> Finding | None:
        rows = self._select("WHERE id=?", (finding_id,))
        return rows[0] if rows else None

    def find(self, check: str, key: str, conn: sqlite3.Connection | None = None) -> Finding | None:
        """The latest finding for this check and key, whatever its status. With `conn` (a
        record's `then`), as that transaction sees it."""
        rows = self._select(
            "WHERE check_name=? AND key=? ORDER BY id DESC LIMIT 1", (check, key), conn
        )
        return rows[0] if rows else None

    def history(
        self, check: str, since: datetime, key: str | None = None
    ) -> list[tuple[datetime, bool]]:
        """Every observation of `check` (of one `key` when given) at or after `since`, oldest
        first."""
        _aware(since, "since")
        sql, args = "SELECT at, ok FROM observations WHERE check_name=?", [check]
        if key is not None:
            sql, args = sql + " AND key=?", args + [key]
        conn = self.connect()
        try:
            rows = conn.execute(sql + " ORDER BY id", args).fetchall()
        finally:
            conn.close()
        out = [(_parse(at), bool(ok)) for at, ok in rows]
        return sorted((t, ok) for t, ok in out if t >= since)

    def keys(self, check: str) -> list[str]:
        """Every key `check` has ever observed, sorted."""
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT key FROM observations WHERE check_name=? ORDER BY key", (check,)
            ).fetchall()
        finally:
            conn.close()
        return [r[0] for r in rows]

    def add_reading(self, check: str, key: str, at: datetime, value: float) -> None:
        """Keep one measured number (for example bytes used on a mount) for the weekly trends."""
        stamp = _iso(at)
        conn = self.connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO readings (check_name, key, at, value) VALUES (?, ?, ?, ?)",
                    (check, key, stamp, value),
                )
        finally:
            conn.close()

    def reading_keys(self, check: str) -> list[str]:
        """Every key `check` has kept a reading for, sorted."""
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT key FROM readings WHERE check_name=? ORDER BY key", (check,)
            ).fetchall()
        finally:
            conn.close()
        return [r[0] for r in rows]

    def readings(self, check: str, key: str, since: datetime) -> list[tuple[datetime, float]]:
        """The readings of one key at or after `since`, oldest first."""
        _aware(since, "since")
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT at, value FROM readings WHERE check_name=? AND key=?", (check, key)
            ).fetchall()
        finally:
            conn.close()
        out = [(_parse(at), value) for at, value in rows]
        return sorted((t, v) for t, v in out if t >= since)

    def prune(self, before: datetime) -> tuple[int, int]:
        """Delete the observations and readings taken before `before`; returns how many of
        each went. Findings and the outbox (the outbox's own table) are never touched.

        Times are compared as instants (julianday reads each stored offset). The text
        comparison beside it narrows the rows looked at through the index on `at`: on the night
        the clocks go back it can leave a row of that hour for the next day's prune, never take
        a newer one."""
        stamp = _iso(before, "before")
        conn = self.connect()
        try:
            with conn:
                counts = tuple(
                    conn.execute(PRUNE.format(table=table), (stamp, stamp)).rowcount
                    for table in ("observations", "readings")
                )
        finally:
            conn.close()
        return counts

    def accept(self, finding_id: int, reason: str, at: datetime) -> None:
        """Mark an open finding accepted: it goes quiet until its condition changes (the
        observation's fingerprint, or its evidence when it has none).

        Raises KeyError for an unknown id and ValueError if the finding is not open
        (already accepted, or recovered), so a caller never reports an acceptance that
        did not happen. The write lock is taken before the status is read, so no recovery can
        land between the two."""
        stamp = _iso(at, "at")
        conn = self.connect()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status FROM findings WHERE id=?", (finding_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(finding_id)
                if row[0] != "open":
                    raise ValueError(f"finding {finding_id} is {row[0]}, not open")
                conn.execute(
                    "UPDATE findings SET status='accepted', accepted_reason=?, last_seen=? "
                    "WHERE id=?",
                    (reason, stamp, finding_id),
                )
        finally:
            conn.close()

    def _select(
        self, where: str, args: tuple, conn: sqlite3.Connection | None = None
    ) -> list[Finding]:
        sql = f"SELECT {_COLUMNS} FROM findings {where}"
        if conn is not None:
            return [_finding(r) for r in conn.execute(sql, args).fetchall()]
        own = self.connect()
        try:
            rows = own.execute(sql, args).fetchall()
        finally:
            own.close()
        return [_finding(r) for r in rows]
