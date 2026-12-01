"""Replay real captures at Axiom's boundaries: the database and HTTP.

A capture holds queries sent to the database through a read-only login, with the rows they got
back, and HTTP responses. Tests replay them. A query or URL that was never captured raises, so a
test can never pass on data that isn't there.
"""

import base64
import datetime as dt
import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any


class UnrecordedQuery(AssertionError):
    """A query the capture never saw."""


class UnrecordedRequest(AssertionError):
    """An HTTP request the capture never saw."""


class UnrecordedMoment(AssertionError):
    """A replay was asked at a moment no capture is about; it never answers from another one."""


class AmbiguousAnswer(AssertionError):
    """Captures about one moment answered one request differently: replay one alone."""


_TAGS = {
    "date": (dt.date, dt.date.fromisoformat),
    "datetime": (dt.datetime, dt.datetime.fromisoformat),
    "time": (dt.time, dt.time.fromisoformat),
    "decimal": (Decimal, Decimal),
    "uuid": (uuid.UUID, uuid.UUID),
}


def encode(value: Any) -> Any:
    """JSON-safe form of a value psycopg2 can return; tagged so decode() restores the exact type."""
    if isinstance(value, dt.datetime):
        return {"__t": "datetime", "v": value.isoformat()}
    if isinstance(value, dt.date):
        return {"__t": "date", "v": value.isoformat()}
    if isinstance(value, dt.time):
        return {"__t": "time", "v": value.isoformat()}
    if isinstance(value, dt.timedelta):
        return {"__t": "timedelta", "v": value.total_seconds()}
    if isinstance(value, Decimal):
        return {"__t": "decimal", "v": str(value)}
    if isinstance(value, uuid.UUID):
        return {"__t": "uuid", "v": str(value)}
    if isinstance(value, (bytes, memoryview)):
        return {"__t": "bytes", "v": base64.b64encode(bytes(value)).decode()}
    if isinstance(value, tuple):
        return {"__t": "tuple", "v": [encode(v) for v in value]}
    if isinstance(value, list):
        return [encode(v) for v in value]
    if isinstance(value, dict):
        return {k: encode(v) for k, v in value.items()}
    return value


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(v) for v in value]
    if isinstance(value, dict):
        tag = value.get("__t")
        if tag is None:
            return {k: decode(v) for k, v in value.items()}
        if tag == "tuple":
            return tuple(decode(v) for v in value["v"])
        if tag == "timedelta":
            return dt.timedelta(seconds=value["v"])
        if tag == "bytes":
            return base64.b64decode(value["v"])
        return _TAGS[tag][1](value["v"])
    return value


def query_key(db_name: str, query: str, params: Any) -> str:
    """Whitespace in SQL never changes a query's meaning, so it never changes its key."""
    return json.dumps([db_name, " ".join(query.split()), encode(params)], sort_keys=True)


def _load(source: Path) -> list[dict]:
    """Every capture in a fixture folder, or the one capture a file holds."""
    source = Path(source)
    paths = [source] if source.is_file() else sorted(source.glob("*.json"))
    return [json.loads(p.read_text()) for p in paths]


# QUERY MIGRATIONS: (recorded query text -> the code's current query text), whitespace aside. Since
# the recordings, the code's SQL changed in ways that change no answer (each table names its schema,
# the one its connection key resolves to). Every query_migrations.json below here holds exact pairs,
# and only those recorded queries are migrated; any other mismatch is UnrecordedQuery.
def _migrations() -> dict[str, str]:
    pairs: dict[str, str] = {}
    for path in sorted(Path(__file__).parent.rglob("query_migrations.json")):
        for old, new in json.loads(path.read_text()).items():
            if pairs.setdefault(old, new) != new:
                raise ValueError(f"two migrations of one recorded query: {old[:80]}")
    return pairs


QUERY_MIGRATIONS = _migrations()


def current_query(recorded: str) -> str:
    """A recorded query's text as the code sends it today (see QUERY_MIGRATIONS)."""
    return QUERY_MIGRATIONS.get(" ".join(recorded.split()), recorded)


def recorded_writes(capture: dict) -> list[dict]:
    """A capture's recorded writes under the query text the code sends today."""
    return [{**w, "query": current_query(w["query"])} for w in capture.get("writes", [])]


class Answers:
    """What each recorded request got back, by the moment its capture is about.

    The same query can answer differently at different moments (an injury report updates), so a
    replay answers only from the captures about the moment the clock is set to. At a moment no
    capture is about it raises UnrecordedMoment; when captures about one moment answered
    differently (read at different times), it raises AmbiguousAnswer: replay the one capture alone.
    """

    def __init__(self):
        self._by_key: dict[str, list[tuple[str, Any]]] = {}

    def add(self, key: str, at: str, answer: Any) -> None:
        self._by_key.setdefault(key, []).append((at, answer))

    def get(self, key: str) -> Any:
        answers = self._by_key.get(key)
        if not answers:
            return None
        now = dt.datetime.now(dt.timezone.utc)
        here = [a for at, a in answers if dt.datetime.fromisoformat(at) == now]
        if not here:
            raise UnrecordedMoment(key, now.isoformat())
        if any(answer != here[0] for answer in here[1:]):
            raise AmbiguousAnswer(key, now.isoformat())
        return here[0]


class ReplayDB:
    """Stands in for axiom_core.db: answers only the queries a capture recorded. A query of an
    `absent` relation fails as a database without it would fail it."""

    absent: tuple[str, ...] = ()

    def __init__(self, source: Path):
        self._rows = Answers()
        for capture in _load(source):
            for q in capture.get("queries", []):
                recorded = " ".join(q["query"].split())
                query = QUERY_MIGRATIONS.get(recorded, q["query"])
                key = query_key(q["db"], query, decode(q["params"]))
                self._rows.add(key, capture["eastern_now"], q["rows"])
        self.writes: list[tuple[str, str, Any]] = []

    def execute_query(self, db_name: str, query: str, params: Any = None) -> list[dict]:
        rows = self._rows.get(query_key(db_name, query, params))
        for relation in self.absent:
            if rows is None and relation in query:
                import psycopg2.errors

                from axiom_core import db

                raise db.QueryError(db_name, psycopg2.errors.UndefinedTable(relation))
        if rows is None:
            raise UnrecordedQuery(db_name, " ".join(query.split()), params)
        return [{k: decode(v) for k, v in row.items()} for row in rows]

    def execute_write(self, db_name: str, query: str, params: Any = None) -> int:
        self.writes.append((db_name, query, params))
        return 1


class _Response:
    def __init__(self, status: int, body: str):
        self.status_code = status
        self.text = body

    def json(self) -> Any:
        return json.loads(self.text)


class ReplayHTTP:
    """Stands in for requests.get: answers only the URLs a capture recorded."""

    def __init__(self, source: Path):
        self._responses = Answers()
        for capture in _load(source):
            for r in capture.get("http", []):
                self._responses.add(self.key(r["url"], r.get("params")), capture["eastern_now"], r)

    @staticmethod
    def key(url: str, params: Any) -> str:
        return json.dumps([url, params or {}], sort_keys=True)

    def get(self, url: str, params: Any = None, **_: Any) -> _Response:
        recorded = self._responses.get(self.key(url, params))
        if recorded is None:
            raise UnrecordedRequest(url, params)
        return _Response(recorded["status"], recorded["body"])
