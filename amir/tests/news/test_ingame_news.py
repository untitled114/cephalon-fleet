import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from amir.news.ingame_news import parse_ingame_news
from amir.news.model import FeedParseError

# The official world state two hours after Tau went live.
STATE = (
    Path(__file__).parents[1]
    / "fixtures"
    / "captured"
    / "2026-12-09"
    / "official_worldstate_1310.json"
)


def test_real_ingame_news() -> None:
    result = parse_ingame_news(STATE.read_bytes(), "ingame")
    by_title = {i.title: i for i in result.items}
    assert result.problems == []
    notes = by_title["Tau Patch Notes"]
    assert notes.canonical_url == "https://www.warframe.com/en/patch-notes/pc/45-0-0"
    assert notes.category == "Update"
    assert notes.published_at == datetime(
        2026, 12, 9, 15, 55, tzinfo=UTC
    )  # before the release itself
    issues = by_title["Known Issues List"]  # the forum topic the forum's own feed no longer gives
    assert issues.url.startswith("https://forums.warframe.com/topic/1534579-known-issues-tau")
    assert by_title["Kullervo Prime Access Available Now"].category == "Announcement"
    assert all(i.excerpt == "" for i in result.items)  # a title and a link, no text
    # Entries in other languages only, and the undated standing links, are not items.
    assert "Visit the official Warframe Forums!" not in by_title
    assert all(i.published_at is not None and i.title for i in result.items)


def test_not_a_world_state_is_refused() -> None:
    with pytest.raises(FeedParseError):
        parse_ingame_news(b"<html>", "ingame")
    with pytest.raises(FeedParseError):
        parse_ingame_news(json.dumps({"Time": 1}).encode(), "ingame")


def test_entry_without_a_link_is_reported() -> None:
    state = json.loads(STATE.read_bytes())
    event = next(e for e in state["Events"] if "known-issues-tau" in str(e.get("Prop")))
    del event["Prop"]
    event.pop("Links", None)
    result = parse_ingame_news(json.dumps(state).encode(), "ingame")
    assert len(result.problems) == 1
    assert "Known Issues List" not in {i.title for i in result.items}
