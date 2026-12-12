from pathlib import Path

import pytest

from amir.news.canonical import canonicalize_url
from amir.news.model import FeedParseError
from amir.news.news_page import article_excerpt, parse_news_page
from amir.publishing.sanitize import FORUM_EXCERPT_CHARS

# Warframe's news list and one article, as served on Tau's release day (2026-12-09).
CAPTURED = Path(__file__).parents[1] / "fixtures" / "captured" / "2026-12-09"
LIST = CAPTURED / "news_en.html"
KULLERVO = CAPTURED / "news_kullervo-prime-access.html"


def test_real_news_list() -> None:
    result = parse_news_page(LIST.read_bytes(), "news")
    assert result.problems == []
    titles = [i.title for i in result.items]
    assert len(titles) == 10  # the page's {{title}} template card is not an item
    assert titles[0] == "Tau Bundles Available Now"
    kullervo = next(i for i in result.items if i.external_id == "kullervo-prime-access")
    assert kullervo.title == "Kullervo Prime Access"
    assert kullervo.url == "https://www.warframe.com/en/news/kullervo-prime-access"
    assert kullervo.canonical_url == canonicalize_url(kullervo.url)
    assert kullervo.excerpt == "The rebellious renegade reborn, available now."
    assert kullervo.category == "Announcement"
    # The list dates it 2026-11-27 though it went live 2026-12-09: no date is trusted.
    assert all(i.published_at is None for i in result.items)


def test_list_without_cards_is_refused() -> None:
    gutted = LIST.read_bytes().replace(b'<div class="Card NewsCard"', b'<div class="Gone"')
    with pytest.raises(FeedParseError):
        parse_news_page(gutted, "news")


def test_card_without_title_link_is_reported() -> None:
    broken = LIST.read_bytes().replace(
        b'NewsCard-title"><a href="https://www.warframe.com/en/news/kullervo-prime-access">',
        b'NewsCard-title"><span>',
        1,
    )
    result = parse_news_page(broken, "news")
    assert len(result.problems) == 1
    assert "kullervo-prime-access" not in {i.external_id for i in result.items}


def test_article_excerpt_is_the_articles_opening() -> None:
    text = article_excerpt(KULLERVO.read_bytes(), "Kullervo Prime Access")
    assert text.startswith(
        "Kullervo transcends his perpetual prison to join the ranks of Prime Access on December 9"
    )
    assert 0 < len(text) <= FORUM_EXCERPT_CHARS


def test_page_without_an_article_gives_no_excerpt() -> None:
    gutted = KULLERVO.read_bytes().replace(b"ArticleBody-content post-content", b"gone")
    assert article_excerpt(gutted, "Kullervo Prime Access") == ""
