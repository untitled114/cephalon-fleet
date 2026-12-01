"""The day's games as Axiom reads them from ESPN's scoreboard: each game's tip-off in Eastern time
before it starts, its final score after, and on a day without games when play resumes. Real
scoreboards (cut copies, provenance in each), each replayed with the clock set to the moment it is
about; the games in progress are ESPN's own answer of one evening.
ESPN's failures are injected into a real answer.
"""

import datetime as dt
import json
import logging
import re

import pytest
import requests
import time_machine

from axiom_core import http, schedule
from axiom_core.season import espn_date
from tests.axiom.machinery.conftest import FIXTURE, body, capture, moment
from tests.axiom.replay import ReplayHTTP

# ESPN's own Eastern rendering of a tip-off in its status line, e.g. "11/13 - 7:00 PM EST".
ESPN_TIP = re.compile(r" - (\d{1,2}:\d{2} [AP]M) E[SD]T$")


def _day(recorded: dict) -> str:
    """The day the capture asked ESPN's scoreboard for, as Axiom names a day (YYYY-MM-DD)."""
    asked = next(r for r in recorded["http"] if r["url"] == http.ESPN_SCOREBOARD_URL)
    return dt.datetime.strptime(asked["params"]["dates"], "%Y%m%d").date().isoformat()


def _schedule_of(replay_of, name: str) -> tuple[list[str], list[dict]]:
    """The schedule Axiom reads from a capture's scoreboard, by line, and ESPN's events."""
    recorded = capture(name)
    replay_of(FIXTURE / f"{name}.json")
    with time_machine.travel(moment(recorded), tick=False):
        text = schedule._espn_schedule(_day(recorded))
    return text.splitlines(), body(recorded, http.ESPN_SCOREBOARD_URL)["events"]


@pytest.mark.parametrize("name", ["schedule_in_the_all_star_break", "schedule_in_the_off_season"])
async def test_a_day_without_games_says_when_play_resumes(replay_of, name):
    recorded = capture(name)
    replay_of(FIXTURE / f"{name}.json")

    with time_machine.travel(moment(recorded), tick=False):
        text = await schedule.fetch_espn_schedule(recorded["inputs"]["date_str"])

    assert text == recorded["expected"]  # as recorded with the same answer


def test_before_the_games_each_shows_its_tip_off_in_eastern_time(replay_of):
    lines, events = _schedule_of(replay_of, "game_day_before_the_games")

    assert lines[0] == f"NBA SCHEDULE: {len(events)} game(s) today:"
    for line, event in zip(lines[1:], events, strict=True):
        espn_tip = ESPN_TIP.search(event["status"]["type"]["shortDetail"]).group(1)
        assert line == f"  {event['shortName']}: {espn_tip} ET"


def test_after_the_games_each_shows_its_final_score(replay_of):
    lines, events = _schedule_of(replay_of, "game_day_after_the_games")

    assert lines[0] == f"NBA SCHEDULE: {len(events)} game(s) today:"
    for line, event in zip(lines[1:], events, strict=True):
        teams = event["competitions"][0]["competitors"]
        scores = "".join(f" {team['team']['abbreviation']} {team['score']}" for team in teams)
        assert line == f"  {event['shortName']}: FINAL{scores}"


def test_a_game_that_ended_without_being_played_shows_what_espn_says(monkeypatch, replay_of):
    """Injected: one real final's state line, as a game put off has it."""
    recorded = capture("game_day_after_the_games")
    board = body(recorded, http.ESPN_SCOREBOARD_URL)
    board["events"][0]["status"]["type"]["shortDetail"] = "Postponed"
    monkeypatch.setattr(http, "get_json", lambda *args, **kwargs: board)

    lines = schedule._espn_schedule(_day(recorded)).splitlines()

    assert lines[1] == f"  {board['events'][0]['shortName']}: Postponed"
    assert all(": FINAL" in line for line in lines[2:])


def test_during_the_games_each_shows_its_clock_or_its_final(monkeypatch):
    board = capture("scoreboard_with_games_in_progress")["scoreboard"]
    events = board["events"]
    assert {e["status"]["type"]["state"] for e in events} == {"in", "post"}

    def answered(url, params=None, timeout=10.0):  # ESPN's recorded answer
        assert url == http.ESPN_SCOREBOARD_URL
        return board

    monkeypatch.setattr(http, "get_json", answered)
    # The recorded answer is for ESPN's current day: the Eastern day of these games' tip-offs.
    lines = schedule._espn_schedule(espn_date(events[0]["date"]).isoformat()).splitlines()

    assert lines[0] == f"NBA SCHEDULE: {len(events)} game(s) today:"
    for line, event in zip(lines[1:], events, strict=True):
        status = event["status"]["type"]
        if status["state"] == "in":
            assert line == f"  {event['shortName']}: LIVE ({status['shortDetail']})"
        else:
            teams = event["competitions"][0]["competitors"]
            scores = "".join(f" {team['team']['abbreviation']} {team['score']}" for team in teams)
            assert line == f"  {event['shortName']}: FINAL{scores}"


@pytest.fixture
def espn(monkeypatch):
    """ESPN's real answer for a game day (game_day_before_the_games), for a test to break:
    returns the day and a function that installs a changed answer."""
    recorded = capture("game_day_before_the_games")
    web = ReplayHTTP(FIXTURE / "game_day_before_the_games.json")

    def answering(change):
        def get(url, params=None, **kwargs):
            return change(web.get(url, params))

        monkeypatch.setattr(requests, "get", get)

    with time_machine.travel(moment(recorded), tick=False):
        yield _day(recorded), answering


def test_a_refused_request_says_espn_erred(espn, caplog):
    day, answering = espn

    def refused(answer):  # failure injection: ESPN refuses it, as it answers a date range
        answer.status_code = 400
        return answer

    answering(refused)

    with caplog.at_level(logging.WARNING):
        assert schedule._espn_schedule(day) == "NBA SCHEDULE: Unable to fetch (API error)"
    assert "ESPN schedule fetch failed" in caplog.text


def test_an_answer_cut_short_says_the_schedule_is_unavailable(espn):
    day, answering = espn

    def cut_short(answer):  # failure injection: the real body, cut off half-way (not JSON)
        answer.text = answer.text[: len(answer.text) // 2]
        return answer

    answering(cut_short)

    assert schedule._espn_schedule(day) == "NBA SCHEDULE: Unable to fetch schedule."


@pytest.mark.parametrize(
    "shape", ["a list", "events of text", "no start time", "no events", "null events"]
)
def test_an_answer_of_another_shape_says_the_schedule_is_unavailable(espn, caplog, shape):
    day, answering = espn

    def changed(answer):  # failure injection: the real body, its shape changed
        board = json.loads(answer.text)
        if shape == "a list":
            board = board["events"]
        elif shape == "events of text":
            board["events"] = [event["name"] for event in board["events"]]
        elif shape == "no start time":
            del board["events"][0]["date"]
        elif shape == "no events":
            del board["events"]
        else:
            board["events"] = None
        answer.text = json.dumps(board)
        return answer

    answering(changed)

    with caplog.at_level(logging.WARNING):
        assert schedule._espn_schedule(day) == "NBA SCHEDULE: Unable to fetch schedule."
    assert "ESPN schedule unreadable" in caplog.text


def test_no_answer_says_the_schedule_is_unavailable(espn, monkeypatch):
    day, _ = espn

    def unreachable(*args, **kwargs):  # failure injection: the name doesn't resolve
        raise requests.ConnectionError("Name or service not known")

    monkeypatch.setattr(requests, "get", unreachable)

    assert schedule._espn_schedule(day) == "NBA SCHEDULE: Unable to fetch schedule."
