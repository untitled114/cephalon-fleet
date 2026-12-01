"""Axiom's database door: one PostgreSQL database, a schema to each connection.

execute_query reads on a cached read-only connection. A write (Axiom's own tables only), and a read
that a write depends on, opens a connection of its own. The login comes from the environment.
"""

import contextlib
import logging
import os
import threading

import psycopg2
import psycopg2.extensions

log = logging.getLogger("axiom.db")

# One consolidated database, every schema in it (the login comes from the environment).
# Each logical name maps to a search_path schema.
_SCHEMA_MAP = {
    "players": "players",
    "games": "games",
    "team": "teams",
    "intel": "intelligence",
    "axiom": "axiom",
}


def add_schema(db_name: str, schema: str) -> None:
    """One more logical name, for an optional component that reads a schema of its own."""
    _SCHEMA_MAP[db_name] = schema


_CONNECT_TIMEOUT = 5  # seconds
_QUERY_TIMEOUT = 10_000  # milliseconds (statement_timeout)

# Thread-safe connection cache
_connections: dict[str, psycopg2.extensions.connection] = {}
_lock = threading.Lock()


def get_connection(db_name: str) -> psycopg2.extensions.connection:
    """Get a cached read-only connection to the specified database.

    Args:
        db_name: One of 'players', 'games', 'team', 'intel', 'axiom'.

    Returns:
        A psycopg2 connection set to read-only mode.

    Raises:
        ValueError: If db_name is not recognized.
        ConnectionError: If the database is unreachable.
    """
    if db_name not in _SCHEMA_MAP:
        raise ValueError(f"Unknown database: {db_name!r}. Valid: {list(_SCHEMA_MAP)}")

    with _lock:
        conn = _connections.get(db_name)

        # Check if existing connection is still alive
        if conn is not None:
            try:
                conn.cursor().execute("SELECT 1")
                return conn
            except Exception:
                # Connection is dead, remove it
                with contextlib.suppress(Exception):
                    conn.close()
                _connections.pop(db_name, None)

        # Create new connection
        conn = _create_connection(db_name)
        _connections[db_name] = conn
        return conn


_LOGIN = ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER")


def _connect(db_name: str, options: str):
    """A psycopg2 connection to the consolidated database, logged in from the environment.

    A missing login setting fails like a refused connection: the database is never guessed.
    """
    if missing := [name for name in _LOGIN if not os.environ.get(name)]:
        raise psycopg2.OperationalError(f"not set: {', '.join(missing)}")
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ.get("DB_PASSWORD", ""),
        connect_timeout=_CONNECT_TIMEOUT,
        options=f"{options} -c search_path={_SCHEMA_MAP[db_name]},public",
    )


def _create_connection(db_name: str) -> psycopg2.extensions.connection:
    """A new read-only connection, on Eastern time, with a statement timeout."""
    try:
        conn = _connect(
            db_name, f"-c statement_timeout={_QUERY_TIMEOUT} -c timezone=America/New_York"
        )
    except psycopg2.Error as e:
        raise ConnectionError(f"Cannot connect to {db_name}: {e}") from e
    conn.set_session(readonly=True, autocommit=True)
    log.info(f"Connected to {db_name} (schema={_SCHEMA_MAP[db_name]}) [read-only]")
    return conn


class QueryError(Exception):
    """A query could not run. Callers decide what the reader sees; it is never an empty result."""

    def __init__(self, db_name: str, error: BaseException):
        self.db_name = db_name
        self.schema = _SCHEMA_MAP.get(db_name, db_name)
        self.error_class = type(error).__name__
        super().__init__(f"{db_name}: {self.error_class}: {error}")


def execute_query(db_name: str, query: str, params: tuple | None = None) -> list[dict]:
    """Run a read-only query with %s parameters and return its rows as dicts.

    Raises QueryError when the database can't be reached or the query fails.
    """
    conn = None
    try:
        conn = get_connection(db_name)
        with conn.cursor() as cur:
            cur.execute(query, params)
            if cur.description is None:
                return []
            columns = [desc[0] for desc in cur.description]
            return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
    except ConnectionError as e:
        log.warning(f"DB connection error ({db_name}): {e}")
        raise QueryError(db_name, e.__cause__ or e) from e
    except Exception as e:
        log.warning(f"Query error ({db_name}): {e}")
        # Evict the broken connection (another thread may have replaced it already)
        with _lock:
            if _connections.get(db_name) is conn:
                _connections.pop(db_name, None)
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        raise QueryError(db_name, e) from e


def write_connection(db_name: str):
    """A write connection of its own (Axiom's own tables only), in Eastern time, autocommit.

    Raises psycopg2 errors: a caller that must not go on without the write (a card's claim)
    stops there."""
    conn = _connect(db_name, "-c timezone=America/New_York")
    conn.autocommit = True
    return conn


def execute_write(db_name: str, query: str, params: tuple | None = None) -> int:
    """Run a write (Axiom's own tables only) on its own connection; rows affected, 0 on error."""
    try:
        with contextlib.closing(write_connection(db_name)) as conn, conn.cursor() as cur:
            cur.execute(query, params)
            return cur.rowcount
    except psycopg2.Error as e:
        log.warning(f"Write error ({db_name}): {e}")
        return 0
