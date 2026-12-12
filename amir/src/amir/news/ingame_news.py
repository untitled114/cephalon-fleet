"""Warframe's in-game news (the official world state's Events) as news items.

This is the list the game and Warframe's own Discord show as "News": each entry has a message
per language, a link (a warframe.com article, a patch-notes page, a forum topic) and the time it
went live. An entry has no text of its own: the news pipeline posts one only with the opening
of the page it links to, so an entry linking to a page Amir cannot read (a forum topic, the
shop) is recorded, never posted as a bare title. Entries without English text, and the standing
community links with no date, are not items.
"""

import json
from datetime import UTC, datetime

from amir.news.canonical import canonicalize_url
from amir.news.model import FeedParseError, NewsItem, ParseResult

__all__ = ["FeedParseError", "parse_ingame_news"]

_ENGLISH = "en"


def _date(value: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value["$date"]["$numberLong"]) / 1000, tz=UTC)  # type: ignore[index]
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _english(rows: object, key: str) -> str:
    if not isinstance(rows, list):
        return ""
    for row in rows:
        if isinstance(row, dict) and row.get("LanguageCode") == _ENGLISH:
            return str(row.get(key) or "").strip()
    return ""


def _category(title: str) -> str:
    lowered = title.lower()
    if "hotfix" in lowered:
        return "Hotfix"
    if "patch notes" in lowered or lowered.startswith("update "):
        return "Update"
    return "Announcement"


def parse_ingame_news(data: bytes, source_id: str) -> ParseResult:
    try:
        payload = json.loads(data)
    except ValueError as exc:
        raise FeedParseError(f"body is not JSON: {exc}") from exc
    events = payload.get("Events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        raise FeedParseError("missing Events")
    result = ParseResult()
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        title = _english(event.get("Messages"), "Message")
        published_at = _date(event.get("Date"))
        if not title or title.startswith("/Lotus/") or published_at is None:
            continue
        url = str(event.get("Prop") or "").strip() or _english(event.get("Links"), "Link")
        oid = event.get("_id", {}).get("$oid") if isinstance(event.get("_id"), dict) else None
        if not url or not oid:
            result.problems.append(f"event {index}: missing link or id, skipped")
            continue
        result.items.append(
            NewsItem(
                source_id=source_id,
                external_id=str(oid),
                title=title,
                url=url,
                canonical_url=canonicalize_url(url),
                published_at=published_at,
                excerpt="",
                category=_category(title),
                author=None,
            )
        )
    return result
