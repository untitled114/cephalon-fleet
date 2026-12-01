import html
import json
import re
from datetime import UTC, datetime

from amir.news.canonical import canonicalize_url
from amir.news.model import FeedParseError, NewsItem, ParseResult
from amir.publishing.sanitize import structured_excerpt

__all__ = ["FeedParseError", "bbcode_to_html", "parse_steam_news"]

_ANNOUNCEMENTS_FEED = "steam_community_announcements"

# An image's path, bare, between its tags or inside one (`[img src="..."]`): never past a bracket.
_CLAN_IMAGE = re.compile(r"\{STEAM_CLAN_IMAGE\}[^\s\[\]]*")
# A tag never spans a bracket, so one left-to-right scan is linear however many tags are open. A
# bracket after a backslash is text.
_TOKEN = re.compile(r"\\\[|\[(/?)([A-Za-z*][A-Za-z0-9*]*+)[^\[\]]*\]|(?:[^\[\\]|\\(?!\[))+|\[")
_LINK_RUN = re.compile(r"(?:<p>https?://[^\s<]+</p>){4,}")
_KEPT_LINKS = 2
_MEDIA = {"img", "previewyoutube"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _trim_links(run: re.Match[str]) -> str:
    """A run of lines that are only URLs keeps its first few; the rest become a count."""
    links = re.findall(r"<p>.*?</p>", run.group())
    more = len(links) - _KEPT_LINKS
    return "".join(links[:_KEPT_LINKS]) + f"<p>({more} more links in the announcement)</p>"


class _Blocks:
    def __init__(self) -> None:
        self.out: list[str] = []
        self.kind = "p"
        self.bold = False
        self.parts: list[tuple[str, bool]] = []
        self.in_list = False

    def flush(self) -> None:
        parts, kind = self.parts, self.kind
        self.parts, self.kind, self.bold = [], "p", False
        if not "".join(t for t, _ in parts).strip():
            return
        if kind == "li":
            if not self.in_list:
                self.out.append("<ul>")
                self.in_list = True
        elif self.in_list:
            self.out.append("</ul>")
            self.in_list = False
        if kind in _HEADINGS:
            body = "".join(t for t, _ in parts).strip()
            self.out.append(f"<{kind}><b>{body}</b></{kind}>")
            return
        body = "".join(f"<b>{t}</b>" if bold and t.strip() else t for t, bold in parts).strip()
        self.out.append(f"<li>{body}</li>" if kind == "li" else f"<p>{body}</p>")

    def start(self, kind: str) -> None:
        self.flush()
        self.kind = kind

    def paragraph(self) -> None:
        """One begins or ends. One that begins a bullet or a heading is that."""
        if "".join(t for t, _ in self.parts).strip():
            self.flush()

    def text(self, value: str) -> None:
        lines = value.split("\n")
        for index, line in enumerate(lines):
            if index:
                self.flush()
            if line:
                self.parts.append((line, self.bold))

    def done(self) -> str:
        self.flush()
        if self.in_list:
            self.out.append("</ul>")
        return _LINK_RUN.sub(_trim_links, "".join(self.out))


def bbcode_to_html(text: str) -> str:
    """Steam BBCode as the small HTML `structured_excerpt` reads: headings, bold, bullets and
    paragraphs. Links keep their text; every other tag and image is dropped. One linear scan:
    a heading is its own block wherever it stands, and an unclosed tag ends at its line."""
    blocks = _Blocks()
    after_image = False
    for match in _TOKEN.finditer(_CLAN_IMAGE.sub("", html.escape(text, quote=False))):
        closing, name = match.group(1), (match.group(2) or "").lower()
        if not name:
            value = "[" if match.group() == "\\[" else match.group()
            if after_image:
                # An image's or video's own URL ends at its closing tag or, unclosed, at its line.
                value = value[value.index("\n") :] if "\n" in value else ""
            blocks.text(value)
            after_image = False
            continue
        after_image = name in _MEDIA and not closing
        if name in _HEADINGS:
            blocks.flush() if closing else blocks.start(name)
        elif name == "b":
            blocks.bold = not closing
        elif name == "*" and not closing:
            blocks.start("li")
        elif name in {"hr", "list", "olist"}:
            blocks.flush()
        elif name == "p":
            blocks.paragraph()
    return blocks.done()


def _published(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def parse_steam_news(data: bytes, source_id: str) -> ParseResult:
    try:
        payload = json.loads(data)
    except ValueError as exc:
        raise FeedParseError(f"body is not JSON: {exc}") from exc
    appnews = payload.get("appnews") if isinstance(payload, dict) else None
    newsitems = appnews.get("newsitems") if isinstance(appnews, dict) else None
    if not isinstance(newsitems, list):
        raise FeedParseError("missing appnews.newsitems")
    result = ParseResult()
    for index, item in enumerate(newsitems):
        if not isinstance(item, dict) or item.get("feedname") != _ANNOUNCEMENTS_FEED:
            continue
        gid = str(item.get("gid") or "").strip()
        title = str(item.get("title") or "").strip()
        if not gid:
            result.problems.append(f"item {index}: missing gid, skipped")
            continue
        if not title:
            result.problems.append(f"item {index}: missing title, skipped")
            continue
        url = str(item.get("url") or "").strip()
        published_at = _published(item.get("date"))
        if published_at is None:
            result.problems.append(f"item {index}: missing or invalid date")
        result.items.append(
            NewsItem(
                source_id=source_id,
                external_id=gid,
                title=title,
                url=url,
                canonical_url=canonicalize_url(url),
                published_at=published_at,
                excerpt=structured_excerpt(bbcode_to_html(str(item.get("contents") or ""))),
                category="Announcement",
                author=item.get("author") or None,
            )
        )
    return result
