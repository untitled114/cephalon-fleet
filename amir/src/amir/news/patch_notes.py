"""The official patch-notes list (warframe.com/en/patch-notes/pc) as news items.

Each record on the page is one update (link, title, release date) with a list of its hotfixes
(link and title only). Both become items, one per patch-notes page. The page gives dates with no
time, so items carry no published_at: a card shows no invented time, and "Released <date>." is
the update's excerpt. The page's script templates (placeholders such as $main_title) are not
records.

An update's own page holds its article; page_excerpt gives the article's opening (the update's
introduction) for the card, read by the news pipeline for new items only.
"""

import html
import re

from amir.news.articles import article_excerpt
from amir.news.model import FeedParseError, NewsItem, ParseResult

__all__ = ["FeedParseError", "page_excerpt", "parse_patch_notes"]

_SITE = "https://www.warframe.com/en/patch-notes/"
_SCRIPT = re.compile(r"<script\b.*?</script>", re.S | re.I)
_RECORD = '<div class="record">'
_RESOURCES = '<div class="resources">'
_MAIN_LINK = re.compile(r'<a href="([^"]+)"')
_TITLE = re.compile(r'<h3 class="title">(.*?)</h3>', re.S)
_TAG = re.compile(r'<div class="tag[^"]*">.*?</div>', re.S)
_DATE = re.compile(r"<date>([^<]+)</date>")
_LIST_LINK = re.compile(r'<li>.*?<a href="([^"]+)">(.*?)</a>', re.S)
_PAGE_PATH = re.compile(r"patch-notes/([a-z0-9]+/[0-9A-Za-z-]+)")
_ARTICLE = '<div class="content">'
_ARTICLE_END = "</section>"


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _page_id(href: str) -> str | None:
    match = _PAGE_PATH.search(href)
    return match.group(1) if match else None


def _item(source_id: str, page_id: str, title: str, excerpt: str) -> NewsItem:
    url = _SITE + page_id
    return NewsItem(
        source_id=source_id,
        external_id=page_id,
        title=title,
        url=url,
        canonical_url=url,
        published_at=None,
        excerpt=excerpt,
        category="Hotfix" if "hotfix" in title.lower() else "Update",
        author=None,
    )


def parse_patch_notes(data: bytes, source_id: str) -> ParseResult:
    page = _SCRIPT.sub("", data.decode("utf-8", errors="replace"))
    records = page.split(_RECORD)[1:]
    if not records:
        raise FeedParseError("no patch-notes records found")
    result = ParseResult()
    seen: set[str] = set()

    def add(page_id: str, title: str, excerpt: str) -> None:
        if page_id not in seen:
            seen.add(page_id)
            result.items.append(_item(source_id, page_id, title, excerpt))

    for index, record in enumerate(records):
        card, _, resources = record.partition(_RESOURCES)
        link = _MAIN_LINK.search(card)
        page_id = _page_id(link.group(1)) if link else None
        title_match = _TITLE.search(card)
        title = _text(_TAG.sub("", title_match.group(1))) if title_match else ""
        if page_id is None:
            result.problems.append(f"record {index}: no patch-notes link, skipped")
        elif not title:
            result.problems.append(f"record {index}: missing title, skipped")
        else:
            date = _DATE.search(card)
            add(page_id, title, f"Released {_text(date.group(1))}." if date else "")
        for href, text in _LIST_LINK.findall(resources):
            list_id, list_title = _page_id(href), _text(text)
            if list_id is not None and list_title:
                add(list_id, list_title, "")
    return result


def page_excerpt(data: bytes, title: str) -> str:
    """The opening of an update's own patch-notes page (its introduction); "" without one."""
    return article_excerpt(data, _ARTICLE, _ARTICLE_END, title)
