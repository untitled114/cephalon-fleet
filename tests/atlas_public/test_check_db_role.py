"""check_db_role: Atlas's database login must be unable to write, by privilege, not by default.

`default_transaction_read_only` alone proves nothing: any role can turn it off. So the tool
reads the role's real privileges. The tests replay what each recorded role (db_role/reader.json,
whose every check passes, and db_role/writer.json, which holds INSERT on the table) answered to
each query, through a connection double: the tool must send the recorded queries in the
recorded order and print what the recording printed. A recorded answer altered for one role is
failure injection and is said so."""

import json
import sys

import pytest

from atlas.tools import check_db_role

from .helpers import TREE_HASH
from .recorded import FIXTURES

ROLES = {
    role: json.loads((FIXTURES / "db_role" / f"{role}.json").read_text())
    for role in ("reader", "writer")
}
SETTINGS = {**ROLES["reader"]["settings"], "ATLAS_DB_PASSWORD": TREE_HASH}  # a recorded value
TABLE = SETTINGS["ATLAS_DB_TABLE"]
CHECKS = {
    "timezone",
    "read_only",
    "can_select",
    "role_attributes",
    "database_create",
    "schema_create",
    "table_writes",
    "no_stats_reader",
}


class Replay:
    """A connection that answers each query as the recording did, in its order: a query the
    recording did not send at that point fails the test. `answers` replaces the row of a query
    (failure injection); `table` is the name the select is asked of (the recording's own table
    is replaced in the recorded query)."""

    def __init__(self, role, answers=None, table=TABLE):
        self.recorded = ROLES[role]["answers"]
        self.answers = answers or {}
        self.table, self.seen, self.row = table, [], None

    def cursor(self):
        return self

    def execute(self, sql):
        position = len(self.seen)
        self.seen.append(sql)
        assert position < len(self.recorded), f"an extra query: {sql}"
        answer = self.recorded[position]
        assert sql == answer["sql"].replace(TABLE, self.table), "not the recorded query here"
        if "error" in answer:
            raise RuntimeError(answer["error"])
        self.row = tuple(self.answers.get(answer["sql"], answer["row"]))

    def fetchone(self):
        return self.row


def printed(role):
    return ROLES[role]["printed"]


def details(result):
    """A result's checks as (ok, first line of the detail): the recording's detail of a failed
    select keeps psycopg2's trailing newline."""
    return {name: (c["ok"], c["detail"].splitlines()[0]) for name, c in result["checks"].items()}


def injected(sql, row, role="reader"):
    return check_db_role.check(Replay(role, {sql: row}), TABLE)["checks"]


def test_the_reader_passes_every_check_as_recorded():
    conn = Replay("reader")
    result = check_db_role.check(conn, TABLE)

    assert result["ok"] is True and set(result["checks"]) == CHECKS
    assert result == printed("reader")
    assert len(conn.seen) == len(ROLES["reader"]["answers"])  # and sent nothing more


def test_the_writer_fails_the_privilege_checks_it_failed_when_recorded():
    result = check_db_role.check(Replay("writer"), TABLE)

    assert result["ok"] is False
    assert details(result) == details(printed("writer"))
    failing = {name for name, c in result["checks"].items() if not c["ok"]}
    assert failing == {"read_only", "can_select", "table_writes"}
    assert result["checks"]["table_writes"] == {"ok": False, "detail": "1 tables writable"}
    assert result["checks"]["read_only"] == {"ok": False, "detail": "off"}
    assert result["checks"]["can_select"]["detail"] == ROLES["writer"]["answers"][2]["error"]


def test_the_check_never_attempts_a_write():
    for role in ROLES:
        conn = Replay(role)
        check_db_role.check(conn, TABLE)
        for sql in conn.seen:
            assert (
                not sql.lstrip().upper().startswith(("CREATE", "INSERT", "UPDATE", "DELETE", "SET"))
            )


def test_a_superuser_fails():
    checks = injected(check_db_role.ROLE_ATTRIBUTES, [True, False, False, False])
    assert checks["role_attributes"] == {"ok": False, "detail": "superuser"}


def test_schema_or_database_create_fails():
    assert injected(check_db_role.SCHEMA_CREATE, [1])["schema_create"]["ok"] is False
    assert injected(check_db_role.DATABASE_CREATE, [True])["database_create"]["ok"] is False


def test_seeing_other_sessions_queries_fails():
    assert injected(check_db_role.STATS_READER, [True])["no_stats_reader"]["ok"] is False


def test_utc_timezone_fails_the_check():
    result = injected(check_db_role.TIMEZONE, ["UTC"])
    assert result["timezone"] == {"ok": False, "detail": "UTC"}


def test_a_table_with_write_grants_fails_the_check():
    assert injected(check_db_role.TABLE_WRITES, [3])["table_writes"] == {
        "ok": False,
        "detail": "3 tables writable",
    }


@pytest.fixture
def settings(monkeypatch):
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("role", ["reader", "writer"])
def test_main_prints_what_the_recording_printed_and_exits_as_it_did(
    role, settings, monkeypatch, capsys
):
    conn = Replay(role)
    monkeypatch.setattr(check_db_role, "connect", lambda config: conn)

    assert check_db_role.main() == ROLES[role]["exit"]
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is printed(role)["ok"]
    assert details(out) == details(printed(role))


def test_the_password_is_never_printed_even_if_the_error_contains_it(settings, monkeypatch, capsys):
    def refuse(config):
        raise RuntimeError(f'connection to "{TREE_HASH}@{SETTINGS["ATLAS_DB_HOST"]}" failed')

    monkeypatch.setattr(check_db_role, "connect", refuse)

    assert check_db_role.main() == 1
    captured = capsys.readouterr()
    assert TREE_HASH not in captured.out + captured.err
    assert json.loads(captured.out)["ok"] is False


def test_connect_uses_the_settings(monkeypatch):
    seen = {}

    class FakePsycopg:
        @staticmethod
        def connect(**kwargs):
            seen.update(kwargs)
            return Replay("reader")

    monkeypatch.setitem(sys.modules, "psycopg2", FakePsycopg)

    conn = check_db_role.connect(check_db_role.read_settings(SETTINGS))

    assert conn.autocommit is True
    assert seen == {
        "host": SETTINGS["ATLAS_DB_HOST"],
        "port": int(SETTINGS["ATLAS_DB_PORT"]),
        "dbname": SETTINGS["ATLAS_DB_NAME"],
        "user": SETTINGS["ATLAS_DB_USER"],
        "password": TREE_HASH,
        "connect_timeout": 5,
    }


def test_the_table_comes_from_the_environment(settings, monkeypatch):
    other = f"{SETTINGS['ATLAS_DB_NAME']}.{TABLE.split('.')[1]}"  # a plain name of recorded parts
    monkeypatch.setenv("ATLAS_DB_TABLE", other)
    conn = Replay("reader", table=other)
    monkeypatch.setattr(check_db_role, "connect", lambda config: conn)

    assert check_db_role.main() == 0
    assert check_db_role.can_select(other) in conn.seen
    assert check_db_role.can_select(TABLE) not in conn.seen
    assert check_db_role.can_select(other) == f"SELECT count(*) FROM {other}"


@pytest.mark.parametrize(
    "table", ["runs; DROP TABLE x", "a.b.c", "1runs", "ops.", "", "ops.runs --", 'ops."runs"']
)
def test_a_table_name_that_is_not_plain_sql_is_refused(settings, monkeypatch, capsys, table):
    monkeypatch.setenv("ATLAS_DB_TABLE", table)
    monkeypatch.setattr(check_db_role, "connect", lambda config: pytest.fail("connected"))

    assert check_db_role.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert "ATLAS_DB_TABLE" in result["error"]
    with pytest.raises(ValueError, match="plain SQL name"):
        check_db_role.can_select(table)


def test_every_missing_variable_is_named_at_once(monkeypatch, capsys):
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)

    assert check_db_role.main() == 1
    error = json.loads(capsys.readouterr().out)["error"]
    for name in SETTINGS:
        assert name in error


def test_a_bad_port_is_named_and_the_password_is_not_printed(settings, monkeypatch, capsys):
    monkeypatch.setenv("ATLAS_DB_PORT", "not-a-port")

    assert check_db_role.main() == 1
    out = capsys.readouterr().out
    assert "ATLAS_DB_PORT" in json.loads(out)["error"]
    assert TREE_HASH not in out
