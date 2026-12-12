import copy
import html as html_module
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from amir.config.settings import NewsSettings
from amir.news.canonical import canonicalize_url
from amir.news.filtering import exclusion_reason
from amir.news.steam import FeedParseError, bbcode_to_html, parse_steam_news
from amir.publishing.sanitize import FORUM_EXCERPT_CHARS

CAPTURE = "steam_getnewsforapp_announcements.json"
FULL = "../2026-11-30/steam_getnewsforapp_full.json"
SHAPES = "../2026-11-30/steam_announcements_shapes.json"
KEYWORDS = [
    "baro ki'teer",
    "soundtrack",
    "single release",
    "tennogen",
    "battlekit",
    "bundle",
    "merch",
    "plush",
    "alienware",
    "giveaway",
    "ticket",
    "sale",
    "vote",
]
EXPECTED = {
    '"Devourer" Single Release': "single release",
    "Baro Ki'Teer Returns": "baro ki'teer",
    "Iceblade of Narin Official Soundtrack": "soundtrack",
    "TennoGen Iceblade Available Now": "tennogen",
    "Glaxion Battlekit Available Now": "battlekit",
    "Reinforce your Arsenal with Iceblade of Narin Bundles": "bundle",
    "Warframe Iceblade of Narin x Alienware": "alienware",
}


def _derived(captured: Callable[[str], bytes], mutate: Callable[[dict], None]) -> bytes:
    data = json.loads(captured(CAPTURE))
    mutate(data["appnews"]["newsitems"][0])
    return json.dumps(data).encode()


def test_real_steam_feed(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(captured(CAPTURE), "steam")
    assert len(result.items) == 20
    assert len({i.external_id for i in result.items}) == 20
    first = result.items[0]
    assert first.title == '"Devourer" Single Release'
    assert first.published_at == datetime(2026, 10, 19, 15, 12, 23, tzinfo=UTC)
    assert first.category == "Announcement"
    assert first.author == "elizabeth.yuen"
    assert first.source_id == "steam"
    assert all(i.canonical_url == canonicalize_url(i.url) for i in result.items)
    assert all(i.excerpt for i in result.items)


def test_third_party_items_dropped(captured: Callable[[str], bytes]) -> None:
    data = json.loads(captured(CAPTURE))
    extra = copy.deepcopy(data["appnews"]["newsitems"][0])
    extra["feedname"] = "PCGamesN"
    extra["gid"] = "third-party-" + extra["gid"]
    data["appnews"]["newsitems"].append(extra)
    result = parse_steam_news(json.dumps(data).encode(), "steam")
    assert len(result.items) == 20
    assert all(not i.external_id.startswith("third-party-") for i in result.items)


def test_default_exclusions_on_real_titles(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(captured(CAPTURE), "steam")
    reasons = {i.title: exclusion_reason(i.title, KEYWORDS) for i in result.items}
    assert {t: r for t, r in reasons.items() if r} == EXPECTED
    kept = [t for t, r in reasons.items() if r is None]
    assert len(kept) == 13
    assert "Devstream #198 - Tau Part One!" in kept
    assert "Warframe’s Halloween 2026 Events" in kept


def test_not_json_rejected() -> None:
    with pytest.raises(FeedParseError):
        parse_steam_news(b"<html>maintenance</html>", "steam")


@pytest.mark.parametrize("body", [b"{}", b'{"appnews": {}}', b"[1]", b'{"appnews": []}'])
def test_missing_appnews_rejected(body: bytes) -> None:
    with pytest.raises(FeedParseError):
        parse_steam_news(body, "steam")


def test_missing_gid_skipped(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(_derived(captured, lambda i: i.pop("gid")), "steam")
    assert len(result.items) == 19
    assert result.problems


def test_missing_title_skipped(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(_derived(captured, lambda i: i.pop("title")), "steam")
    assert len(result.items) == 19
    assert result.problems


@pytest.mark.parametrize("bad", ["soon", None])
def test_bad_date_tolerated(captured: Callable[[str], bytes], bad: object) -> None:
    result = parse_steam_news(_derived(captured, lambda i: i.update(date=bad)), "steam")
    assert len(result.items) == 20
    assert result.items[0].published_at is None
    assert result.problems


def test_absent_date_tolerated(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(_derived(captured, lambda i: i.pop("date")), "steam")
    assert result.items[0].published_at is None
    assert result.problems


def test_empty_author_is_none(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(_derived(captured, lambda i: i.update(author="")), "steam")
    assert result.items[0].author is None


def test_a_full_announcement_keeps_its_headings_and_lists(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(captured(FULL), "steam")
    tau = next(i for i in result.items if i.title == "Warframe: Tau Available December 9")
    lines = tau.excerpt.split("\n")
    assert "**Welcome to Fornax**" in lines
    assert "[" not in tau.excerpt
    assert "STEAM_CLAN_IMAGE" not in tau.excerpt
    assert len(tau.excerpt) <= FORUM_EXCERPT_CHARS
    assert len(lines) > 3


def test_bullets_and_bold_survive_on_the_real_voting_item(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(captured(FULL), "steam")
    vote = next(i for i in result.items if i.title == "Vote for Warframe at The Game Awards")
    assert "\n" in vote.excerpt
    assert "[url" not in vote.excerpt
    assert "Best Community Support nomination page" in vote.excerpt


def test_every_item_of_the_capture_parses_to_a_non_empty_excerpt(
    captured: Callable[[str], bytes],
) -> None:
    result = parse_steam_news(captured(FULL), "steam")
    assert len(result.items) == 6
    assert not result.problems
    for item in result.items:
        assert item.excerpt.strip()
        assert "[" not in item.excerpt
        assert "STEAM_CLAN_IMAGE" not in item.excerpt
        assert len(item.excerpt) <= FORUM_EXCERPT_CHARS


def test_the_real_items_keep_their_ids(captured: Callable[[str], bytes]) -> None:
    raw = json.loads(captured(FULL))["appnews"]["newsitems"]
    result = parse_steam_news(captured(FULL), "steam")
    assert [i.external_id for i in result.items] == [str(r["gid"]) for r in raw]


def _contents(captured: Callable[[str], bytes], title: str) -> str:
    """The raw text of one real announcement, as Steam served it."""
    items = json.loads(captured(SHAPES))["appnews"]["newsitems"]
    (found,) = [i["contents"] for i in items if i["title"].startswith(title)]
    return found


def test_an_image_whose_address_is_inside_its_tag_leaves_nothing_behind(
    captured: Callable[[str], bytes],
) -> None:
    raw = _contents(captured, "Oraxia Bundle")
    assert '[img src="{STEAM_CLAN_IMAGE}' in raw
    out = bbcode_to_html(raw)
    assert "img" not in out and "src=" not in out
    assert html_module.unescape(re.sub(r"<[^>]+>", " ", out)).split() == _words_kept_by_the_reader(
        raw
    )


def test_an_escaped_bracket_is_text_not_a_tag(captured: Callable[[str], bytes]) -> None:
    raw = _contents(captured, "Devstream #196")
    assert r"a \[DE]ouble Feature" in raw
    out = bbcode_to_html(raw)
    assert "a [DE]ouble Feature" in out
    assert "\\" not in out


def test_bbcode_lists_become_bullets(captured: Callable[[str], bytes]) -> None:
    out = bbcode_to_html(_contents(captured, "Warframe: Tennobaum 2022"))
    assert out.count("<ul>") == out.count("</ul>") == 2
    assert "rewards.</p><ul><li>Tier 1  - $20,000 Donation + One In-game Reward</li><li>" in out
    assert "</li></ul><p>Plus take advantage" in out and "[*]" not in out


def test_bbcode_paragraphs_and_numbered_lists_are_blocks(
    captured: Callable[[str], bytes],
) -> None:
    raw = _contents(captured, "Oraxia Bundle")
    out = bbcode_to_html(raw)
    assert "[p]" in raw and "[/*]" in raw
    assert "<p><b>The Oraxia Bundle includes:</b></p><ul><li>Oraxia</li>" in out
    assert out.endswith("<li>370 Platinum</li></ul>")
    numbered = bbcode_to_html(_contents(captured, "Warframe: Tennobaum 2022"))
    assert "<ul><li>" in numbered and "olist" not in numbered
    # Injected: the line breaks around both lists removed, so only the tags part the blocks.
    raw = _contents(captured, "Warframe: Tennobaum 2022")
    joined = re.sub(r"\n*(\[/?o?list\]|\[\*\])\n*", r"\1", raw)
    assert joined != raw
    assert bbcode_to_html(joined) == numbered
    # Injected: the picture between the numbered list and its next line taken out as well.
    followed = re.sub(r"\[url=[^\]]*\]\[img\][^\[]*\[/img\]\[/url\]\n", "", joined)
    assert "[/olist]Click" in followed
    assert bbcode_to_html(followed).endswith("</li></ul><p>Click here for more information.</p>")
    # Injected: text right after a closed bullet stays in it and never begins another.
    bare = re.sub(
        r"\[\*\]\[p\](.*?)\[/p\]\[/\*\]", r"[*]\1[/*]", _contents(captured, "Oraxia Bundle")
    )
    closed = bbcode_to_html(bare.replace("[/*]", "[/*] too"))
    assert "<li>Oraxia too</li>" in closed


# One real announcement, its markup written another way Steam allows: it reads the same.
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("[p]", '[p align="start"]'),
        ("[p]", "[P]"),
        ("[/p]", ""),
        ("[/*]", ""),
        ("[list]", "[olist]"),
    ],
)
def test_the_same_announcement_in_other_markup_reads_the_same(
    captured: Callable[[str], bytes], old: str, new: str
) -> None:
    raw = _contents(captured, "Oraxia Bundle")
    assert old in raw
    assert bbcode_to_html(raw.replace(old, new)) == bbcode_to_html(raw)


def test_a_paragraph_inside_a_heading_or_a_bullet_is_that_heading_or_bullet(
    captured: Callable[[str], bytes],
) -> None:
    raw = _contents(captured, "Citrine Prime Access")
    wrapped = re.sub(r"\[(h[123])\]([^\[]+)\[/h[123]\]", r"[\1][p]\2[/p][/\1]", raw)
    assert wrapped != raw
    assert bbcode_to_html(wrapped) == bbcode_to_html(raw)
    bundle = _contents(captured, "Oraxia Bundle")
    bare = re.sub(r"\[\*\]\[p\](.*?)\[/p\]\[/\*\]", r"[*]\1[/*]", bundle)
    assert bare != bundle
    assert bbcode_to_html(bare) == bbcode_to_html(bundle)


def test_a_rule_an_image_and_special_characters_leave_only_text(
    captured: Callable[[str], bytes],
) -> None:
    raw = _contents(captured, "Citrine Prime Access")
    out = bbcode_to_html(raw)
    assert "[hr]" in raw and "[" not in out and "STEAM_CLAN_IMAGE" not in out
    # Injected: an ampersand and an angle bracket in a real line.
    marked = bbcode_to_html(_contents(captured, "Devstream #196").replace("Devstream", "a < b & c"))
    assert "a &lt; b &amp; c" in marked


def test_empty_bullets_are_dropped_and_so_is_an_emptied_heading(
    captured: Callable[[str], bytes],
) -> None:
    raw = _contents(captured, "Prime Vault Opening July 16")
    assert re.search(r"\[\*\]\s*(?:\[\*\]|\[/list\])", raw)
    out = bbcode_to_html(raw)
    assert "<li></li>" not in out and "<li> " not in out
    # Injected: the words of every heading removed.
    emptied = bbcode_to_html(re.sub(r"(\[h[123]\])[^\[]+(\[/h[123]\])", r"\1\2", raw))
    assert "<h" in out and "<h" not in emptied


def test_a_heading_with_text_after_it_on_the_same_line_stands_alone(
    captured: Callable[[str], bytes],
) -> None:
    result = parse_steam_news(captured(FULL), "steam")
    sale = next(i for i in result.items if i.title == "TennoGen Sale 2026")
    lines = sale.excerpt.split("\n")
    at = lines.index("**TennoGen Sale 2026 Items**")
    assert lines[at + 1].startswith("To celebrate")


def test_text_before_and_after_a_heading_is_its_own_block(
    captured: Callable[[str], bytes],
) -> None:
    raw = _contents(captured, "Mesa Prime Access Ends")
    assert re.search(r"\[/h[123]\][^\n\[]+", raw)
    out = bbcode_to_html(raw)
    # Injected: every line break before a heading removed, so the text runs into it.
    assert bbcode_to_html(re.sub(r"\n+(\[h[123]\])", r"\1", raw)) == out
    assert re.search(r"</p><h[123]><b>", out)
    access = _contents(captured, "Citrine Prime Access")
    # Injected: every line break after a heading removed, so the text follows it on its line.
    joined = re.sub(r"(\[/h[123]\])\n+(?=[^\[\n])", r"\1", access)
    assert joined != access
    assert bbcode_to_html(joined) == bbcode_to_html(access)


@pytest.mark.parametrize(
    "unit",
    ["[b]x", "[h2]x", "[h3]x", "[url=a]x", "[list][*]x", "[img]x", "[previewyoutube=a]x", "[hr]x"],
)
def test_unclosed_runs_of_every_tag_cost_no_time(unit: str) -> None:
    started = time.perf_counter()
    bbcode_to_html(unit * 30000)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize("junk", ["[" + "a" * 200_000, "[/" + "a" * 200_000, "[a " + "b" * 200_000])
def test_a_bracket_never_closed_costs_no_time(junk: str, captured: Callable[[str], bytes]) -> None:
    """Injected: after a real announcement, a bracket with a long run behind it."""
    started = time.perf_counter()
    bbcode_to_html(_contents(captured, "Oraxia Bundle") + junk)
    assert time.perf_counter() - started < 5.0  # quadratic: minutes


def _words_kept_by_the_reader(raw: str) -> list[str]:
    # An independent reference: cut image and video spans, then every tag, from the raw text.
    text = re.sub(r"\[img[^\]]*\].*?\[/img\]", " ", raw, flags=re.DOTALL)
    text = re.sub(r"\[previewyoutube[^\]]*\].*?\[/previewyoutube\]", " ", text, flags=re.DOTALL)
    text = re.sub(r"\{STEAM_CLAN_IMAGE\}[^\s\[\]]*", " ", text)
    text = re.sub(r"\[/?(?:b|url)(?:[ =][^\[\]]*)?\]", "", text)  # inline: no word break
    return re.sub(r"\[/?[^\[\]]*\]", " ", text).split()


def test_no_word_of_any_real_item_is_lost_in_order(captured: Callable[[str], bytes]) -> None:
    items = json.loads(captured(FULL))["appnews"]["newsitems"]
    assert len(items) == 6
    for item in items:
        marked = re.sub(r"</?b>", "", bbcode_to_html(item["contents"]))
        got = html_module.unescape(re.sub(r"<[^>]+>", " ", marked))
        want = _words_kept_by_the_reader(item["contents"])
        if item["title"] == "Warframe Black Friday Sale 2026":
            # The one deliberate loss: the store links after the first two become a count.
            first = next(n for n, w in enumerate(want) if w.startswith("https://store"))
            want = want[: first + 2] + "(7 more links in the announcement)".split()
        assert got.split() == want, item["title"]


def test_the_intro_after_an_image_is_kept(captured: Callable[[str], bytes]) -> None:
    result = parse_steam_news(captured(FULL), "steam")
    sev = next(i for i in result.items if i.title.startswith("Sevagoth Prime"))
    assert sev.excerpt.startswith("Sevagoth Prime and Hydroid Prime, along with")


def test_an_image_takes_none_of_the_text_with_it(captured: Callable[[str], bytes]) -> None:
    raw = _contents(captured, "Mesa Prime Access Ends")
    assert re.search(r"\[/img\][^\n\[ ]+", raw)
    for shown in (raw, raw.replace("[/img]", "[/img] "), _contents(captured, "Oraxia Bundle")):
        out = html_module.unescape(
            re.sub(r"<[^>]+>", " ", re.sub(r"</?b>", "", bbcode_to_html(shown)))
        )
        assert out.split() == _words_kept_by_the_reader(shown)
    # Injected: a bare image path left without its tags, and an image tag never closed.
    bare = re.sub(r"\[/?img\]", "", raw)
    assert "STEAM_CLAN_IMAGE" not in bbcode_to_html(bare)
    unclosed = raw.replace("[/img]", "\n")
    assert "STEAM_CLAN_IMAGE" not in bbcode_to_html(unclosed)


def _full_items(captured: Callable[[str], bytes]) -> dict[str, str]:
    result = parse_steam_news(captured(FULL), "steam")
    return {i.title: i.excerpt for i in result.items}


def test_a_wall_of_store_links_keeps_two_and_counts_the_rest(
    captured: Callable[[str], bytes],
) -> None:
    raw = json.loads(captured(FULL))["appnews"]["newsitems"]
    sale = next(r for r in raw if r["title"] == "Warframe Black Friday Sale 2026")
    links = re.findall(r"^https://\S+$", sale["contents"], flags=re.MULTILINE)
    assert len(links) == 9
    excerpt = _full_items(captured)["Warframe Black Friday Sale 2026"]
    lines = excerpt.split("\n")
    assert lines[-3:] == [links[0], links[1], "(7 more links in the announcement)"]
    assert links[2] not in excerpt
    assert lines[0] == "Give your Arsenal a Black Friday refresh, Tenno!"


def _link_runs(raw: str) -> list[list[str]]:
    return [m.group().split() for m in re.finditer(r"(?m)(?:^https?://\S+$\n?)+", raw)]


def test_a_run_of_urls_is_trimmed_only_when_it_is_four_or_more(
    captured: Callable[[str], bytes],
) -> None:
    kept = _contents(captured, "Black Friday Sale 2025")
    (three,) = [r for r in _link_runs(kept) if len(r) == 3]
    out = bbcode_to_html(kept)
    assert "more link" not in out and all(html_module.escape(u, quote=False) in out for u in three)
    trimmed = _contents(captured, "Citrine Prime Access")
    (run,) = [r for r in _link_runs(trimmed) if len(r) >= 4]
    short = bbcode_to_html(trimmed)
    assert f"({len(run) - 2} more links in the announcement)" in short
    assert run[1] in short and run[2] not in short
    # Cut to its first three links, the same run is kept whole.
    cut = trimmed.replace("\n".join(run), "\n".join(run[:3]))
    assert cut != trimmed
    assert "more link" not in bbcode_to_html(cut) and run[2] in bbcode_to_html(cut)


def test_url_only_list_items_are_not_trimmed(captured: Callable[[str], bytes]) -> None:
    raw = _contents(captured, "Citrine Prime Access")
    (run,) = [r for r in _link_runs(raw) if len(r) >= 4]
    # The same links as bullets.
    as_list = raw.replace(
        "\n".join(run), "[list]\n" + "\n".join(f"[*]{u}" for u in run) + "\n[/list]"
    )
    assert as_list != raw
    out = bbcode_to_html(as_list)
    assert "more link" not in out and all(f"<li>{u}</li>" in out for u in run)


def test_the_other_items_are_untouched_by_the_link_rule(
    captured: Callable[[str], bytes],
) -> None:
    for title, excerpt in _full_items(captured).items():
        if title != "Warframe Black Friday Sale 2026":
            assert "more link" not in excerpt, title


def test_the_alienware_giveaway_is_excluded_by_the_shipped_defaults(
    captured: Callable[[str], bytes],
) -> None:
    keywords = NewsSettings().exclude_title_keywords
    assert "alienware" in keywords
    result = parse_steam_news(captured(CAPTURE), "steam")
    reasons = {i.title: exclusion_reason(i.title, keywords) for i in result.items}
    assert reasons["Warframe Iceblade of Narin x Alienware"] == "alienware"
    assert {t: r for t, r in reasons.items() if r} == EXPECTED
