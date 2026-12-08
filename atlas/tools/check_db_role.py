"""Check that a database login can't write, by privilege, and is on Eastern time.

    python -m atlas.tools.check_db_role

Reads these environment variables: ATLAS_DB_HOST, ATLAS_DB_PORT, ATLAS_DB_NAME, ATLAS_DB_TABLE
(a table the login must be able to read, `table` or `schema.table`), ATLAS_DB_USER and
ATLAS_DB_PASSWORD. Every missing or bad one is named in the error, all at once. It prints one
JSON result and exits 0 only when every check passes. It never attempts a write and never
prints the password, which is masked even inside error text.

`default_transaction_read_only = on` is checked, but it proves nothing alone: any role can
turn it off. The privilege checks are what count:
- role_attributes: not superuser, can't create roles or databases, can't bypass row security
- database_create / schema_create: no CREATE on the database or on any schema
- table_writes: no INSERT, UPDATE, DELETE or TRUNCATE on any table or view
- no_stats_reader: not in pg_read_all_stats (it shows other sessions' query text, which can
  include passwords; pg_monitor brings it in too)
Temporary tables are allowed through PUBLIC's TEMP privilege; they are private to the session
and change nothing anyone else reads.
"""

import json
import os
import sys

from atlas.sqlnames import is_plain_table

EASTERN = "America/New_York"

TIMEZONE = "SHOW timezone"
READ_ONLY = "SHOW default_transaction_read_only"
ROLE_ATTRIBUTES = (
    "SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls "
    "FROM pg_roles WHERE rolname = current_user"
)
DATABASE_CREATE = "SELECT has_database_privilege(current_database(), 'CREATE')"
_USER_SCHEMAS = "n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'"
SCHEMA_CREATE = (
    f"SELECT count(*) FROM pg_namespace n WHERE {_USER_SCHEMAS} "
    "AND has_schema_privilege(n.oid, 'CREATE')"
)
TABLE_WRITES = (
    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    f"WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND {_USER_SCHEMAS} AND ("
    "has_table_privilege(c.oid, 'INSERT') OR has_table_privilege(c.oid, 'UPDATE') "
    "OR has_table_privilege(c.oid, 'DELETE') OR has_table_privilege(c.oid, 'TRUNCATE'))"
)
STATS_READER = "SELECT pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')"
VARIABLES = (
    "ATLAS_DB_HOST",
    "ATLAS_DB_PORT",
    "ATLAS_DB_NAME",
    "ATLAS_DB_TABLE",
    "ATLAS_DB_USER",
    "ATLAS_DB_PASSWORD",
)


def can_select(table: str) -> str:
    """The read that proves the login can read `table`."""
    if not is_plain_table(table):
        raise ValueError("a table name must be a plain SQL name")
    return f"SELECT count(*) FROM {table}"


def read_settings(environ) -> dict:
    """The six variables, or a ValueError naming every one that is missing or bad."""
    values = {name: environ.get(name, "") for name in VARIABLES}
    problems = [f"{name} is not set" for name, value in values.items() if not value]
    port = values["ATLAS_DB_PORT"]
    if port and not port.isdecimal():
        problems.append("ATLAS_DB_PORT is not a number")
    table = values["ATLAS_DB_TABLE"]
    if table and not is_plain_table(table):
        problems.append("ATLAS_DB_TABLE is not a plain SQL name")
    if problems:
        raise ValueError("; ".join(problems))
    return values


def connect(settings: dict):
    import psycopg2

    conn = psycopg2.connect(
        host=settings["ATLAS_DB_HOST"],
        port=int(settings["ATLAS_DB_PORT"]),
        dbname=settings["ATLAS_DB_NAME"],
        user=settings["ATLAS_DB_USER"],
        password=settings["ATLAS_DB_PASSWORD"],
        connect_timeout=5,
    )
    conn.autocommit = True  # each check stands alone; one failed query doesn't poison the rest
    return conn


def _one(cur, sql):
    cur.execute(sql)
    row = cur.fetchone()
    return row if len(row) > 1 else row[0]


def check(conn, table: str) -> dict:
    cur = conn.cursor()
    checks = {}

    tz = str(_one(cur, TIMEZONE))
    checks["timezone"] = {"ok": tz == EASTERN, "detail": tz}

    ro = str(_one(cur, READ_ONLY))
    checks["read_only"] = {"ok": ro == "on", "detail": ro}

    try:
        checks["can_select"] = {"ok": True, "detail": f"{_one(cur, can_select(table))} rows"}
    except Exception as error:  # noqa: BLE001 - the failure itself is the result
        checks["can_select"] = {"ok": False, "detail": str(error)}

    attrs = dict(
        zip(
            ("superuser", "createrole", "createdb", "bypassrls"),
            _one(cur, ROLE_ATTRIBUTES),
            strict=True,
        )
    )
    granted = [name for name, on in attrs.items() if on]
    checks["role_attributes"] = {"ok": not granted, "detail": ", ".join(granted) or "none"}

    db_create = bool(_one(cur, DATABASE_CREATE))
    checks["database_create"] = {"ok": not db_create, "detail": f"CREATE on database: {db_create}"}

    schemas = int(_one(cur, SCHEMA_CREATE))
    checks["schema_create"] = {"ok": schemas == 0, "detail": f"{schemas} schemas with CREATE"}

    tables = int(_one(cur, TABLE_WRITES))
    checks["table_writes"] = {"ok": tables == 0, "detail": f"{tables} tables writable"}

    stats = bool(_one(cur, STATS_READER))
    checks["no_stats_reader"] = {"ok": not stats, "detail": f"pg_read_all_stats: {stats}"}

    return {"ok": all(c["ok"] for c in checks.values()), "checks": checks}


def _mask(text: str) -> str:
    password = os.environ.get("ATLAS_DB_PASSWORD", "")
    return text.replace(password, "***") if password else text


def main() -> int:
    try:
        settings = read_settings(os.environ)
        result = check(connect(settings), settings["ATLAS_DB_TABLE"])
    except Exception as error:  # noqa: BLE001 - report, never raise with the env around
        result = {"ok": False, "error": _mask(str(error).splitlines()[0])}
    print(_mask(json.dumps(result, indent=1)))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
