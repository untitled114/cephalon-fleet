"""Axiom's clock and calendar: every date is the Eastern date, never the database's UTC one."""

import datetime as dt
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")


def eastern_now() -> dt.datetime:
    return dt.datetime.now(EASTERN)


def eastern_today() -> dt.date:
    return eastern_now().date()


def seconds_until(now: dt.datetime, hour: int, minute: int = 0) -> float:
    """Seconds from now to the next hour:minute Eastern (tomorrow's, if today's has passed).

    Compared in UTC: the difference of two Eastern times is their clocks' difference, an hour off
    across a clock change.
    """
    target = now.astimezone(EASTERN).replace(
        hour=hour, minute=minute, second=0, microsecond=0, fold=0
    )
    if now.astimezone(dt.timezone.utc) >= target.astimezone(dt.timezone.utc):
        target += dt.timedelta(days=1)
    return (target.astimezone(dt.timezone.utc) - now.astimezone(dt.timezone.utc)).total_seconds()
