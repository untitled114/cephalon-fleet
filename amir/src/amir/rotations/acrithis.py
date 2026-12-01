"""Acrithis's five weekly offers, as players report them on the Warframe wiki. Pure: no I/O.

No feed has her stock, so the source is one wiki page that anyone may edit: its words are hostile
until they look right. A report is believed only if the page was edited this week, was read again
once it had stood unedited for a while, and lists five plausible items that are not last week's;
otherwise there is nothing to show. A card names its source.
"""

import html
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime

from amir.alerts.names import tidy
from amir.publishing.sanitize import feed_text

OFFERS = 5
MAX_PAGE_BYTES = 500_000  # far more than the real page
_WEEK = timedelta(weeks=1)
_MAX_NAME_CHARS = 40
# Every pattern is bounded, or stops at a character it cannot contain: no page makes one slow.
_TAG = re.compile(r"<[^<>]*>")
_REPORT = re.compile(r"Currently reported \(as of ([^()\n]{0,60})\):[ \t]*([^\n]{0,500})")
_EDITED = re.compile(r"last edited on (\d{1,2} [A-Za-z]{3,9} \d{4}), at (\d{2}:\d{2})")
_AMOUNT = re.compile(
    r"^(?:x ?)?[0-9][0-9,.]* ?x? +"  # 10,000 Kuva, 3x Forma, x3 Forma
    r"| +(?:x ?[0-9][0-9,.]*|\(x?[0-9][0-9,.]*x?\))$"  # Forma x3, Kuva (10000)
)
_NAME = re.compile(r"[A-Za-z0-9À-ɏ][A-Za-z0-9À-ɏ '’&.,:()-]*")
_DATES = ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y-%m-%d")


class ReportParseError(Exception):
    pass


@dataclass(frozen=True)
class Report:
    items: tuple[str, ...]
    edited: datetime  # when the page says it was last edited
    touched: datetime  # when its server says it last changed
    as_of: date | None  # the date its reporter gave, None if it is not a date
    read: datetime  # when it was last read, or last found unchanged


def parse_report(data: bytes, *, last_modified: str | None, read: datetime) -> Report:
    if len(data) > MAX_PAGE_BYTES:
        raise ReportParseError("the page is far too long")
    text = html.unescape(_TAG.sub("", data.decode("utf-8", "replace")))
    report = _REPORT.search(text)
    # The page's own line comes after everything a player can write in it.
    edited = list(_EDITED.finditer(text))
    if report is None or not report.group(2).strip() or not edited:
        raise ReportParseError("the page holds no report, or not when it was edited")
    try:
        when = datetime.strptime(" ".join(edited[-1].groups()), "%d %B %Y %H:%M")
        touched = parsedate_to_datetime(last_modified or "").astimezone(UTC)
    except ValueError as exc:
        raise ReportParseError("when the page was edited or changed is not a date") from exc
    stamp = tidy(report.group(1))
    as_of = _date(stamp)
    if as_of is None and any(char.isdigit() for char in stamp):
        raise ReportParseError("the report's date cannot be read")
    # An amount such as "10,000 Kuva" has a comma of its own, but no space after it.
    items = tuple(tidy(item) for item in tidy(report.group(2)).split(", "))
    return Report(items, when.replace(tzinfo=UTC), touched, as_of, read)


def _date(text: str) -> date | None:
    for form in _DATES:
        try:
            return datetime.strptime(text, form).date()
        except ValueError:
            pass
    return None


def offers(
    report: Report,
    *,
    start: datetime,
    now: datetime,
    settle: timedelta,
    known: Collection[str],
    min_known: int,
    previous: Iterable[str] | None,
) -> tuple[str, ...] | None:
    """The week's offers, None unless the report is this week's, settled and plausible. `previous`
    is what the week before's card showed, None if that is not known."""
    if report.edited < start or report.read - max(report.edited, report.touched) < settle:
        return None
    latest = min(now + timedelta(days=1), start + _WEEK - timedelta(days=1)).date()
    if report.as_of is not None and not start.date() <= report.as_of <= latest:
        return None
    if not _plausible(report.items, known, min_known):
        return None
    if previous is not None and _same(previous) == _same(feed_text(i) for i in report.items):
        return None
    return report.items


def _bare(item: str) -> str:
    """An item without its amount, however it is written."""
    return _AMOUNT.sub("", item.casefold())


def _same(items: Iterable[str]) -> frozenset[str]:
    return frozenset(_bare(item) for item in items)


def _plausible(items: Sequence[str], known: Collection[str], min_known: int) -> bool:
    if len(items) != OFFERS or len(_same(items)) != OFFERS:
        return False
    if not all(len(i) <= _MAX_NAME_CHARS and _NAME.fullmatch(i) and _bare(i) for i in items):
        return False
    names = {name.casefold() for name in known}
    return sum(_bare(item) in names for item in items) >= min_known
