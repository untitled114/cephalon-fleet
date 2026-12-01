"""How Axiom queries: Eastern dates, never the server's clock, Eastern sessions."""

import ast
import datetime as dt
import re
from pathlib import Path

import psycopg2
import time_machine

from axiom_core import clock, db
from tests.axiom.machinery.conftest import capture

AXIOM_CORE = Path(__file__).resolve().parents[3] / "axiom" / "axiom_core"
SERVER_CLOCK = re.compile(
    r"(?i)\bCURRENT_DATE\b|\bNOW\(\)|\bCURRENT_TIMESTAMP\b|\bLOCALTIMESTAMP\b"
)


def _string_constants(path: Path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def test_no_sql_uses_the_server_clock():
    paths = sorted(AXIOM_CORE.rglob("*.py"))
    assert paths  # the scan reads Axiom's modules, never nothing
    found = [
        f"{path.relative_to(AXIOM_CORE)}:{line}"
        for path in paths
        for line, text in _string_constants(path)
        if SERVER_CLOCK.search(text)
    ]
    assert found == []


def test_the_clock_is_eastern_after_utc_midnight():
    # When ESPN's scoreboard of games in progress was taken: evening in Eastern, past midnight UTC.
    recorded = capture("scoreboard_with_games_in_progress")["provenance"]["recorded"]
    taken = dt.datetime.fromisoformat(recorded)
    assert taken.astimezone(dt.timezone.utc).date() > taken.date()

    with time_machine.travel(taken, tick=False):
        assert clock.eastern_today() == taken.date()
        assert clock.eastern_now().utcoffset() == taken.utcoffset()


def test_connections_use_eastern_time(monkeypatch, db_login):
    seen = {}

    class Connection:
        def set_session(self, **kwargs):
            seen["session"] = kwargs

    def connect(**kwargs):
        seen.update(kwargs)
        return Connection()

    monkeypatch.setattr(psycopg2, "connect", connect)
    db._create_connection("axiom")

    assert "-c timezone=America/New_York" in seen["options"]
    assert seen["session"] == {"readonly": True, "autocommit": True}
