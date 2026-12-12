"""The opening of an article on warframe.com, as a card's text."""

import re

from amir.publishing.sanitize import plain_text, structured_excerpt

_SCRIPT = re.compile(r"<script\b.*?</script>", re.S | re.I)
_PARAGRAPH = re.compile(r"<p\b.*?</p>", re.S | re.I)
_IMAGE_DESCRIPTION = "Image Description:"


def article_excerpt(data: bytes, start: str, end: str, title: str) -> str:
    """The article between the `start` marker and the next `end` marker, as headings, bullets and
    paragraphs, whole lines within the forum excerpt's length. An image's description and a line
    repeating the title are left out: the card shows the title already. "" without `start`."""
    page = _SCRIPT.sub("", data.decode("utf-8", errors="replace"))
    begin = page.find(start)
    if begin < 0:
        return ""
    stop = page.find(end, begin)
    article = page[begin : stop if stop > 0 else len(page)]

    def kept(match: re.Match[str]) -> str:
        text = plain_text(match.group(0))
        if text.startswith(_IMAGE_DESCRIPTION) or text.casefold() == title.casefold():
            return ""
        return match.group(0)

    return structured_excerpt(_PARAGRAPH.sub(kept, article))
