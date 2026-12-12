from pathlib import Path

import pytest

from amir.news.model import FeedParseError
from amir.news.patch_notes import page_excerpt, parse_patch_notes
from amir.publishing.sanitize import FORUM_EXCERPT_CHARS

# The official PC patch-notes list, half an hour after Tau went live (2026-12-09).
PAGE = Path(__file__).parents[1] / "fixtures" / "captured" / "2026-12-09" / "patch_notes_pc.html"


@pytest.fixture
def page() -> bytes:
    return PAGE.read_bytes()


def _by_id(data: bytes) -> dict:
    return {i.external_id: i for i in parse_patch_notes(data, "patch-notes").items}


def test_newest_update_is_tau(page: bytes) -> None:
    result = parse_patch_notes(page, "patch-notes")
    tau = result.items[0]
    assert tau.external_id == "pc/45-0-0"
    assert tau.title == "Update 45: Tau"
    assert tau.url == "https://www.warframe.com/en/patch-notes/pc/45-0-0"
    assert tau.canonical_url == tau.url
    assert tau.category == "Update"
    assert tau.excerpt == "Released Dec 9, 2026."
    assert tau.source_id == "patch-notes"
    assert result.problems == []


def test_every_update_and_hotfix_listed_once(page: bytes) -> None:
    items = parse_patch_notes(page, "patch-notes").items
    ids = [i.external_id for i in items]
    assert len(ids) == len(set(ids))
    titles = {i.title for i in items}
    assert "Update 41: The Old Peace" in titles
    assert "The Old Peace: Hotfix 41.0.7" in titles
    assert "Update 39.1: Caliban Prime" in titles
    # Tau's own entry in its hotfix list is the update itself, not a second item.
    assert sum(1 for i in items if i.title == "Update 45: Tau") == 1


def test_hotfix_category_and_undated(page: bytes) -> None:
    hotfix = next(i for i in _by_id(page).values() if i.title == "The Old Peace: Hotfix 41.0.7")
    assert hotfix.category == "Hotfix"
    assert hotfix.url.startswith("https://www.warframe.com/en/patch-notes/pc/")
    assert hotfix.excerpt == ""


def test_no_card_time_from_a_date_only_page(page: bytes) -> None:
    assert all(i.published_at is None for i in parse_patch_notes(page, "patch-notes").items)


def test_template_record_is_not_an_item(page: bytes) -> None:
    assert not any(
        "$" in i.title or "$" in i.url for i in parse_patch_notes(page, "patch-notes").items
    )


def test_undated_update_has_no_released_line(page: bytes) -> None:
    caliban = next(
        i
        for i in parse_patch_notes(page, "patch-notes").items
        if i.title == "Update 39.1: Caliban Prime"
    )
    assert caliban.excerpt == ""


def test_page_without_records_is_refused(page: bytes) -> None:
    gutted = page.replace(b'<div class="record">', b'<div class="gone">')
    with pytest.raises(FeedParseError):
        parse_patch_notes(gutted, "patch-notes")


def test_record_without_title_is_reported_and_its_list_entry_kept(page: bytes) -> None:
    broken = page.replace(b"Update 45: Tau\n                </h3>", b"</h3>", 1)
    result = parse_patch_notes(broken, "patch-notes")
    assert result.problems == ["record 0: missing title, skipped"]
    # Tau's hotfix list still names the update, so it stays listed, without the date line.
    tau = next(i for i in result.items if i.external_id == "pc/45-0-0")
    assert (tau.title, tau.excerpt) == ("Update 45: Tau", "")


TAU_PAGE = PAGE.with_name("patch_notes_pc_45-0-0.html")


def test_page_excerpt_is_the_updates_own_introduction() -> None:
    text = page_excerpt(TAU_PAGE.read_bytes(), "Update 45: Tau")
    assert text.startswith("For generations you’ve slept. But you awoke. With a purpose.")
    assert "Tenno, today marks a huge milestone for Warframe." in text
    assert "Image Description" not in text  # the header image's alt text is not the summary
    assert "UPDATE 45: TAU" not in text  # the card already has the title
    assert 0 < len(text) <= FORUM_EXCERPT_CHARS


def test_page_without_an_article_gives_no_excerpt() -> None:
    gutted = TAU_PAGE.read_bytes().replace(b'<div class="content">', b'<div class="gone">')
    assert page_excerpt(gutted, "Update 45: Tau") == ""


def test_paragraphs_of_an_introduction_are_spaced_apart() -> None:
    """Sections never read as one block. Tau's introduction, three
    paragraphs, each after a blank line."""
    text = page_excerpt(TAU_PAGE.read_bytes(), "Update 45: Tau")
    assert "A new system calls to us: TAU.\n\nA lost memory, a painful reminder." in text
    assert "What has become of Tau?\n\nTenno, today marks a huge milestone" in text
