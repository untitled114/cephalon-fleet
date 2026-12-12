import json
import re
import tomllib
from pathlib import Path

import pytest

from amir.config import ConfigError, default_config_path, load_settings
from amir.config.settings import (
    AlertsSettings,
    CyclesSettings,
    DiscordSettings,
    RotationsSettings,
    Settings,
    VoiceSettings,
)
from amir.cycles.model import NEXT_STATE

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "amir.example.toml"
README = EXAMPLE.parents[1] / "README.md"
ENV = {"DISCORD_TOKEN": "t"}


def write_variant(tmp_path: Path, old: str, new: str) -> Path:
    text = EXAMPLE.read_text(encoding="utf-8")
    assert old in text
    path = tmp_path / "amir.toml"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return path


def write_settings(tmp_path: Path, section: str, *lines: str) -> Path:
    """The example with keys of one section set by `lines`; a key it lacks is added."""
    head, body = EXAMPLE.read_text(encoding="utf-8").split(f"[{section}]\n", 1)
    for line in lines:
        key = re.escape(line.split(" ")[0])
        body, count = re.subn(rf"(?m)^{key} = .*$", lambda _, new=line: new, body, count=1)
        body = body if count else f"{line}\n{body}"
    path = tmp_path / "amir.toml"
    path.write_text(f"{head}[{section}]\n{body}", encoding="utf-8")
    return path


def test_example_config_loads():
    settings = load_settings(EXAMPLE, ENV)
    assert settings.publishing.enabled is False
    assert settings.voice.queue_capacity == 5
    assert [s.id for s in settings.news.sources] == [
        "forum-pc-updates",
        "patch-notes-pc",
        "steam-announcements",
        "news-en",
        "ingame-news",
    ]
    assert settings.cycles.durations["warm"] == 400
    assert settings.token.get_secret_value() == "t"


def test_greetings_play_about_as_loud_as_the_owners_clip():
    # -20 LUFS sounded a little low. -16 LUFS plays the clip (measured
    # -16.4 LUFS, true peak +0.07 dBTP) about 4 dB louder, close to its own level, with only
    # its loudest syllable held at -1.5 dBTP; it stays one even gain over the whole clip.
    assert VoiceSettings().audio_filter == "loudnorm=I=-16:TP=-1.5:LRA=11"


def test_publishing_defaults_off_when_section_missing(tmp_path):
    path = write_variant(tmp_path, "[publishing]\nenabled = false", "")
    assert load_settings(path, ENV).publishing.enabled is False


@pytest.mark.parametrize(
    "env", [{}, {"DISCORD_TOKEN": ""}, {"DISCORD_TOKEN": "   "}, {"DISCORD_TOKEN": " \t\n"}]
)
def test_missing_token_names_variable(env):
    with pytest.raises(ConfigError) as exc:
        load_settings(EXAMPLE, env)
    assert "DISCORD_TOKEN" in " ".join(exc.value.problems)


def test_whitespace_token_is_not_echoed():
    with pytest.raises(ConfigError) as exc:
        load_settings(EXAMPLE, {"DISCORD_TOKEN": "   "})
    assert "'   '" not in " ".join(exc.value.problems)
    assert "'unset'" not in " ".join(exc.value.problems)


def test_token_is_stripped():
    settings = load_settings(EXAMPLE, {"DISCORD_TOKEN": "  abc.def.ghi \n"})
    assert settings.token.get_secret_value() == "abc.def.ghi"


def test_invalid_value_reports_dotted_path(tmp_path):
    path = write_variant(tmp_path, "queue_capacity = 5", "queue_capacity = 0")
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    assert any("voice.queue_capacity" in p for p in exc.value.problems)


def test_unknown_key_rejected(tmp_path):
    path = write_variant(tmp_path, "[voice]\n", "[voice]\ntypo = 1\n")
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    assert any("voice.typo" in p for p in exc.value.problems)


def test_nested_source_error_path_and_no_values_leak(tmp_path):
    path = write_variant(tmp_path, 'kind = "forum_rss"', 'kind = "hunter2-secret"')
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    joined = " ".join(exc.value.problems)
    assert "news.sources.0.kind" in joined
    assert "hunter2-secret" not in joined


def test_token_in_toml_rejected_without_leaking(tmp_path):
    path = tmp_path / "amir.toml"
    path.write_text('token = "abc.def.ghi"\n' + EXAMPLE.read_text(encoding="utf-8"), "utf-8")
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    problems = exc.value.problems
    assert any(p.startswith("token:") for p in problems)
    assert "abc.def.ghi" not in " ".join(problems)


def test_token_never_in_repr():
    settings = load_settings(EXAMPLE, {"DISCORD_TOKEN": "abc.def.ghi"})
    assert "abc.def.ghi" not in repr(settings)
    assert "abc.def.ghi" not in str(settings)


def test_missing_runtime_ids():
    assert load_settings(EXAMPLE, ENV).missing_runtime_ids() == [
        "discord.guild_id",
        "discord.voice_channel_id",
        "discord.news_channel_id",
        "discord.cycles_channel_id",
        "discord.voice_log_channel_id",
    ]


def test_missing_runtime_ids_shrinks_when_set(tmp_path):
    path = write_variant(tmp_path, "guild_id = 0", "guild_id = 42")
    assert "discord.guild_id" not in load_settings(path, ENV).missing_runtime_ids()


def test_settings_are_frozen():
    settings = load_settings(EXAMPLE, ENV)
    with pytest.raises(ValueError):
        settings.publishing.enabled = True


def test_missing_file_and_bad_toml(tmp_path):
    with pytest.raises(ConfigError) as missing:
        load_settings(tmp_path / "nope.toml", ENV)
    bad = tmp_path / "bad.toml"
    bad.write_text("[voice\n", encoding="utf-8")
    with pytest.raises(ConfigError) as invalid:
        load_settings(bad, ENV)
    unreadable = tmp_path / "dir.toml"
    unreadable.mkdir()  # a directory where the file should be
    with pytest.raises(ConfigError) as not_a_file:
        load_settings(unreadable, ENV)

    for error, name in ((missing, "nope.toml"), (invalid, "bad.toml"), (not_a_file, "dir.toml")):
        text = " ".join(error.value.problems)
        assert name in text  # the file's name, so the operator knows which file
        assert str(tmp_path) not in text  # never where it lives


def test_default_config_path():
    assert default_config_path({}) == Path("config/amir.toml")
    assert default_config_path({"AMIR_CONFIG": "x/y.toml"}) == Path("x/y.toml")


def test_non_positive_cycle_duration_rejected(tmp_path):
    path = write_variant(tmp_path, "warm = 400", "warm = 0")
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    assert any("cycles.durations" in p and "warm" in p for p in exc.value.problems)


def test_alerts_are_off_until_the_owner_turns_them_on():
    assert load_settings(EXAMPLE, ENV).alerts == AlertsSettings(
        enabled=False,
        tags=["LotusGift"],
        include_untagged=True,
        event_tags=["JadeShadows", "RoadToTauEvent", "WaterFight"],
        unknown_min_run_hours=12,
        unknown_weekly_sets=5,
        last_call_hours=24,
        last_call_min_run_hours=72,
        last_call_until_hours=1,
        late_min_hours=1,
        requeue_hours=1,
        search_limit=200,
        edit_give_up_days=7,
    )


@pytest.mark.parametrize(
    "line",
    [
        "last_call_hours = -1",
        "late_min_hours = -1",
        "requeue_hours = 0",
        "search_limit = 0",
        "edit_give_up_days = 0",
        "requeue_minutes = 5",
        'tags = [""]',
        'tags = ["LotusGift", "  "]',
        'event_tags = [""]',
        "unknown_min_run_hours = 0",
        "unknown_min_run_hours = 9000",
        "unknown_weekly_sets = 0",
    ],
)
def test_alert_settings_that_make_no_sense_are_refused(tmp_path, line):
    """A requeue every 0 hours would be a new post on every poll."""
    path = write_settings(tmp_path, "alerts", line)
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    assert any(line.split(" ")[0] in p and p.startswith("alerts.") for p in exc.value.problems)


def test_alert_tags_are_taken_without_the_blanks_around_them(tmp_path):
    path = write_settings(tmp_path, "alerts", 'tags = [" A "]')
    assert load_settings(path, ENV).alerts.tags == ["A"]


def test_event_tags_are_taken_without_the_blanks_around_them():
    assert AlertsSettings(event_tags=["B ", "C"]).event_tags == ["B", "C"]


@pytest.mark.parametrize("until,ok", [(24, True), (25, False)])
def test_a_last_call_window_that_ends_before_it_starts_is_refused(tmp_path, until, ok):
    path = write_settings(tmp_path, "alerts", f"last_call_until_hours = {until}")
    if ok:
        assert load_settings(path, ENV).alerts.last_call_until_hours == until
        return
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    (problem,) = exc.value.problems
    assert problem.startswith("alerts: ")
    assert "last_call_until_hours" in problem and "last_call_hours" in problem


def test_rotations_are_off_until_the_owner_turns_them_on():
    assert load_settings(EXAMPLE, ENV).rotations == RotationsSettings(
        enabled=False, wait_minutes=60, late_min_hours=1, requeue_hours=1, search_limit=200
    )


@pytest.mark.parametrize(
    "line",
    [
        "wait_minutes = -1",
        "late_min_hours = -1",
        "requeue_hours = 0",
        "search_limit = 0",
        "wait_hours = 1",
        "acrithis_poll_minutes = 14",
        "acrithis_poll_minutes = 1441",
        "acrithis_settle_minutes = -1",
        "acrithis_settle_minutes = 1441",
        "acrithis_min_known = 0",
        "acrithis_min_known = 6",
    ],
)
def test_rotation_settings_that_make_no_sense_are_refused(tmp_path, line):
    path = write_settings(tmp_path, "rotations", line)
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    (problem,) = exc.value.problems
    assert problem.startswith(f"rotations.{line.split(' ')[0]}: ")


@pytest.mark.parametrize("late_hours", [0, 1, 167])
@pytest.mark.parametrize("short_of_a_week,ok", [(1, True), (0, False), (-1, False)])
def test_the_wait_ends_before_the_weeks_last_hours(tmp_path, late_hours, short_of_a_week, ok):
    """Otherwise a week without Teshin would wait until it is too late to post it."""
    minutes = 7 * 24 * 60 - 60 * late_hours - short_of_a_week
    lines = f"wait_minutes = {minutes}", f"late_min_hours = {late_hours}"
    path = write_settings(tmp_path, "rotations", *lines)
    if ok:
        assert load_settings(path, ENV).rotations.wait_minutes == minutes
        return
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    (problem,) = exc.value.problems
    assert problem.startswith("rotations: ")
    assert "wait_minutes" in problem and "late_min_hours" in problem


def test_settings_default_off_and_round_trip_the_example():
    """The example has every key of the two sections, at its default and with a comment."""
    text = EXAMPLE.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    defaults = {"alerts": AlertsSettings(), "rotations": RotationsSettings()}
    for section, settings in defaults.items():
        assert settings.enabled is False
        assert data[section] == settings.model_dump(), section
        lines = text.split(f"[{section}]\n", 1)[1].split("\n\n", 1)[0].splitlines()
        assert [line.split(" ")[0] for line in lines] == list(settings.model_dump())
        for line in lines:
            assert re.search(r" # \S", line), line
    assert data["discord"]["rotations_channel_id"] == 0

    loaded = load_settings(EXAMPLE, ENV)
    assert (loaded.alerts, loaded.rotations) == (defaults["alerts"], defaults["rotations"])
    assert loaded.discord == DiscordSettings()


def test_the_rotations_channel_is_not_required(tmp_path):
    path = write_settings(tmp_path, "discord", "rotations_channel_id = 42")

    assert load_settings(path, ENV).discord.rotations_channel_id == 42
    assert "discord.rotations_channel_id" not in load_settings(EXAMPLE, ENV).missing_runtime_ids()


def test_a_negative_rotations_channel_is_refused(tmp_path):
    path = write_settings(tmp_path, "discord", "rotations_channel_id = -1")
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    (problem,) = exc.value.problems
    assert problem.startswith("discord.rotations_channel_id: ")


def test_duplicate_source_id_rejected(tmp_path):
    path = write_variant(tmp_path, 'id = "steam-announcements"', 'id = "forum-pc-updates"')
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    (problem,) = exc.value.problems
    assert problem.startswith("news.sources:")
    assert "unique" in problem and "2" in problem  # the entry that repeats an earlier id
    assert "forum-pc-updates" not in problem  # locations only, never values


def test_config_that_is_not_utf8_is_a_config_error(tmp_path):
    raw = EXAMPLE.read_bytes()
    marker = "· PC Update Notes".encode()  # the example's one non-ASCII character, in UTF-8
    assert marker in raw
    path = tmp_path / "latin1.toml"
    path.write_bytes(raw.replace(marker, "· PC Update Notes".encode("latin-1"), 1))
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    (problem,) = exc.value.problems
    assert "latin1.toml" in problem and "UTF-8" in problem
    assert str(tmp_path) not in problem


def toml_literal(value: object) -> str:
    """A default as the README writes it: TOML, with inline tables spaced as in the example."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_literal(v) for v in value) + "]"
    assert isinstance(value, dict)
    return "{ " + ", ".join(f"{k} = {toml_literal(v)}" for k, v in value.items()) + " }"


def test_readme_shows_every_default():
    rows = {
        line.split("|")[1].strip(): line
        for line in README.read_text(encoding="utf-8").splitlines()
        if line.startswith("| `[")
    }
    # The five Discord IDs are required (the example leaves them 0, unset), and sources have no
    # default entries: the README says so instead of showing a default.
    required = {*load_settings(EXAMPLE, ENV).missing_runtime_ids(), "news.sources"}
    assert len(required) == 6
    for section, field in Settings.model_fields.items():
        if section == "token":
            continue
        row = rows[f"`[{section}]`"]
        for name, value in field.default:
            if f"{section}.{name}" not in required:
                assert f"`{name} = {toml_literal(value)}`" in row, f"{section}.{name}"


def test_a_partial_duviri_duration_list_is_refused(tmp_path):
    full = (
        'worlds = ["cetus", "vallis", "cambion", "duviri"]\n'
        "durations = { day = 6000, night = 3000, warm = 400, cold = 1200, fass = 6000, "
        "vome = 3000, joy = 7200, anger = 7200, envy = 7200, sorrow = 7200, fear = 7200 }"
    )
    text = EXAMPLE.read_text(encoding="utf-8")
    start = text.index("[cycles]\n") + len("[cycles]\n")
    end = text.index("\n[baro]")
    for missing in ("joy", "anger", "envy", "sorrow", "fear"):
        partial = full.replace(f" {missing} = 7200,", "").replace(f", {missing} = 7200", "")
        assert missing not in partial
        path = tmp_path / f"{missing}.toml"
        path.write_text(text[:start] + partial + "\n" + text[end:], encoding="utf-8")
        with pytest.raises(ConfigError) as exc:
            load_settings(path, ENV)
        assert any("cycles" in p and missing in p for p in exc.value.problems), missing

    path = tmp_path / "whole.toml"
    path.write_text(text[:start] + full + "\n" + text[end:], encoding="utf-8")
    assert load_settings(path, ENV).cycles.durations["fear"] == 7200


def test_the_default_durations_cover_every_mood_and_state():
    durations = CyclesSettings().durations
    for state in NEXT_STATE:
        assert durations[state] > 0, state
    assert [durations[m] for m in ("joy", "anger", "envy", "sorrow", "fear")] == [7200] * 5


def test_a_world_the_code_does_not_know_is_refused(tmp_path):
    path = write_variant(
        tmp_path,
        'worlds = ["cetus", "vallis", "cambion", "duviri"]',
        'worlds = ["cetus", "atlantis"]',
    )
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    assert any("atlantis" in p for p in exc.value.problems)


def test_the_example_config_lists_duviri_and_its_five_durations():
    cycles = load_settings(EXAMPLE, ENV).cycles
    assert "duviri" in cycles.worlds
    for mood in ("joy", "anger", "envy", "sorrow", "fear"):
        assert cycles.durations[mood] == 7200


@pytest.mark.parametrize(
    "url",
    ["http://wiki.warframe.com/w/Acrithis", "https://", "https://a b", "https://a/(b)", "wiki"],
)
def test_the_acrithis_page_is_a_plain_https_url(tmp_path, url):
    path = write_settings(tmp_path, "rotations", f'acrithis_url = "{url}"')
    with pytest.raises(ConfigError) as exc:
        load_settings(path, ENV)
    (problem,) = exc.value.problems
    assert problem.startswith("rotations.acrithis_url: ") and "https" in problem
