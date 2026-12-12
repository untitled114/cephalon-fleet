"""One poll of the real feeds through the whole bot as build_services wires it: what it queues and,
once the outbox drains, what reaches Discord (a recording stand-in). Nothing is invented."""

from datetime import UTC, datetime

from amir.bot.client import Services, build_services
from amir.config.settings import RotationsSettings
from amir.net.http import FetchResult
from amir.publishing.gate import ChannelKey
from amir.storage.repos import AlertSetRepo, PreviewRepo

from .harness import ROTATIONS_ID, TODAY, App, FakeHttpSession, MakeApp, make_settings, switched_on

LONG_SET = "LotusGift:1794855600:1796065200"  # two gifts, 14 days, until 19:00 UTC
SHORT_SET = "LotusGift:1795809600:1796068800"  # two gifts, 72 hours, until 20:00 UTC
LONG_END = datetime(2026, 11, 30, 19, 0, tzinfo=UTC)
TODAYS_KEYS = [f"alert:{LONG_SET}:first", f"alert:{SHORT_SET}:first", "rotations:1795996800"]
OURS = (ChannelKey.NEWS, ChannelKey.ROTATIONS)


async def outbox_keys(app: App) -> list[str]:
    async with app.db.conn.execute("SELECT dedup_key FROM outbox ORDER BY id") as cur:
        return [row[0] for row in await cur.fetchall()]


async def count(app: App, table: str) -> int:
    async with app.db.conn.execute(f"SELECT COUNT(*) FROM {table}") as cur:
        return (await cur.fetchone())[0]


def posts(app: App) -> list[tuple[str, ChannelKey, str]]:
    """(send or edit, channel, title) of what reached Discord outside the cycles channel."""
    found = []
    for sender in app.senders:
        for call in sender.calls:
            if call[1] in OURS and call[0] != "find_recent":
                cards = call[2] if call[0] == "send" else call[3]
                found += [(call[0], call[1], card.title) for card in cards]
    return found


async def start(services: Services) -> None:
    """What on_ready does before any worker runs."""
    await services.outbox.reconcile_inflight()
    await services.alerts.startup()
    await services.rotations.startup()


async def test_one_poll_with_both_on(make_app: MakeApp, tmp_path, ffmpeg_exe):
    settings = switched_on(make_settings(tmp_path / "on", ffmpeg_exe, publishing=True))
    app = await make_app(settings=settings)
    app.set_today()
    await start(app.services)

    await app.poll_world()

    assert app.services.worldstate.last_summary.errors == []
    assert await outbox_keys(app) == TODAYS_KEYS
    assert posts(app) == []  # queued only: the outbox posts

    await app.services.outbox.drain_once()

    assert app.sender.channel_ids[ChannelKey.ROTATIONS] == ROTATIONS_ID
    sends = [call for call in app.sender.calls if call[0] == "send" and call[1] in OURS]
    assert [(channel, text, ping) for _, channel, _, text, ping in sends] == [
        (ChannelKey.NEWS, None, None),
        (ChannelKey.NEWS, None, None),
        (ChannelKey.ROTATIONS, None, None),
    ]
    (long,), (short,), (week, descendia) = (cards for _, _, cards, _, _ in sends)
    assert (long.title, short.title) == ("From the Lotus", "From the Lotus")
    assert long.description.split("\n\n")[1:] == [
        "**Exilus Warframe Adapter**: Interception, Cinxia (Ceres)\n"
        "**2x Exilus Weapon Adapter**: Excavation, Valefor (Europa)",
        "10,000 credits come with each.",
    ]
    assert short.description.split("\n\n")[1:] == [
        "**Forma**: Survival, V Prime (Venus)\n**Exilus Weapon Adapter**: Capture, Horend (Deimos)",
        "10,000 credits come with each.",
    ]
    assert week.title == "This week's rotations"
    assert [(f.name, f.value) for f in week.fields] == [
        ("Circuit", "Excalibur, Trinity, Ember"),
        ("Steel Path Circuit", "Torid, Dual Toxocyst, Dual Ichor, Miter, Atomos"),
        ("Teshin's Steel Path reward", "3x Forma for 75 Steel Essence\nNext week: Zaw Riven Mod"),
    ]
    # Descendia's own box after it; no Archon Hunt box: that day's capture has no Archon Hunt.
    assert (descendia.title, descendia.description) == (
        "Descendia: The Precipice",
        "\n".join(RotationsSettings().descendia),
    )
    assert week.footer is None and descendia.footer == "Amir Beckett · Weekly rotations"


async def test_acrithis_is_read_and_edited_into_the_weeks_post(
    make_app: MakeApp, tmp_path, ffmpeg_exe, monkeypatch
):
    """The real page as read that evening, through the reader that on_ready starts."""
    on = switched_on(make_settings(tmp_path / "on", ffmpeg_exe, publishing=True))
    rotations = on.rotations.model_copy(update={"acrithis": True})
    app = await make_app(settings=on.model_copy(update={"rotations": rotations}))
    app.set_today()
    page = TODAY / "wiki_acrithis_current_offerings.html"
    answer = FetchResult(200, page.read_bytes(), None, "Mon, 30 Nov 2026 01:17:32 GMT", False)
    others = app.fetcher.fetch

    async def fetch(url, **kwargs):  # as the wiki's server answered, its headers included
        return answer if url == rotations.acrithis_url else await others(url, **kwargs)

    monkeypatch.setattr(app.fetcher, "fetch", fetch)
    started = {}

    def record(name, factory, **kwargs):  # nothing runs on its own: the test polls by hand
        started[name] = factory
        return True

    monkeypatch.setattr(app.services.supervisor, "start", record)
    await app.bot.on_ready()
    assert started["acrithis"] == app.services.acrithis.run
    await app.services.acrithis.poll_once()
    await app.poll_world()
    await app.services.outbox.drain_once()
    await app.poll_world()

    (edit,) = [c for c in app.sender.calls if c[0] == "edit" and c[1] is ChannelKey.ROTATIONS]
    # The week's card, edited, and its Descendia box, sent again as it was.
    card, descendia = edit[3]
    assert card.fields[-1].name == "Acrithis (reported by players)"
    assert card.fields[-1].value.startswith("Exilus Warframe Adapter\nExilus Weapon Adapter\n")
    assert card.fields[-2].name == "Teshin's Steel Path reward"
    assert descendia.title == "Descendia: The Precipice"


async def test_without_acrithis_its_page_is_never_asked_for(
    make_app: MakeApp, tmp_path, ffmpeg_exe, monkeypatch
):
    settings = switched_on(make_settings(tmp_path / "on", ffmpeg_exe, publishing=True))
    app = await make_app(settings=settings)
    app.set_today()
    started = []

    def record(name, factory, **kwargs):  # nothing runs on its own: the test polls by hand
        started.append(name)
        return True

    monkeypatch.setattr(app.services.supervisor, "start", record)
    await app.bot.on_ready()
    await app.poll_world()
    assert "worldstate" in started and "acrithis" not in started
    assert settings.rotations.acrithis_url not in app.fetcher.calls


async def test_later_polls_and_a_restart_post_nothing_more(make_app: MakeApp, tmp_path, ffmpeg_exe):
    settings = switched_on(make_settings(tmp_path / "on", ffmpeg_exe, publishing=True))
    app = await make_app(settings=settings)
    app.set_today()
    for _ in range(3):
        await app.poll_world()
        await app.services.outbox.drain_once()
        app.clock.advance(300)

    again = build_services(app.bot, settings, app.db, FakeHttpSession(), app.fetcher)
    await start(again)
    await again.outbox.drain_once()
    await again.worldstate.poll_once()
    await again.outbox.drain_once()

    assert await outbox_keys(app) == TODAYS_KEYS
    assert posts(app) == [
        ("send", ChannelKey.NEWS, "From the Lotus"),
        ("send", ChannelKey.NEWS, "From the Lotus"),
        ("send", ChannelKey.ROTATIONS, "This week's rotations"),
        ("send", ChannelKey.ROTATIONS, "Descendia: The Precipice"),  # in the same message
    ]
    app.clock.advance((LONG_END - app.clock.now()).total_seconds())
    await again.worldstate.poll_once()  # the first set's end, through the same writer
    assert posts(app)[4:] == [("edit", ChannelKey.NEWS, "From the Lotus, now ended")]


async def test_one_poll_with_both_off(make_app: MakeApp):
    """The example config's: nothing is queued, stored, previewed or posted for either."""
    app = await make_app(publishing=True)
    app.set_today()
    await start(app.services)

    await app.poll_world()
    await app.services.outbox.drain_once()

    assert app.services.worldstate.last_summary.errors == []
    assert await outbox_keys(app) == []
    assert (await count(app, "alert_sets"), await count(app, "rotation_posts")) == (0, 0)
    assert {call[1] for call in app.sender.calls} == {ChannelKey.CYCLES}
    assert app.sender.channel_ids[ChannelKey.ROTATIONS] == 0


async def test_one_poll_with_both_on_and_publishing_off(make_app: MakeApp, tmp_path, ffmpeg_exe):
    settings = switched_on(make_settings(tmp_path / "on", ffmpeg_exe))
    app = await make_app(settings=settings)
    app.set_today()

    await app.poll_world()
    await app.services.outbox.drain_once()

    assert await outbox_keys(app) == TODAYS_KEYS
    previews = [p for p in await PreviewRepo(app.db, app.clock).recent(20) if p["channel"] in OURS]
    assert [(p["channel"], p["action"], p["payload"]["cards"][0]["title"]) for p in previews] == [
        ("rotations", "send", "This week's rotations"),
        ("news", "send", "From the Lotus"),
        ("news", "send", "From the Lotus"),
    ]
    assert app.sender.calls == []


async def test_one_poll_while_baro_is_here(make_app: MakeApp, tmp_path, ffmpeg_exe):
    """The whole feeds of 2026-10-24: Baro's arrival comes first, and the three event alerts of
    that moment are in no post."""
    settings = switched_on(make_settings(tmp_path / "on", ffmpeg_exe, publishing=True))
    app = await make_app(settings=settings)

    await app.poll_world()
    await app.services.outbox.drain_once()

    keys = await outbox_keys(app)
    assert [key.split(":")[0] for key in keys] == ["baro", "rotations"]
    assert await AlertSetRepo(app.db).open() == []
    *arrival, week, archon, descendia = posts(app)
    assert {channel for _, channel, _ in arrival} == {ChannelKey.NEWS}
    assert arrival[0][2].startswith("Baro Ki'Teer has arrived at ")
    assert week == ("send", ChannelKey.ROTATIONS, "This week's rotations")
    assert archon == ("send", ChannelKey.ROTATIONS, "Archon Hunt")  # that day's: Archon Amar
    assert descendia == ("send", ChannelKey.ROTATIONS, "Descendia: The Precipice")
