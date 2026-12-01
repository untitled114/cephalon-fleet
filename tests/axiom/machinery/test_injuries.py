"""The injury report as Axiom reads it: everyone on the newest report who isn't Active or Healthy,
by team, named from their profile. Real reports of two days (cut copies, provenance in each), each
replayed with the clock set to the moment it is about. Each expectation is read from the
rows the capture recorded; the failures are injected into those rows.
"""

import psycopg2
import pytest
import time_machine

from axiom_core import db, injuries
from tests.axiom.machinery.conftest import FIXTURE, capture, moment
from tests.axiom.replay import decode

DAYS = ["game_day_before_the_games", "game_day_after_the_games"]


def _reads(recorded: dict) -> tuple[list[dict], dict[int, dict]]:
    """The report's rows and the profiles by player, as the capture's database answered."""
    report = next(q for q in recorded["queries"] if "FROM injury_report" in q["query"])
    profiles = next(q for q in recorded["queries"] if "FROM player_profile" in q["query"])
    return decode(report["rows"]), {p["player_id"]: p for p in decode(profiles["rows"])}


def _section(replay_of, monkeypatch, name: str, change=None) -> str:
    """The section Axiom writes from a capture's answers; change(db_name, rows) may alter one."""
    recorded = capture(name)
    replay = replay_of(FIXTURE / f"{name}.json")
    if change:

        def execute_query(db_name, query, params=None):
            return change(db_name, replay.execute_query(db_name, query, params))

        monkeypatch.setattr(db, "execute_query", execute_query)
    with time_machine.travel(moment(recorded), tick=False):
        return injuries.injury_section()


def _team_lines(section: str) -> dict[str, str]:
    """Each team's line of the section, by team (a team code never holds ": ")."""
    return {line.split(": ", 1)[0].strip(): line for line in section.splitlines()[1:]}


def _in_order(line: str, entries: list[str]) -> bool:
    """Every entry is on the line, in this order."""
    at = 0
    for entry in entries:
        found = line.find(entry, at)
        if found < 0:
            return False
        at = found + len(entry)
    return True


@pytest.mark.parametrize("name", DAYS)
def test_the_whole_report_is_listed_by_team(replay_of, monkeypatch, name):
    rows, profiles = _reads(capture(name))

    section = _section(replay_of, monkeypatch, name)

    assert section.splitlines()[0] == f"INJURY REPORT ({len(rows)} players):"
    lines = _team_lines(section)
    assert list(lines) == sorted({profile["team_abbrev"] for profile in profiles.values()})
    expected: dict[str, list[str]] = {}
    for row in rows:  # in the report's order, under the team on the player's profile
        profile = profiles[row["player_id"]]
        entry = f"{profile['full_name']}: {row['status']} ({row['injury_type']})"
        expected.setdefault(profile["team_abbrev"], []).append(entry)
    for team, entries in expected.items():
        assert _in_order(lines[team], entries)
    assert sum(line.count(": ") - 1 for line in lines.values()) == len(rows)


def test_a_player_without_a_profile_is_named_by_id(replay_of, monkeypatch):
    rows, _ = _reads(capture("game_day_before_the_games"))
    first = rows[0]

    def without_the_first_profile(db_name, answer):  # failure injection: one profile missing
        if db_name == "players":
            return [p for p in answer if p["player_id"] != first["player_id"]]
        return answer

    section = _section(
        replay_of, monkeypatch, "game_day_before_the_games", without_the_first_profile
    )

    assert _team_lines(section)["?"] == (
        f"  ?: #{first['player_id']}: {first['status']} ({first['injury_type']})"
    )


def test_a_row_without_an_injury_note_shows_its_status_alone(replay_of, monkeypatch):
    rows, profiles = _reads(capture("game_day_before_the_games"))
    first = rows[0]

    def without_the_first_note(db_name, answer):  # failure injection: one note empty
        if db_name == "intel":
            return [{**answer[0], "injury_type": None}, *answer[1:]]
        return answer

    section = _section(replay_of, monkeypatch, "game_day_before_the_games", without_the_first_note)

    profile = profiles[first["player_id"]]
    line = _team_lines(section)[profile["team_abbrev"]]
    assert _in_order(line, [f"{profile['full_name']}: {first['status']}"])
    assert f"{profile['full_name']}: {first['status']} (" not in line


def test_an_empty_report_adds_no_section(replay_of, monkeypatch):
    def nobody(db_name, answer):  # failure injection: the report's rows all removed
        return [] if db_name == "intel" else answer

    assert _section(replay_of, monkeypatch, "game_day_before_the_games", nobody) == ""


@pytest.mark.parametrize("unreadable, schema", [("intel", "intelligence"), ("players", "players")])
def test_an_unreadable_schema_is_named(replay_of, monkeypatch, caplog, unreadable, schema):
    def down(db_name, answer):  # failure injection: the schema's server goes away
        if db_name == unreadable:
            error = psycopg2.OperationalError("server closed the connection unexpectedly")
            raise db.QueryError(db_name, error)
        return answer

    section = _section(replay_of, monkeypatch, "game_day_before_the_games", down)

    assert section == f"INJURY REPORT: unavailable (could not read {schema})"
    assert "INJURY REPORT unavailable" in caplog.text
