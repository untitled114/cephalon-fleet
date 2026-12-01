"""Axiom's one door to the web: every ESPN request goes through get_json."""

import requests

ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"


class HTTPError(Exception):
    """A request that did not come back as a 200 with a JSON body; status is None if no answer."""

    def __init__(self, url: str, status: int | None = None):
        super().__init__(f"{url} answered {status}" if status else f"{url} did not answer")
        self.url = url
        self.status = status


def get_json(url: str, params: dict | None = None, timeout: float = 10.0) -> dict:
    """GET url and return its JSON body. Async callers run it in a thread (asyncio.to_thread)."""
    try:
        response = requests.get(url, params=params, timeout=timeout)
    except requests.RequestException as error:
        raise HTTPError(url) from error
    if response.status_code != 200:
        raise HTTPError(url, response.status_code)
    try:
        return response.json()
    except ValueError as error:
        raise HTTPError(url, response.status_code) from error
