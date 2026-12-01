"""When the NBA season runs, read from ESPN's own calendar: there is no date in Axiom to update.

ESPN publishes each season's windows ahead of time: the regular season (type 2) and the postseason
(type 3), named by the year the season ends. Its postseason window runs past the last game (2026's
to 06-27, the Finals ended 06-13), so inside it the season is over once ESPN's calendar of game days
has none left and its last game finished the NBA Finals; a gap between rounds is not the end. (The
scoreboard takes one day per request: a date range answers 400.)
"""

import datetime as dt
import logging

from . import http
from .clock import EASTERN

log = logging.getLogger("axiom.season")

SEASON_TYPE_URL = (
    "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/seasons/{year}/types/{kind}"
)
REGULAR_SEASON, POSTSEASON = 2, 3


def espn_date(stamp: str) -> dt.date:
    """ESPN's UTC stamp ("2026-10-20T07:00Z") as the Eastern date it falls on."""
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(EASTERN).date()


def _window(year: int, kind: int) -> tuple[dt.date, dt.date]:
    data = http.get_json(SEASON_TYPE_URL.format(year=year, kind=kind), None, 10)
    return espn_date(data["startDate"]), espn_date(data["endDate"])


def _scoreboard(day: dt.date) -> dict:
    return http.get_json(http.ESPN_SCOREBOARD_URL, {"dates": f"{day:%Y%m%d}"}, 10)


def _finished_the_finals(event: dict) -> bool:
    game = (event.get("competitions") or [{}])[0]
    finals = any(n.get("headline", "").startswith("NBA Finals") for n in game.get("notes", []))
    return finals and bool((game.get("series") or {}).get("completed"))


def _playoffs_over(today: dt.date) -> bool:
    """No game day left in ESPN's calendar, and its last one finished the NBA Finals."""
    calendar = (_scoreboard(today).get("leagues") or [{}])[0].get("calendar") or []
    days = [espn_date(day) for day in calendar if isinstance(day, str)]
    if not days or any(day >= today for day in days):
        return False
    return any(_finished_the_finals(event) for event in _scoreboard(max(days)).get("events", []))


def nba_offseason(now: dt.datetime) -> bool:
    """True outside the NBA season (Eastern): before the regular-season opener, after the last
    playoff game, or past the postseason window. If ESPN's calendar can't be read (no answer, or
    an answer of an unexpected shape), July to September is off-season and every other month is
    not, so Axiom never goes quiet mid-season. Blocking: async callers run it in a thread.
    """
    today = now.astimezone(EASTERN).date()
    year = today.year + 1 if today.month >= 7 else today.year  # ESPN names a season by its end
    try:
        opener, _ = _window(year, REGULAR_SEASON)
        playoffs, window_end = _window(year, POSTSEASON)
        if today < opener or today > window_end:
            return True
        return today >= playoffs and _playoffs_over(today)
    except (http.HTTPError, KeyError, ValueError, TypeError, AttributeError, IndexError) as error:
        log.warning(f"ESPN's season calendar unreadable ({error}): July to September is off")
        return today.month in (7, 8, 9)
