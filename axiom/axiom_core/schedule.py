"""The day's NBA games from ESPN's scoreboard: tip-off times, live scores and finals (Eastern)."""

import asyncio
import datetime as dt
import logging

from . import http
from .clock import EASTERN
from .season import espn_date

log = logging.getLogger("axiom.schedule")


async def fetch_espn_schedule(date_str: str) -> str:
    """The day's NBA games from ESPN: tip-off times, live scores and finals (Eastern)."""
    return await asyncio.to_thread(_espn_schedule, date_str)


def _espn_schedule(date_str: str) -> str:
    try:
        # An explicit date, so ESPN never answers with another day's games.
        data = http.get_json(http.ESPN_SCOREBOARD_URL, {"dates": date_str.replace("-", "")}, 5)
    except http.HTTPError as error:
        log.warning(f"ESPN schedule fetch failed: {error}")
        if error.status not in (None, 200):
            return "NBA SCHEDULE: Unable to fetch (API error)"
        return "NBA SCHEDULE: Unable to fetch schedule."
    try:
        return _read(data, date_str)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError) as error:
        log.warning(f"ESPN schedule unreadable (an answer of an unexpected shape): {error!r}")
        return "NBA SCHEDULE: Unable to fetch schedule."


def _read(data: dict, date_str: str) -> str:
    events = data["events"]
    if not isinstance(events, list):
        raise TypeError(f"events is {type(events).__name__}")
    if not events:
        # ESPN's own calendar of the season's game days says when play resumes (the All-Star
        # break, a holiday); once the season is over it has no day ahead.
        day = dt.date.fromisoformat(date_str)
        calendar = (data.get("leagues") or [{}])[0].get("calendar") or []
        ahead = sorted(d for d in (espn_date(c) for c in calendar if isinstance(c, str)) if d > day)
        if ahead:
            return f"NBA SCHEDULE: No games today. Next games: {ahead[0]:%A, %B} {ahead[0].day}."
        return "NBA SCHEDULE: No games scheduled today."

    games = []
    for event in events:
        name = event.get("shortName", "")  # e.g. "DAL @ WSH"
        status = event.get("status", {}).get("type", {})
        state = status.get("state", "pre")
        detail = status.get("shortDetail", "")
        if state == "pre":
            games.append(f"  {name}: {_tip_off(event['date'])}")
        elif state == "in":
            games.append(f"  {name}: LIVE ({detail})")
        elif detail and not detail.startswith("Final"):  # put off or called off
            games.append(f"  {name}: {detail}")
        else:
            competition = (event.get("competitions") or [{}])[0]
            scores = "".join(
                f" {c.get('team', {}).get('abbreviation', '?')} {c.get('score', '?')}"
                for c in competition.get("competitors", [])
            )
            games.append(f"  {name}: FINAL{scores}")

    return f"NBA SCHEDULE: {len(events)} game(s) today:\n" + "\n".join(games)


def _tip_off(stamp: str) -> str:
    """ESPN's UTC start time in Eastern, e.g. '7:30 PM ET'."""
    start = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return f"{start.astimezone(EASTERN):%-I:%M %p} ET"
