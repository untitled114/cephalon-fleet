"""Warframe's official news list (warframe.com/en/news) as news items.

Each card gives a link, a title, a teaser line and a "Posted On" date. The date is when the
article was first written, not when it went live: Kullervo Prime Access went live on
2026-12-09 under a card dated 2026-11-27. So items carry no published_at (the stale guard
cannot skip a late release), and the teaser is the excerpt. The article's own opening comes
from article_excerpt, read by the news pipeline for new items only. The page's template card
({{title}}) is not an item.
"""

import html
import re

from amir.news.articles import article_excerpt as _article_excerpt
from amir.news.canonical import canonicalize_url
from amir.news.model import FeedParseError, NewsItem, ParseResult

__all__ = ["FeedParseError", "article_excerpt", "parse_news_page"]

_CARD = '<div class="Card NewsCard"'
_LINK_TITLE = re.compile(r'NewsCard-title"><a href="([^"]+)">(.*?)</a>', re.S)
_DESCRIPTION = re.compile(r'NewsCard-description">(.*?)</div>', re.S)
_SLUG = re.compile(r"/news/([^/?#\"]+)")
_ARTICLE = '<div class="ArticleBody-content post-content">'
_ARTICLE_END = '<div class="ArticleBody-related'


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_news_page(data: bytes, source_id: str) -> ParseResult:
    page = data.decode("utf-8", errors="replace")
    cards = page.split(_CARD)[1:]
    if not cards:
        raise FeedParseError("no news cards found")
    result = ParseResult()
    for index, card in enumerate(cards):
        link_title = _LINK_TITLE.search(card)
        if link_title is None:
            result.problems.append(f"card {index}: no title link, skipped")
            continue
        url, title = link_title.group(1).strip(), _text(link_title.group(2))
        if "{{" in url or "{{" in title:
            continue  # the page's script template, not a card
        if not url or not title:
            result.problems.append(f"card {index}: unusable link or title, skipped")
            continue
        # A card may link outside /news/ (a landing page, the shop): its URL is its id then.
        slug = _SLUG.search(url)
        description = _DESCRIPTION.search(card)
        result.items.append(
            NewsItem(
                source_id=source_id,
                external_id=slug.group(1) if slug else canonicalize_url(url),
                title=title,
                url=url,
                canonical_url=canonicalize_url(url),
                published_at=None,
                excerpt=_text(description.group(1)) if description else "",
                category="Announcement",
                author=None,
            )
        )
    return result


def article_excerpt(data: bytes, title: str) -> str:
    """The opening of a news article's own page; "" without one."""
    return _article_excerpt(data, _ARTICLE, _ARTICLE_END, title)
