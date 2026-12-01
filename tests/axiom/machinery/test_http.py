"""Axiom's one door to the web: a JSON body on a 200, an HTTPError on anything else."""

import json
from pathlib import Path

import pytest
import requests
import time_machine

from axiom_core import http
from tests.axiom.machinery.conftest import FIXTURE
from tests.axiom.replay import ReplayHTTP


def _recorded_scoreboard() -> tuple[Path, str, dict]:
    """A real ESPN scoreboard response, from a capture that recorded only the web (no database
    answers): its capture, moment and response."""
    for path in sorted(FIXTURE.glob("*.json")):
        capture = json.loads(path.read_text())
        if capture.get("queries"):
            continue
        for response in capture.get("http", []):
            if response["url"].startswith(http.ESPN_SCOREBOARD_URL) and response["status"] == 200:
                return path, capture["eastern_now"], response
    raise AssertionError("no capture recorded an ESPN scoreboard")


class _Answer:
    """What requests.get hands back, reduced to the parts get_json reads."""

    def __init__(self, status: int, text: str):
        self.status_code, self.text = status, text

    def json(self):
        return json.loads(self.text)


def test_a_200_returns_the_parsed_body(monkeypatch):
    path, moment, recorded = _recorded_scoreboard()
    monkeypatch.setattr(requests, "get", ReplayHTTP(path).get)

    with time_machine.travel(moment, tick=False):
        assert http.get_json(recorded["url"], recorded["params"]) == json.loads(recorded["body"])


def test_any_other_status_raises_with_the_status(monkeypatch):
    _, _, recorded = _recorded_scoreboard()
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Answer(503, "Service Unavailable"))

    with pytest.raises(http.HTTPError) as caught:  # failure injection on the recorded request
        http.get_json(recorded["url"], recorded["params"])
    assert caught.value.status == 503


def test_a_body_that_is_not_json_raises(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Answer(200, "<html>maintenance</html>"))

    with pytest.raises(http.HTTPError) as caught:
        http.get_json(http.ESPN_SCOREBOARD_URL)
    assert caught.value.status == 200


def test_no_answer_raises_without_a_status(monkeypatch):
    def unreachable(*args, **kwargs):
        raise requests.ConnectionError("Name or service not known")

    monkeypatch.setattr(requests, "get", unreachable)

    with pytest.raises(http.HTTPError) as caught:
        http.get_json(http.ESPN_SCOREBOARD_URL)
    assert caught.value.status is None


def test_the_timeout_and_params_reach_requests(monkeypatch):
    _, _, recorded = _recorded_scoreboard()
    seen = {}

    def get(url, params=None, timeout=None):
        seen.update(url=url, params=params, timeout=timeout)
        return _Answer(recorded["status"], recorded["body"])

    monkeypatch.setattr(requests, "get", get)
    answer = http.get_json(recorded["url"], recorded["params"], timeout=8)

    assert seen == {"url": recorded["url"], "params": recorded["params"], "timeout": 8}
    assert answer == json.loads(recorded["body"])
