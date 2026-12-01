"""Render Amir's cards as a self-contained HTML page for owner approval, outside Discord.

Usage: uv run python scripts/render_previews.py [--out PATH] [--from-db DB]

Without --from-db the cards are built from the real captures of 2026-10-24 and 2026-11-30, and a
few 0.2.0 cases no feed has shown yet are injected into them, each captioned so. With --from-db, the
`previews` table of a copy of the server database is rendered instead (what Amir would have
posted while gated); the file is opened read-only and never written. Nothing is sent anywhere.
"""

import argparse
import html
import json
import re
import sqlite3
import sys
import tomllib
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO
from urllib.parse import quote
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from amir import persona  # noqa: E402
from amir.alerts.cards import (  # noqa: E402
    ShownSet,
    call_card,
    call_ended_card,
    ended_card,
    first_card,
    show,
)
from amir.alerts.sets import group  # noqa: E402
from amir.baro.cards import (  # noqa: E402
    arrival_stock,
    baro_arrival_messages,
    baro_departure_card,
    baro_warning_card,
    relay_name,
)
from amir.baro.names import ItemNameIndex  # noqa: E402
from amir.bot.commands import news_test_card  # noqa: E402
from amir.cycles.cards import cycle_card  # noqa: E402
from amir.cycles.model import roll_forward  # noqa: E402
from amir.config.settings import AlertsSettings, CyclesSettings, RotationsSettings  # noqa: E402
from amir.news.cards import news_card  # noqa: E402
from amir.news.filtering import exclusion_reason  # noqa: E402
from amir.news.forum_rss import parse_forum_rss  # noqa: E402
from amir.news.steam import parse_steam_news  # noqa: E402
from amir.publishing.sanitize import excerpt, plain_text  # noqa: E402
from amir.rotations.acrithis import Report, parse_report  # noqa: E402
from amir.rotations.cards import rotation_card, with_acrithis  # noqa: E402
from amir.worldstate.official import (  # noqa: E402
    parse_alerts,
    parse_circuit,
    parse_void_trader,
)
from amir.worldstate.wfcd import (  # noqa: E402
    parse_alert_texts,
    parse_baro_location,
    parse_cycles,
    parse_inventory_names,
    parse_item_names,
    parse_steel_path,
)

NY = ZoneInfo("America/New_York")
CAPTURED = ROOT / "tests" / "fixtures" / "captured" / "2026-10-24"
NEW = ROOT / "tests" / "fixtures" / "captured" / "2026-11-30"
CONFIG = ROOT / "config" / "amir.example.toml"
DEFAULT_OUT = ROOT / "docs" / "previews" / "cards.html"
PREVIEW_NOW = datetime(2026, 10, 25, 1, 21, tzinfo=UTC)
CAPTURE_NOTE = (
    f"Real data captured {PREVIEW_NOW.astimezone(NY):%Y-%m-%d %H:%M %Z} (Baro Ki'Teer present)."
)
STEAM_CARDS = 3
DB_LIMIT = 200  # newest rows rendered per channel, so cycle edits never crowd out news
PREVIEW_WEEK = datetime(2026, 11, 30, 0, 5, tzinfo=UTC)  # the Circuit week that began this day
NYX_SEEN = datetime(2024, 12, 13, 1, 5, tzinfo=UTC)
DAY_START = datetime(2025, 1, 31, 20, 0, tzinfo=UTC)  # the real 24-hour gift of 2025-01-31
DAY_SEEN = DAY_START + timedelta(minutes=5)
TODAY_SEEN = datetime(2026, 11, 30, 16, 50, tzinfo=UTC)  # 11:50 AM in New York
UNTAG_SEEN = datetime(2025, 1, 10, 16, 5, tzinfo=UTC)
HEADER = "Previews only. Nothing has been posted to Discord."

# ---------------------------------------------------------------- building from captures


def _sources(config: Mapping) -> dict[str, str]:
    return {s["id"]: s["label"] for s in config["news"]["sources"]}


def build_from_captures(
    captured: Path = CAPTURED, config_path: Path = CONFIG, now: datetime = PREVIEW_NOW
) -> tuple[dict[str, list[dict]], dict[str, list[str]], dict[str, list[datetime]]]:
    """Cards, text, and per-card "now" for sections whose cards post at their own moment."""
    config = tomllib.loads(config_path.read_text())
    labels = _sources(config)
    keywords = config["news"]["exclude_title_keywords"]

    forum = parse_forum_rss(
        (captured / "forum_pc_update_notes.rss.xml").read_bytes(), "forum-pc-updates"
    ).items
    newest = max((i for i in forum if i.published_at), key=lambda i: i.published_at)
    steam = parse_steam_news(
        (captured / "steam_getnewsforapp_announcements.json").read_bytes(), "steam-announcements"
    ).items
    kept = [i for i in steam if exclusion_reason(i.title, keywords) is None][:STEAM_CARDS]
    news = [news_card(newest, source_label=labels["forum-pc-updates"]).to_dict()]
    news += [news_card(i, source_label=labels["steam-announcements"]).to_dict() for i in kept]

    wfcd = (captured / "wfcd_pc_baro_present.json").read_bytes()
    visit = parse_void_trader((captured / "official_worldstate_baro_present.json").read_bytes())
    if visit is None:
        raise SystemExit("the capture holds no Baro visit")
    location = relay_name(visit.node, parse_baro_location(wfcd), visit.activation)
    index = ItemNameIndex(parse_item_names((captured / "wfcd_items_names.json").read_bytes()))
    stock = arrival_stock(visit, index, parse_inventory_names(wfcd))
    arrival = [c for msg in baro_arrival_messages(visit, location, stock) for c in msg]
    baro = [baro_warning_card(visit, location), *arrival, baro_departure_card(visit, location)]

    # Each Baro card is posted at its own milestone, so its relative times read as then.
    warn_hours = config["baro"]
    nows = {
        "Baro Ki'Teer": [
            visit.activation - timedelta(hours=warn_hours["warn_before_arrival_hours"]),
            *[visit.activation] * len(arrival),
            visit.expiry - timedelta(hours=warn_hours["warn_before_departure_hours"]),
        ]
    }

    durations = config["cycles"]["durations"]
    snaps, errors = parse_cycles(wfcd)
    if errors:
        raise SystemExit("the capture's cycles are incomplete: " + "; ".join(errors))
    cycles = [cycle_card(roll_forward(snap, now, durations)).to_dict() for snap in snaps.values()]

    cards = {
        "News": news,
        "Baro Ki'Teer": [c.to_dict() for c in baro],
        "Open-world cycles": cycles,
        "/amir news test": [news_test_card().to_dict()],
    }
    text = {
        "Voice log": [
            persona.voice_join_line("@member", "#Warframe"),
            persona.voice_leave_line("@member", "#Warframe"),
        ]
    }
    return cards, text, nows


def _gifts(
    name: str,
    now: datetime,
    *,
    texts: Mapping | None = None,
    index: ItemNameIndex,
    nth: int = 0,
    start: datetime | None = None,
) -> list[ShownSet]:
    """The real sets of one captured alert file as the posts show them, in the settings'
    defaults (event alerts stay out)."""
    settings = AlertsSettings()
    alerts, _ = parse_alerts((NEW / name).read_bytes())
    found = group(alerts, now, tags=settings.tags, include_untagged=settings.include_untagged)
    return [show(f, texts or {}, index, nth=nth) for f in found if start in (None, f.activation)]


# Made up: no feed has shown any of these (tests/alerts/test_unfamiliar.py has the same ones).
TAU_TAG = "TauSteelEssenceAlert"
TAU_PARTS = (
    ("/Lotus/Types/Items/Tau/LashaliBloom", "TauNode12", "MT_RACKET"),
    (
        "/Lotus/Types/Recipes/WarframeRecipes/FornaxHelmetBlueprint",
        "FornaxHub1",
        "MT_CONVOY_DEFENSE",
    ),
)


def _unfamiliar(captured: Path, index: ItemNameIndex) -> ShownSet:
    """Today's 14-day set with everything in it replaced by something nobody knows (injected)."""
    doc = json.loads((captured / "official_alerts_today.json").read_bytes())
    doc["Alerts"] = doc["Alerts"][: len(TAU_PARTS)]
    for entry, (item, node, mission) in zip(doc["Alerts"], TAU_PARTS, strict=True):
        info = entry["MissionInfo"]
        entry["Tag"], info["location"], info["missionType"] = TAU_TAG, node, mission
        info["missionReward"]["countedItems"][0]["ItemType"] = item
    settings = AlertsSettings()
    alerts, _ = parse_alerts(json.dumps(doc).encode())
    (found,) = group(
        alerts,
        TODAY_SEEN,
        tags=settings.tags,
        include_untagged=settings.include_untagged,
        event_tags=settings.event_tags,
        unknown_min_run=timedelta(hours=settings.unknown_min_run_hours),
    )
    return show(found, {}, index, nth=0)


def _acrithis_report(captured: Path) -> Report:
    """The wiki's page as read on 2026-11-30, with what its server said with it."""
    return parse_report(
        (captured / "wiki_acrithis_current_offerings.html").read_bytes(),
        last_modified="Mon, 30 Nov 2026 01:17:32 GMT",
        read=TODAY_SEEN,
    )


def build_new_cards(
    captured: Path = NEW,
) -> tuple[dict[str, list[dict]], dict[str, list[datetime]], dict[str, list[str]]]:
    """The cards of Amir 0.2.0, from the real captures of 2026-11-30 (and the injected cases,
    captioned so), each with the moment it would post (so its relative times read as then) and a
    plain caption."""
    cards: dict[str, list[dict]] = {}
    nows: dict[str, list[datetime]] = {}
    captions: dict[str, list[str]] = {}

    def add(section: str, card, when: datetime, caption: str) -> None:
        cards.setdefault(section, []).append(card.to_dict())
        nows.setdefault(section, []).append(when)
        captions.setdefault(section, []).append(caption)

    durations = CyclesSettings().durations
    records = json.loads((captured / "wfcd_duviri_live.json").read_bytes())["records"]
    for rec in records:
        body = json.dumps({"duviriCycle": rec["duviriCycle"]}).encode()
        snap = parse_cycles(body, worlds=["duviri"])[0]["duviri"]
        when = snap.expiry - timedelta(seconds=durations[snap.state]) + timedelta(minutes=1)
        add(
            "Duviri",
            cycle_card(roll_forward(snap, when, durations)),
            when,
            f"Mood: {rec['mood']}. Posts (as an edit of the one Duviri card) when the mood "
            "changes, about every two hours.",
        )

    index = ItemNameIndex(parse_item_names((captured / "items_alert_names.json").read_bytes()))
    week = parse_circuit((captured / "circuit_2026-11-30.json").read_bytes(), PREVIEW_WEEK)
    steel = parse_steel_path((captured / "wfcd_steelpath_2026-11-30.json").read_bytes())
    if week is None or steel is None:
        raise SystemExit("the captures hold no Circuit week or no Teshin rotation")
    wait = RotationsSettings().wait_minutes
    for steel_known, delay, label in (
        (
            None,
            wait,
            f"Without Teshin: the community feed has no Teshin part yet, so it posts {wait} "
            "minutes after the new week starts (wait_minutes), and Teshin's part is edited in "
            "if it turns up later.",
        ),
        (
            steel,
            5,
            "With Teshin: both feeds readable, so it posts a few minutes after the new week starts"
            ".",
        ),
    ):
        add(
            "This week's rotations",
            rotation_card(week, steel_known, index),
            week.activation + timedelta(minutes=delay),
            "Posts once a week (the week starts Sunday evening). " + label,
        )
    report = _acrithis_report(captured)
    settle = RotationsSettings().acrithis_settle_minutes
    add(
        "This week's rotations",
        with_acrithis(
            rotation_card(week, steel, index), report.items, RotationsSettings().acrithis_url
        ),
        report.touched + timedelta(minutes=settle),
        "With Acrithis: edited into the same post once the players' report on the wiki has stood "
        f"for {settle} minutes. This is the real report of this week.",
    )

    nyx = _gifts("official_alerts_2024-12-12_nyx.json", NYX_SEEN, index=index)[0]
    add(
        "Gift alerts: the four-gift Nyx set",
        first_card(nyx),
        nyx.activation,
        "First post: when the set is first seen, about five minutes after it starts.",
    )
    add(
        "Gift alerts: the four-gift Nyx set",
        call_card(nyx),
        nyx.expiry - timedelta(hours=24),
        "Last call: 24 hours before it ends (only for sets that run more than 72 hours).",
    )
    add(
        "Gift alerts: the four-gift Nyx set",
        ended_card(nyx),
        nyx.expiry + timedelta(minutes=1),
        "The ended edit: the first post is edited when the set ends.",
    )
    add(
        "Gift alerts: the four-gift Nyx set",
        call_ended_card(nyx),
        nyx.expiry + timedelta(minutes=1),
        "The ended edit of the last call: it is edited when the set ends, like the first post.",
    )

    day = _gifts("official_alerts_reward_types.json", DAY_SEEN, index=index, start=DAY_START)[0]
    add(
        "Gift alerts: a 24-hour gift",
        first_card(day),
        day.activation,
        "First post. A 24-hour set gets no last call. The shortest real set captured "
        "runs 24 hours (2025-01-31).",
    )
    add(
        "Gift alerts: a 24-hour gift",
        ended_card(day),
        day.expiry + timedelta(minutes=1),
        "The ended edit, when it ends.",
    )

    texts = parse_alert_texts((captured / "wfcd_alerts_today.json").read_bytes())
    sets = _gifts("official_alerts_today.json", TODAY_SEEN, texts=texts, index=index)
    for i, one in enumerate(sets):
        add(
            "Gift alerts: today's two real sets",
            first_card(one),
            TODAY_SEEN,
            f"Set {i + 1}, live now: would post at once when 0.2.0 starts, on this day "
            "(the real feed as read at 11:50 AM). Both sets end today, so no last call.",
        )
    first, second = sets
    add(
        "Gift alerts: two sets live at once",
        first_card(first),
        TODAY_SEEN,
        "Injected case: the set that started first keeps the plain title.",
    )
    add(
        "Gift alerts: two sets live at once",
        first_card(replace(second, nth=1)),
        TODAY_SEEN,
        "Injected case: if the second set shared a start or an end with the first, it would "
        'take the title "More from the Lotus". No two captured sets share one, so today\'s '
        "two (above) both keep the plain title.",
    )

    untagged = _gifts("official_alerts_2025-01_untagged.json", UNTAG_SEEN, index=index)[0]
    add(
        "Gift alerts: an untagged alert",
        first_card(untagged),
        untagged.activation,
        "First post of an alert the game gave no tag (real, 2025-01-10).",
    )

    unfamiliar = "Gift alerts: a set of wholly unfamiliar content"
    tau = _unfamiliar(captured, index)
    for card, when, what in (
        (first_card(tau), tau.activation, "the first post"),
        (call_card(tau), tau.expiry - timedelta(hours=24), "the last call"),
        (ended_card(tau), tau.expiry + timedelta(minutes=1), "the first post, once it has ended"),
        (
            call_ended_card(tau),
            tau.expiry + timedelta(minutes=1),
            "the last call, once it has ended",
        ),
    ):
        add(
            unfamiliar,
            card,
            when,
            "Injected case: a real set with its tag, rewards, places and missions replaced by "
            "made-up Tau-like ones nobody knows, and no community feed. What people would see "
            f"as {what}.",
        )

    add(
        "Gift alerts: a set that grew",
        first_card(replace(nyx, gifts=nyx.gifts[:2])),
        nyx.activation,
        "Injected case: the first post, when the feed listed only two gifts.",
    )
    add(
        "Gift alerts: a set that grew",
        first_card(nyx),
        nyx.activation + timedelta(minutes=30),
        "Injected case: the same post, edited when the other two gifts arrive.",
    )
    return cards, nows, captions


def build_steam_comparison(
    captured: Path = NEW,
) -> tuple[dict[str, list[dict]], dict[str, list[datetime]], dict[str, list[str]]]:
    """One full-length Steam announcement as 0.1 showed it and as 0.2.0 does."""
    data = (captured / "steam_getnewsforapp_full.json").read_bytes()
    items = parse_steam_news(data, "steam-announcements").items
    contents = {i["title"]: i["contents"] for i in json.loads(data)["appnews"]["newsitems"]}
    item = max(items, key=lambda i: len(contents[i.title]))  # the longest announcement
    raw = contents[item.title]
    old = replace(item, excerpt=excerpt(plain_text(raw)))
    label = "Official Steam announcements"
    section = "Steam announcement, in 0.1 and in 0.2.0"
    when = item.published_at or PREVIEW_NOW
    return (
        {
            section: [
                news_card(old, source_label=label).to_dict(),
                news_card(item, source_label=label).to_dict(),
            ]
        },
        {section: [when, when]},
        {
            section: [
                "In 0.1: the first lines as one run of plain text.",
                "In 0.2.0: headings, bullets and paragraphs kept, whole lines only.",
            ]
        },
    )


def open_read_only(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(Path(path).resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def build_from_db(
    path: Path, err: TextIO | None = None
) -> tuple[
    dict[str, list[dict]],
    dict[str, list[str]],
    dict[str, list[datetime]],
    dict[str, list[str]],
]:
    """Cards, text, and for each section's items (cards, then text) a "now" and a caption."""
    err = err or sys.stderr
    conn = open_read_only(path)
    try:
        rows = conn.execute(
            "SELECT id, created_at, channel, action, payload_json FROM ("
            " SELECT *, ROW_NUMBER() OVER (PARTITION BY channel ORDER BY id DESC) AS n"
            " FROM previews) WHERE n <= ? ORDER BY id DESC",
            (DB_LIMIT,),
        ).fetchall()
    finally:
        conn.close()
    cards: dict[str, list[dict]] = defaultdict(list)
    text: dict[str, list[str]] = defaultdict(list)
    card_meta: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    text_meta: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
            created = datetime.fromisoformat(row["created_at"])
            if not isinstance(payload, dict) or created.tzinfo is None:
                raise ValueError("unusable row")
        except (ValueError, TypeError):
            print(f"skipped preview row {row['id']}: unusable payload or time", file=err)
            continue
        section = f"#{row['channel']}"
        kind = "Edit of an earlier message" if row["action"] == "edit" else "New message"
        caption = (
            f"{kind} · would have been posted {_timestamp(int(created.timestamp()), 'f', created)}"
        )
        found = [c for c in payload.get("cards") or [] if isinstance(c, dict)]
        cards[section].extend(found)
        card_meta[section].extend((created, caption) for _ in found)
        if payload.get("text"):
            text[section].append(str(payload["text"]))
            text_meta[section].append((created, caption))
    nows: dict[str, list[datetime]] = {}
    captions: dict[str, list[str]] = {}
    for section in {*card_meta, *text_meta}:
        meta = [*card_meta[section], *text_meta[section]]
        nows[section] = [m[0] for m in meta]
        captions[section] = [m[1] for m in meta]
    return dict(cards), dict(text), nows, captions


# ---------------------------------------------------------------- rendering

_TOKEN = re.compile(
    r"<t:(?P<unix>-?\d+)(?::(?P<style>[a-zA-Z]))?>"
    r"|\\(?P<esc>[\\*_~`|>#\[\]()-])"
    r"|\*\*(?P<bold>.+?)(?<!\\)\*\*"
    r"|\[(?P<link>[^\[\]\n]+)\]\((?P<url>https://[^\s()<>\"]+)\)"
    r"|(?P<nl>\n)",
    re.DOTALL,
)


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def _relative(then: datetime, now: datetime) -> str:
    seconds = int((then - now).total_seconds())
    span = abs(seconds)
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        if span >= size or unit == "second":
            amount = _plural(span // size, unit)
            break
    return f"in {amount}" if seconds >= 0 else f"{amount} ago"


def _clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def _timestamp(unix: int, style: str, now: datetime) -> str:
    try:
        then = datetime.fromtimestamp(unix, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return "(invalid time)"
    local = then.astimezone(NY)
    zone = local.strftime("%Z")
    day = f"{local:%B} {local.day}, {local.year}"
    if style == "R":
        return _relative(then, now)
    if style == "t":
        return _clock(local)
    if style == "T":
        return f"{_clock(local)[:-3]}:{local:%S} {local:%p}"
    if style == "d":
        return f"{local:%m/%d/%Y}"
    if style == "D":
        return day
    if style == "f":
        return f"{day} {_clock(local)} {zone}"
    return f"{local:%A}, {day} {_clock(local)} {zone}"


def _markup(raw: str, now: datetime) -> str:
    """Discord markdown (bold, links, backslash escapes, newlines) and timestamps, as safe HTML."""
    out: list[str] = []
    pos = 0
    for m in _TOKEN.finditer(raw):
        out.append(html.escape(raw[pos : m.start()]))
        pos = m.end()
        if m["unix"] is not None:
            text = _timestamp(int(m["unix"]), m["style"] or "f", now)
            out.append(f'<span class="ts">{html.escape(text)}</span>')
        elif m["esc"] is not None:
            out.append(html.escape(m["esc"]))
        elif m["bold"] is not None:
            out.append(f"<strong>{_markup(m['bold'], now)}</strong>")
        elif m["link"] is not None:
            out.append(f'<a href="{html.escape(m["url"])}">{html.escape(m["link"])}</a>')
        else:
            out.append("<br>")
    out.append(html.escape(raw[pos:]))
    return "".join(out)


def _as_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _card_html(card: Mapping, now: datetime) -> str:
    color = card.get("color")
    color = color if isinstance(color, int) and 0 <= color <= 0xFFFFFF else 0x4F545C
    parts = [f'<div class="embed" style="border-left-color:#{color:06x}">']
    title = _markup(_as_text(card.get("title")), now)
    url = _as_text(card.get("url"))
    parts.append(f'<div class="etitle">{title}</div>')
    if url:
        parts.append(f'<div class="eurl">title links to: {html.escape(url)}</div>')
    if card.get("description"):
        parts.append(f'<div class="edesc">{_markup(_as_text(card["description"]), now)}</div>')
    fields = [f for f in card.get("fields") or [] if isinstance(f, dict)]
    if fields:
        parts.append('<div class="fields">')
        for f in fields:
            kind = "inline" if f.get("inline") is True else "block"
            parts.append(
                f'<div class="field {kind}">'
                f'<div class="fname">{_markup(_as_text(f.get("name")), now)}</div>'
                f'<div class="fvalue">{_markup(_as_text(f.get("value")), now)}</div></div>'
            )
        parts.append("</div>")
    thumb = (
        (card.get("thumbnail") or {}).get("url")
        if isinstance(card.get("thumbnail"), dict)
        else None
    )
    if thumb:
        parts.append(f'<div class="eurl">thumbnail: {html.escape(_as_text(thumb))}</div>')
    footer = (
        (card.get("footer") or {}).get("text") if isinstance(card.get("footer"), dict) else None
    )
    stamp = ""
    if card.get("timestamp"):
        try:
            when = datetime.fromisoformat(_as_text(card["timestamp"]))
            stamp = _timestamp(int(when.timestamp()), "f", now)
        except ValueError:
            stamp = ""
    foot = " · ".join(html.escape(x) for x in (_as_text(footer), stamp) if x)
    if foot:
        parts.append(f'<div class="efoot">{foot}</div>')
    parts.append("</div>")
    return "".join(parts)


_CSS = """
:root{color-scheme:dark;--bg:#313338;--panel:#2b2d31;--text:#dbdee1;--muted:#949ba4;--link:#00a8fc}
html,body{background:#313338;background:var(--bg);color:var(--text);margin:0}
body{font:15px/1.4 "gg sans","Noto Sans","Segoe UI",Helvetica,Arial,sans-serif;padding:24px 16px}
main{max-width:760px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px}
h2{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);
margin:32px 0 10px;border-bottom:1px solid #3f4147;padding-bottom:6px}
.banner{background:var(--panel);border-left:4px solid #f0b232;border-radius:4px;
padding:10px 14px;margin:12px 0}
.banner p{margin:2px 0;color:var(--muted)}
.msg{display:flex;gap:12px;margin:10px 0}
.avatar{flex:none;width:40px;height:40px;border-radius:50%;background:#5865f2;color:#fff;
display:flex;align-items:center;justify-content:center;font-weight:700}
.body{min-width:0;flex:1}
.who{font-weight:600;margin-bottom:4px}
.bot{background:#5865f2;color:#fff;font-size:10px;border-radius:3px;padding:1px 4px;
margin-left:6px;vertical-align:middle}
.embed{background:var(--panel);border-left:4px solid #4f545c;border-radius:4px;
padding:8px 16px 12px 12px;margin:0 0 6px;max-width:520px;overflow-wrap:anywhere}
.etitle{font-weight:600;font-size:16px;margin-bottom:4px}
.eurl{color:var(--link);font-size:13px;margin-bottom:4px}
.edesc{font-size:14px}
.fields{display:flex;flex-wrap:wrap;gap:8px 24px;margin-top:8px}
.field.block{flex:0 0 100%}
.field.inline{flex:0 0 calc((100% - 48px) / 3);min-width:0}
.caption{color:var(--muted);font-size:12px;margin:0 0 4px}
.fname{font-weight:600;font-size:13px}
.fvalue{font-size:14px}
.efoot{color:var(--muted);font-size:12px;margin-top:8px}
.ts{background:#4e5058;border-radius:3px;padding:0 2px}
.text{white-space:pre-wrap;overflow-wrap:anywhere}
.empty{color:var(--muted)}
"""


def _message(inner: str, caption: str = "") -> str:
    cap = f'<div class="caption">{html.escape(caption)}</div>' if caption else ""
    return (
        '<div class="msg"><div class="avatar">A</div><div class="body">'
        '<div class="who">Amir Beckett<span class="bot">BOT</span></div>'
        f"{cap}{inner}</div></div>"
    )


def render(
    cards_by_section: Mapping[str, list[dict]],
    text_by_section: Mapping[str, list[str]],
    *,
    now: datetime | None = None,
    note: str | None = None,
    nows_by_section: Mapping[str, list[datetime]] | None = None,
    captions_by_section: Mapping[str, list[str]] | None = None,
) -> str:
    """A self-contained HTML page (inline CSS, no script, no external assets).

    `now` is the default clock for relative times; `nows_by_section` gives individual cards of a
    section their own, and `captions_by_section` labels them. Both are matched by position over
    a section's items: its cards first, then its text lines.
    """
    now = now or datetime.now(UTC)
    names = [*cards_by_section, *(n for n in text_by_section if n not in cards_by_section)]
    sections = []
    for name in names:
        own = (nows_by_section or {}).get(name, [])
        caps = (captions_by_section or {}).get(name, [])
        cards = cards_by_section.get(name, [])
        lines = text_by_section.get(name, [])
        body = ""
        for i, item in enumerate([*cards, *lines]):
            when = own[i] if i < len(own) else now
            caption = caps[i] if i < len(caps) else ""
            if i < len(cards):
                body += _message(_card_html(item, when), caption)
            else:
                body += _message(f'<div class="text">{_markup(item, when)}</div>', caption)
        sections.append(
            f"<section><h2>{html.escape(name)}</h2>{body or '<p class="empty">Nothing.</p>'}"
            "</section>"
        )
    at = _timestamp(int(now.timestamp()), "f", now)
    shown = f"Times shown in America/New_York; relative times are measured from {at}"
    shown += (
        ", except cards posted at their own moment, which read as then." if nows_by_section else "."
    )
    notes = f"<p>{html.escape(note)}</p>" if note else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Amir Beckett card previews</title>"
        f"<style>{_CSS}</style></head><body><main>"
        "<h1>Amir Beckett card previews</h1>"
        f'<div class="banner"><strong>{html.escape(HEADER)}</strong>{notes}'
        f"<p>{html.escape(shown)}</p></div>"
        f"{''.join(sections)}</main></body></html>"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--from-db", type=Path, default=None, metavar="DB")
    args = parser.parse_args(argv)
    if args.from_db is not None:
        if args.out.resolve() == args.from_db.resolve():
            print(f"refusing to overwrite the database: --out is {args.from_db}", file=sys.stderr)
            return 2
        try:
            cards, text, nows, captions = build_from_db(args.from_db)
        except sqlite3.Error as exc:
            print(f"cannot read previews from {args.from_db}: {exc}", file=sys.stderr)
            return 1
        now = datetime.now(UTC)
        note = (
            f"Rendered from the previews table of {args.from_db.name}: what Amir would have posted."
        )
        page = render(
            cards, text, now=now, note=note, nows_by_section=nows, captions_by_section=captions
        )
    else:
        cards, text, nows = build_from_captures()
        captions: dict[str, list[str]] = {}
        for built in (build_new_cards(), build_steam_comparison()):
            cards, nows, captions = (
                {**cards, **built[0]},
                {**nows, **built[1]},
                {**captions, **built[2]},
            )
        page = render(
            cards,
            text,
            now=PREVIEW_NOW,
            note=CAPTURE_NOTE
            + " The cards of 0.2.0 follow, from the real captures of 2026-11-30;"
            + " a case no feed has shown yet is captioned as injected.",
            nows_by_section=nows,
            captions_by_section=captions,
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
