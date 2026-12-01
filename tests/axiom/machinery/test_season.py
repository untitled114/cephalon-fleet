"""When the NBA season runs, read from ESPN's own calendar: there is no date in Axiom to update.

ESPN's own season windows and scoreboards, read in November 2026 (provenance in each), each
replayed with the clock set to the moment it is about.
"""

import datetime as dt
import json
import logging

import pytest
import time_machine

from axiom_core import http, season
from axiom_core.clock import EASTERN, eastern_now
from tests.axiom.machinery.conftest import FIXTURE


@pytest.mark.parametrize(
    "capture, offseason",
    [
        ("offseason_in_the_preseason", True),  # 2026-10-05: before the 2026-27 opener
        ("offseason_on_opening_night", False),  # 2026-10-20: the opener
        ("offseason_in_november", False),  # 2026-11-12
        ("offseason_between_the_rounds", False),  # 2026-05-31: West Finals done, Finals ahead
        ("offseason_during_the_finals", False),  # 2026-06-10: the 2026 Finals still on
        ("offseason_after_the_finals", True),  # 2026-06-20: Finals over 06-13, window to 06-27
        ("offseason_in_july", True),  # 2026-07-15
    ],
)
def test_the_season_follows_espns_calendar(replay_of, capture, offseason):
    path = FIXTURE / f"{capture}.json"
    replay_of(path)
    at = dt.datetime.fromisoformat(json.loads(path.read_text())["eastern_now"])

    with time_machine.travel(at, tick=False):
        assert season.nba_offseason(eastern_now()) is offseason


@pytest.mark.parametrize(
    "day, offseason", [(dt.date(2026, 8, 1), True), (dt.date(2026, 11, 12), False)]
)
def test_without_espn_only_july_to_september_is_off(monkeypatch, caplog, day, offseason):
    def down(url, params=None, timeout=10.0):
        raise http.HTTPError(url)

    monkeypatch.setattr(http, "get_json", down)
    now = dt.datetime.combine(day, dt.time(9, 15), EASTERN)

    with caplog.at_level(logging.WARNING):
        assert season.nba_offseason(now) is offseason
    assert "season calendar unreadable" in caplog.text


def test_an_unexpected_answer_falls_back_to_the_months(monkeypatch, caplog):
    # A malformed body (failure injection): a number where ESPN sends a date string.
    def odd(url, params=None, timeout=10.0):
        return {"startDate": 20261020, "endDate": 20270412}

    monkeypatch.setattr(http, "get_json", odd)
    now = dt.datetime.combine(dt.date(2026, 11, 12), dt.time(9, 15), EASTERN)

    with caplog.at_level(logging.WARNING):
        assert season.nba_offseason(now) is False
    assert "season calendar unreadable" in caplog.text
