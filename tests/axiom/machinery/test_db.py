"""Axiom's database door: one cached read-only connection per schema, replaced when it dies;
writes on their own connection; every failure a QueryError (reads) or 0 rows (writes).
The driver is faked at psycopg2.connect; no rows are invented.
"""

import json

import psycopg2
import pytest

from axiom_core import db
from tests.axiom.machinery.conftest import DB_LOGIN, FIXTURE, capture
from tests.axiom.replay import decode, recorded_writes


class _Cursor:
    def __init__(self, conn):
        self.conn, self.description, self.rowcount = conn, None, 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        if self.conn.dead:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        if "missing_table" in query:
            raise psycopg2.ProgrammingError('relation "missing_table" does not exist')
        self.conn.executed.append((query, params))
        self.rowcount = 1
        if self.conn.rows:
            self.description = [(name,) for name in self.conn.columns]

    def fetchall(self):
        return self.conn.rows


class _Connection:
    def __init__(self, options):
        self.options, self.dead, self.closed, self.executed = options, False, False, []
        self.autocommit, self.columns, self.rows = False, [], []

    def cursor(self):
        return _Cursor(self)

    def set_session(self, **kwargs):
        self.session = kwargs

    def close(self):
        self.closed = True


def _recorded_write() -> tuple[str, str, tuple]:
    """The write a capture recorded (an operator's settings being saved): its database,
    statement and values."""
    (write,) = recorded_writes(capture("slash_settings_alerts_off"))
    return write["db"], write["query"], decode(write["params"])


@pytest.fixture(autouse=True)
def login(db_login):
    return db_login


@pytest.fixture
def driver(monkeypatch):
    made: list[_Connection] = []

    def connect(**kwargs):
        made.append(_Connection(kwargs["options"]))
        made[-1].login = {k: kwargs[k] for k in ("host", "port", "dbname", "user")}
        return made[-1]

    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(db, "_connections", {})
    return made


def test_an_unknown_database_is_refused():
    with pytest.raises(ValueError, match="Unknown database: 'nba'"):
        db.get_connection("nba")


def test_a_live_connection_is_reused(driver):
    assert db.get_connection("axiom") is db.get_connection("axiom")
    assert len(driver) == 1
    assert "-c search_path=axiom,public" in driver[0].options


def test_a_dead_connection_is_closed_and_replaced(driver):
    first = db.get_connection("players")
    first.dead = True

    second = db.get_connection("players")

    assert second is not first and first.closed and len(driver) == 2


def test_rows_come_back_as_dicts_in_column_order(driver):
    # Rows a capture recorded, served through the fake driver.
    query = next(
        q
        for p in sorted(FIXTURE.glob("*.json"))
        for q in json.loads(p.read_text()).get("queries", [])
        if len(q["rows"]) >= 2
    )
    rows = [{k: decode(v) for k, v in row.items()} for row in query["rows"]]
    conn = db.get_connection(query["db"])
    conn.columns, conn.rows = list(rows[0]), [tuple(r.values()) for r in rows]

    assert db.execute_query(query["db"], query["query"], decode(query["params"])) == rows


def test_an_answer_without_a_result_set_returns_no_rows(driver):
    # A real read that was answered with no rows; the driver is made to answer it with no
    # result set at all (failure injection: the cursor has no description).
    query = capture("brief_post_not_on_record")["queries"][0]
    assert query["rows"] == []
    conn = db.get_connection(query["db"])
    conn.columns, conn.rows = [], []

    assert db.execute_query(query["db"], query["query"], decode(query["params"])) == []
    assert conn.executed[-1] == (query["query"], decode(query["params"]))


def test_a_failing_query_leaves_another_threads_new_connection_alone(driver, monkeypatch):
    failed, fresh = db.get_connection("intel"), _Connection("")

    def execute(self, query, params=None):  # failure injection: replaced while its query ran
        db._connections["intel"] = fresh
        raise psycopg2.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(failed, "cursor", lambda: type("C", (_Cursor,), {"execute": execute})(0))
    monkeypatch.setattr(db, "get_connection", lambda db_name: failed)
    with pytest.raises(db.QueryError):
        db.execute_query("intel", "SELECT 1")

    assert db._connections["intel"] is fresh and failed.closed and not fresh.closed


def test_a_failing_query_evicts_its_connection(driver):
    with pytest.raises(db.QueryError) as caught:
        db.execute_query("intel", "SELECT * FROM missing_table")

    assert caught.value.error_class == "ProgrammingError"
    assert "intel" not in db._connections
    assert [conn.closed for conn in driver] == [True]


def test_a_write_that_fails_half_way_closes_its_connection(driver):
    assert db.execute_write("axiom", "UPDATE missing_table SET a = 1") == 0
    assert [conn.closed for conn in driver] == [True]


def test_an_unreachable_database_reads_as_query_error(monkeypatch):
    def refuse(**kwargs):
        raise psycopg2.OperationalError("could not connect to server: Connection refused")

    monkeypatch.setattr(psycopg2, "connect", refuse)
    monkeypatch.setattr(db, "_connections", {})

    with pytest.raises(db.QueryError) as caught:
        db.execute_query("games", "SELECT 1")
    assert (caught.value.schema, caught.value.error_class) == ("games", "OperationalError")


def test_a_write_uses_its_own_connection_and_reports_rows(driver):
    db_name, query, params = _recorded_write()

    assert db.execute_write(db_name, query, params) == 1
    assert driver[0].executed == [(query, params)]
    assert driver[0].autocommit and driver[0].closed
    assert "-c timezone=America/New_York" in driver[0].options


def test_a_failed_write_reports_no_rows(monkeypatch, caplog):
    def refuse(**kwargs):
        raise psycopg2.OperationalError("could not connect to server: Connection refused")

    monkeypatch.setattr(psycopg2, "connect", refuse)

    db_name, query, params = _recorded_write()

    assert db.execute_write(db_name, query, params) == 0
    assert f"Write error ({db_name})" in caplog.text


def test_the_login_comes_from_the_environment(driver):
    db.get_connection("games")

    assert driver[0].login == {
        "host": "db.invalid",
        "port": 1,
        "dbname": "example",
        "user": "example",
    }


def test_without_the_login_settings_no_connection_is_tried(monkeypatch):
    def connect(**kwargs):
        raise AssertionError("a connection was tried with no login settings")

    for name in DB_LOGIN:
        monkeypatch.delenv(name)
    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(db, "_connections", {})

    with pytest.raises(db.QueryError) as caught:
        db.execute_query("games", "SELECT 1")
    assert caught.value.error_class == "OperationalError"  # as a refused connection reads
    assert "not set: DB_HOST, DB_PORT, DB_NAME, DB_USER" in str(caught.value)
