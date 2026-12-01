"""The harness for Axiom's machinery: what these tests need and nothing else. It imports no module
outside the machinery."""

import datetime as dt
import json
import sys
from pathlib import Path

import pytest
import requests

from axiom_core import db
from tests.axiom.replay import ReplayDB, ReplayHTTP

# Real captures cut to the calls the machinery makes, each saying where it is from and what was cut.
FIXTURE = Path(__file__).resolve().parents[2] / "fixtures/axiom/machinery"


def capture(name: str) -> dict:
    """One cut capture."""
    return json.loads((FIXTURE / f"{name}.json").read_text())


def moment(recorded: dict) -> dt.datetime:
    """The moment the capture's case is about: the clock is set to it."""
    return dt.datetime.fromisoformat(recorded["eastern_now"])


def body(recorded: dict, url: str) -> dict:
    """The JSON body of the capture's one answer from url."""
    return json.loads(next(r["body"] for r in recorded["http"] if r["url"] == url))


# Login settings for tests that fake the driver: examples, and nothing connects with them.
DB_LOGIN = {"DB_HOST": "db.invalid", "DB_PORT": "1", "DB_NAME": "example", "DB_USER": "example"}


@pytest.fixture
def db_login(monkeypatch):
    for name, value in DB_LOGIN.items():
        monkeypatch.setenv(name, value)
    return DB_LOGIN


@pytest.fixture
def without_live_rules(monkeypatch):
    """Without the add-on: no rule is installed."""
    from axiom_core import rules

    monkeypatch.setitem(sys.modules, "axiom_core.live_rules", None)  # import -> ModuleNotFoundError
    rules._reset()
    yield
    rules._reset()


@pytest.fixture
def replay_of(monkeypatch):
    """One capture's answers alone: the database and the web exactly as it saw them."""

    def replay(capture: Path) -> ReplayDB:
        replay_db, web = ReplayDB(capture), ReplayHTTP(capture)
        monkeypatch.setattr(db, "execute_query", replay_db.execute_query)
        monkeypatch.setattr(db, "execute_write", replay_db.execute_write)
        monkeypatch.setattr(requests, "get", web.get)
        return replay_db

    return replay
