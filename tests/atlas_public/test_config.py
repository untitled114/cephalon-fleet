"""Atlas's settings and watch list: read, checked and built into checks, on the test watch list
(watch.yaml). Every failure is named by its variable or field and never echoes a value; the
values that stand in for secrets are recorded hashes."""

import copy
import importlib
import re
import sys
from datetime import time, timedelta
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from atlas import config
from atlas.checks import build_checks
from atlas.checks.snapshot import Flapping
from atlas.checks.units import Restarts, WatchedUnit
from atlas.config import DEFAULT_STATE, DEFAULT_WATCH, REQUIRED, ConfigError, Settings
from atlas.runner import Confirm

from .helpers import (
    DB_USER,
    GONE,
    PASSWORD,
    TOKEN,
    changed,
    env_for,
    problems,
    settings_for,
    watch_file,
)
from .recorded import OWNER_ID, watch

LABELS = ", ".join([*watch()["owners"], "owner"])
TICK_S = watch()["timing"]["tick_s"]
UNITS_WITHIN = watch()["checks"]["units"]["within_min"]
SNAPSHOT_WITHIN = watch()["checks"]["snapshot"]["within_min"]
RESTART_WITHIN = watch()["unit_restarts"]["within_min"]
FLAP_WITHIN = watch()["container_flapping"]["within_min"]
# The test watch list's digest time left unquoted: YAML reads H:MM as a base-60 number.
_HOURS, _MINUTES = (int(part) for part in watch()["digest"]["at"].split(":"))
DIGEST_UNQUOTED = _HOURS * 60 + _MINUTES
CHECKS = ["units", "snapshot", "host", "web", "certs", "deploys"]


def raw_settings(tmp_path, data):
    """Settings from `data` written as it is (nothing in it moved under tmp_path)."""
    path = tmp_path / "raw.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return Settings.from_env(env_for(tmp_path), path)


def raw_error(tmp_path, data) -> str:
    path = tmp_path / "raw.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env_for(tmp_path), path)
    return str(err.value)


def by_name(checks):
    return {check.name: check for check in checks}


# ---- the environment ------------------------------------------------------------------


def test_settings_name_a_missing_variable_without_its_value(tmp_path):
    watch_path = watch_file(tmp_path)
    assert REQUIRED == (
        "ATLAS_DISCORD_TOKEN",
        "ATLAS_OWNER_ID",
        "ATLAS_DB_USER",
        "ATLAS_DB_PASSWORD",
    )
    for name in REQUIRED:
        for missing in (None, ""):
            with pytest.raises(ConfigError) as err:
                Settings.from_env(env_for(tmp_path, **{name: missing}), watch_path)
            text = str(err.value)
            assert f"{name} is missing" in text
            assert TOKEN not in text and PASSWORD not in text
    # a malformed owner id: a recorded hash where the integer belongs
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env_for(tmp_path, ATLAS_OWNER_ID=TOKEN), watch_path)
    assert "ATLAS_OWNER_ID must be a positive integer" in str(err.value)
    assert TOKEN not in str(err.value)
    # every problem at once, each named
    with pytest.raises(ConfigError) as err:
        Settings.from_env({"ATLAS_DB_PASSWORD": PASSWORD}, watch_path)
    assert len(err.value.problems) >= 3 and PASSWORD not in str(err.value)


def test_a_token_with_whitespace_is_malformed_and_never_echoed(tmp_path):
    text = problems(tmp_path, watch(), ATLAS_DISCORD_TOKEN=f"{TOKEN} {PASSWORD}")
    assert "ATLAS_DISCORD_TOKEN must not contain whitespace" in text
    assert TOKEN not in text and PASSWORD not in text


def test_the_settings_never_print_a_secret(tmp_path):
    settings = settings_for(tmp_path)
    assert settings.discord_token == TOKEN and settings.db_password == PASSWORD
    assert settings.owner_id == OWNER_ID and settings.db_user == DB_USER
    assert TOKEN not in repr(settings) and PASSWORD not in repr(settings)
    assert settings.db_env() == {"ATLAS_DB_USER": DB_USER, "ATLAS_DB_PASSWORD": PASSWORD}


@pytest.mark.parametrize(
    "value, shadow",
    [(None, True), ("1", True), ("on", True), ("OFF", True), ("0", False), ("off", False)]
    + [("false", False), (TOKEN, True)],
)
def test_shadow_is_on_unless_switched_off(tmp_path, value, shadow):
    assert settings_for(tmp_path, ATLAS_SHADOW=value).shadow is shadow


def test_the_watch_list_and_state_paths_come_from_the_environment_or_the_defaults(
    tmp_path, monkeypatch
):
    assert DEFAULT_WATCH.is_absolute() and DEFAULT_STATE.is_absolute()
    assert Path("/etc/atlas/watch.yaml") == DEFAULT_WATCH  # no add-on: the generic paths
    assert Path("/srv/atlas") == DEFAULT_STATE
    assert config.default_watch() == DEFAULT_WATCH
    assert config.default_state() == DEFAULT_STATE
    path = watch_file(tmp_path)
    settings = Settings.from_env(env_for(tmp_path, ATLAS_WATCH=str(path)))
    assert settings.watch_path == path and settings.state_dir == tmp_path / "state"
    monkeypatch.setattr(config, "DEFAULT_WATCH", path)  # what ATLAS_WATCH left unset reads
    assert Settings.from_env(env_for(tmp_path)).watch_path == path
    (tmp_path / "default_state").mkdir()
    monkeypatch.setattr(config, "DEFAULT_STATE", tmp_path / "default_state")
    env = env_for(tmp_path, ATLAS_STATE=None)
    assert Settings.from_env(env).state_dir == tmp_path / "default_state"


def test_a_state_folder_that_is_not_there_is_named(tmp_path):
    text = problems(tmp_path, watch(), ATLAS_STATE=str(tmp_path / TOKEN))
    assert "ATLAS_STATE must be an existing folder" in text and TOKEN not in text


def test_an_unreadable_or_broken_watch_list_names_the_variable_only(tmp_path):
    env = env_for(tmp_path)
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env, tmp_path / TOKEN)
    assert "ATLAS_WATCH: the watch list cannot be read (FileNotFoundError)" in str(err.value)
    assert TOKEN not in str(err.value)
    broken = tmp_path / "broken.yaml"
    broken.write_text(f"units:\n  - {{name: {TOKEN}\n")
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env, broken)
    assert re.search(r"ATLAS_WATCH: the watch list is not valid YAML \(line \d+\)", str(err.value))
    assert TOKEN not in str(err.value)
    listed = tmp_path / "list.yaml"
    listed.write_text(f"- {TOKEN}\n")
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env, listed)
    assert "watch list: the top level must be a mapping" in str(err.value)
    assert TOKEN not in str(err.value)


# ---- the watch list -------------------------------------------------------------------


def test_the_watch_list_reads_into_typed_entries(tmp_path):
    listed = watch()
    loaded = settings_for(tmp_path).watch
    assert loaded.units == [
        WatchedUnit(u["name"], u["owner"], u["expect_active"], u["production"])
        for u in listed["units"]
    ]
    assert loaded.units[0] == WatchedUnit("nginx", "app", True, True)
    snapshot = loaded.configured["snapshot"]
    assert snapshot.path == tmp_path / "snapshot.json"
    assert snapshot.max_age == timedelta(minutes=listed["snapshot"]["max_age_min"])
    assert snapshot.journal_over_cap_pct == listed["snapshot"]["journal_over_cap_pct"]
    assert [(c.name, c.owner, c.production) for c in loaded.containers] == [
        (c["name"], c["owner"], c["production"]) for c in listed["snapshot"]["containers"]
    ]
    assert [(u.name, u.url, u.owner, u.production) for u in loaded.configured["web"]] == [
        (u["name"], u["url"], u["owner"], u["production"]) for u in listed["urls"]
    ]
    assert [u.expect_json for u in loaded.configured["web"]] == [None, None]
    assert [(u.expect_status, u.timeout_s) for u in loaded.configured["web"]] == [
        (u["expect_status"], float(u["timeout_s"])) for u in listed["urls"]
    ]
    assert loaded.configured["host"].mounts == listed["host"]["mounts"]
    assert loaded.configured["certs"].warn_days == listed["certs"]["warn_days"]
    assert [(d.domain, d.owner, d.production) for d in loaded.configured["certs"].domains] == [
        (d["domain"], d["owner"], d["production"]) for d in listed["certs"]["domains"]
    ]
    assert loaded.configured["deploys"] == [Path(tree) for tree in listed["deploys"]["trees"]]
    rule = listed["unit_restarts"]
    assert loaded.configured["units"].restarts == Restarts(
        rule["count"], timedelta(minutes=rule["within_min"])
    )
    assert (loaded.digest.at, loaded.digest.safe_window) == (
        time(*map(int, listed["digest"]["at"].split(":"))),
        timedelta(minutes=listed["digest"]["safe_window_before_tip_min"]),
    )
    assert loaded.espn.scoreboard_url == listed["espn"]["scoreboard_url"]
    assert loaded.retention.days == listed["retention"]["days"]


class Same:
    """A value equal to another field of the watch list (a name that repeats)."""

    def __init__(self, *path):
        self.path = path


def field(*path):
    return Same(*path)


BAD_FIELDS = [
    (("units", 0, "owner"), TOKEN, "units[0].owner must be one of: {labels}"),
    (("units", 1, "production"), TOKEN, "units[1].production must be true or false"),
    (("units", 2, "colour"), TOKEN, "units[2].colour is not a known field"),
    (("units",), TOKEN, "units must be a list"),
    (("units", 0), TOKEN, "units[0] must be a mapping"),
    (("units", 5, "name"), field("units", 4, "name"), "units[5].name repeats units[4].name"),
    (("urls", 1, "name"), field("urls", 0, "name"), "urls[1].name repeats urls[0].name"),
    (("urls", 0, "url"), 7, "urls[0].url must be an http(s) URL"),
    (("urls", 0, "url"), "https://[host-1.example.invalid/", "urls[0].url must be an http(s)"),
    # the test list's own URL with its port failure-injected: not a number, out of range, zero
    (("urls", 0, "url"), "http://127.0.0.1:80OO/", "urls[0].url must be an http(s)"),
    (("urls", 0, "url"), "http://127.0.0.1:80000/", "urls[0].url must be an http(s)"),
    (("urls", 0, "url"), "http://127.0.0.1:0/", "urls[0].url must be an http(s)"),
    (("urls", 1, "url"), TOKEN, "urls[1].url must be an http(s) URL"),
    (("urls", 1, "expect_json"), TOKEN, "urls[1].expect_json must be a mapping or null"),
    (("snapshot", "max_age_min"), TOKEN, "snapshot.max_age_min must be a positive number"),
    (("snapshot", "max_age_min"), True, "snapshot.max_age_min must be a positive number"),
    (("snapshot", "path"), TOKEN, "snapshot.path must be an absolute path"),
    (
        ("snapshot", "journal_over_cap_pct"),
        100,
        "snapshot.journal_over_cap_pct must be a number above 100",
    ),
    (
        ("snapshot", "journal_over_cap_pct"),
        TOKEN,
        "snapshot.journal_over_cap_pct must be a number above 100",
    ),
    (("snapshot", "journal_over_cap_pct"), GONE, "snapshot.journal_over_cap_pct is missing"),
    (
        ("snapshot", "containers", 1, "name"),
        field("snapshot", "containers", 0, "name"),
        "snapshot.containers[1].name repeats snapshot.containers[0].name",
    ),
    (("host", "disk_warn_pct"), 95, "host.disk_warn_pct must not exceed host.disk_crit_pct"),
    (("host", "mem_warn_pct"), 101, "host.mem_warn_pct must be a percentage"),
    (("certs", "crit_days"), 31, "certs.crit_days must not exceed certs.warn_days"),
    (("certs", "domains", 0, "domain"), 7, "certs.domains[0].domain must be text"),
    (
        ("certs", "domains", 1, "domain"),
        field("certs", "domains", 0, "domain"),
        "certs.domains[1].domain repeats certs.domains[0].domain",
    ),
    (("certs",), TOKEN, "certs must be a mapping"),
    (
        ("espn", "season_url"),
        "https://host-3.example.invalid/{year}",
        "espn.season_url must name {year} and {kind}",
    ),
    (("deploys", "trees", 0), TOKEN, "deploys.trees[0] must be an absolute path"),
    (("digest", "at"), DIGEST_UNQUOTED, "digest.at must be a quoted HH:MM time"),
    (("digest", "at"), TOKEN, "digest.at must be a quoted HH:MM time"),
    (("digest",), GONE, "digest is missing"),
    (("unit_restarts",), GONE, "unit_restarts is missing"),
    (("unit_restarts", "count"), 0, "unit_restarts.count must be a whole number of 1 or more"),
    (("unit_restarts", "count"), TOKEN, "unit_restarts.count must be a whole number of 1"),
    (
        ("unit_restarts", "within_min"),
        UNITS_WITHIN - 1,
        "unit_restarts.within_min must be at least the units check's confirm window "
        "(checks.units.within_min)",
    ),
    (("nonesuch",), {}, "nonesuch is not a known field"),
]


@pytest.mark.parametrize("path, value, message", BAD_FIELDS)
def test_a_bad_watch_field_is_named_without_its_value(tmp_path, path, value, message):
    if isinstance(value, Same):
        node = watch()
        for step in value.path:
            node = node[step]
        value = node
    text = problems(tmp_path, changed(path, value))
    expected = message.replace("{labels}", LABELS)
    assert f"watch list: {expected}" in text
    assert TOKEN not in text


def test_the_same_tree_twice_is_named(tmp_path):
    trees = watch()["deploys"]["trees"]
    text = problems(tmp_path, changed(("deploys", "trees"), [trees[0], trees[0]]))
    assert "watch list: deploys.trees[1] repeats" in text


# ---- the checks the watch list builds ---------------------------------------------------


def test_the_watch_list_builds_every_check(tmp_path):
    settings = settings_for(tmp_path)

    def clock():  # a check's clock, never read here
        return None

    checks = build_checks(settings, clock=clock)
    assert [c.name for c in checks] == CHECKS
    listed, found, loaded = watch(), by_name(checks), settings.watch
    assert found["units"].units == loaded.units
    assert found["units"].restarts == loaded.configured["units"].restarts
    assert found["units"].clock is clock
    snapshot = found["snapshot"]
    assert (snapshot.path, snapshot.max_age, snapshot.journal_over_cap_pct) == (
        tmp_path / "snapshot.json",
        timedelta(minutes=listed["snapshot"]["max_age_min"]),
        listed["snapshot"]["journal_over_cap_pct"],
    )
    assert snapshot.containers == loaded.containers and snapshot.clock is clock
    assert snapshot.flapping == loaded.configured["snapshot"].flapping
    host = found["host"]
    assert (host.mounts, host.disk_warn_pct, host.disk_crit_pct, host.mem_warn_pct) == (
        listed["host"]["mounts"],
        listed["host"]["disk_warn_pct"],
        listed["host"]["disk_crit_pct"],
        listed["host"]["mem_warn_pct"],
    )
    assert found["web"].urls == loaded.configured["web"]
    certs = found["certs"]
    assert (certs.warn_days, certs.crit_days, certs.clock) == (
        listed["certs"]["warn_days"],
        listed["certs"]["crit_days"],
        clock,
    )
    assert found["deploys"].state_path == settings.state_dir / "deploys.json"
    assert found["deploys"].trees == loaded.configured["deploys"]


def test_each_check_says_whether_it_watches_production(tmp_path):
    """A check that watches production cannot be blind quietly; the others report a read
    failure as a warning."""
    found = by_name(build_checks(settings_for(tmp_path), clock=lambda: None))
    assert {name: check.watches_production for name, check in found.items()} == {
        "units": True,
        "snapshot": True,
        "host": True,
        "web": True,
        "certs": False,
        "deploys": False,
    }
    # units and URLs say so from their entries: none of them production, none watched
    data = watch()
    for entry in data["units"] + data["urls"]:
        entry["production"] = False
    quiet = by_name(build_checks(settings_for(tmp_path, data), clock=lambda: None))
    assert not quiet["units"].watches_production and not quiet["web"].watches_production


def test_any_other_failure_reading_the_watch_list_is_named_not_a_crash(tmp_path):
    at = watch()["digest"]["at"]
    text = watch_file(tmp_path).read_text().replace(f"at: {at}", "at: !!timestamp 2026-02-30")
    assert "!!timestamp" in text  # the digest time, failure-injected to an impossible date
    path = tmp_path / "tagged.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env_for(tmp_path), path)
    assert str(err.value) == "ATLAS_WATCH: the watch list could not be read (ValueError)"


# ---- container flapping ------------------------------------------------------------------


def test_the_flapping_rule_reads_a_share_and_a_window(tmp_path):
    listed = watch()["container_flapping"]
    rule = Flapping(Fraction(listed["down_share"]), timedelta(minutes=listed["within_min"]))
    assert settings_for(tmp_path).watch.configured["snapshot"].flapping == rule
    decimal = changed(("container_flapping", "down_share"), 0.4)
    assert settings_for(tmp_path, decimal).watch.configured["snapshot"].flapping.share == Fraction(
        2, 5
    )
    found = by_name(build_checks(settings_for(tmp_path), clock=lambda: None))
    assert found["snapshot"].flapping == rule


@pytest.mark.parametrize(
    "path, value, message",
    [
        (("container_flapping",), GONE, "container_flapping is missing"),
        (("container_flapping", "down_share"), 0, "container_flapping.down_share must be a share"),
        (("container_flapping", "down_share"), "4/3", "container_flapping.down_share must be a"),
        (("container_flapping", "down_share"), "1/0", "container_flapping.down_share must be a"),
        (("container_flapping", "down_share"), TOKEN, "container_flapping.down_share must be a"),
        (("container_flapping", "down_share"), True, "container_flapping.down_share must be a"),
        (
            ("container_flapping", "within_min"),
            SNAPSHOT_WITHIN - 1,
            "container_flapping.within_min must be at least the snapshot check's confirm window "
            "(checks.snapshot.within_min)",
        ),
        (("container_flapping", "within_min"), TOKEN, "container_flapping.within_min must be a"),
    ],
)
def test_a_bad_flapping_field_is_named_without_its_value(tmp_path, path, value, message):
    text = problems(tmp_path, changed(path, value))
    assert f"watch list: {message}" in text and TOKEN not in text


# ---- how each check runs, and Atlas's own pace --------------------------------------------


def test_the_pace_of_every_check_and_of_atlas_is_the_watch_lists(tmp_path):
    listed = watch()
    loaded = settings_for(tmp_path).watch
    assert list(loaded.checks) == CHECKS
    for name, pace in loaded.checks.items():
        entry = listed["checks"][name]
        assert pace.interval == timedelta(minutes=entry["every_min"])
        assert pace.confirm == Confirm(entry["failures"], timedelta(minutes=entry["within_min"]))
    timing, entry = loaded.timing, listed["timing"]
    assert (timing.tick, timing.cut_off, timing.send_every) == (
        timedelta(seconds=entry["tick_s"]),
        timedelta(seconds=entry["cut_off_s"]),
        timedelta(seconds=entry["send_every_s"]),
    )
    read = entry["fact_read"]
    assert timing.fact_read == Confirm(read["failures"], timedelta(minutes=read["within_min"]))
    assert timing.restart_backoff == tuple(timedelta(seconds=s) for s in entry["restart_backoff_s"])
    assert timing.crash_window == timedelta(minutes=entry["crash_window_min"])
    assert timing.crashes_to_report == entry["crashes_to_report"]
    assert timing.outbox_backoff == tuple(timedelta(seconds=s) for s in entry["outbox_backoff_s"])
    assert timing.fleet_stale_intervals == entry["fleet_stale_intervals"]


def test_the_watch_list_can_set_any_of_them(tmp_path):
    listed = watch()
    data = copy.deepcopy(listed)
    host_every = listed["checks"]["host"]["every_min"] * 2
    units_failures = listed["checks"]["units"]["failures"] + 1
    data["checks"]["host"]["every_min"] = host_every
    data["checks"]["units"]["failures"] = units_failures
    data["timing"]["tick_s"] = listed["timing"]["tick_s"] * 2  # every check still on it
    data["timing"]["outbox_backoff_s"] = [listed["timing"]["outbox_backoff_s"][0] * 3]
    loaded = settings_for(tmp_path, data).watch
    assert loaded.checks["host"].interval == timedelta(minutes=host_every)
    # the rest of host is still the list's own
    assert loaded.checks["host"].confirm.failures == listed["checks"]["host"]["failures"]
    assert loaded.checks["units"].confirm.failures == units_failures
    assert loaded.timing.tick == timedelta(seconds=listed["timing"]["tick_s"] * 2)
    assert loaded.timing.outbox_backoff == (
        timedelta(seconds=listed["timing"]["outbox_backoff_s"][0] * 3),
    )
    assert loaded.timing.cut_off == timedelta(seconds=listed["timing"]["cut_off_s"])


def test_without_an_add_on_every_value_must_be_in_the_watch_list(tmp_path):
    assert config.add_on() is None
    data = watch()
    for section in ("checks", "timing", "owners"):
        del data[section]
    text = problems(tmp_path, data)
    assert "watch list: checks is missing" in text
    assert "watch list: timing is missing" in text
    assert "watch list: owners is missing" in text


@pytest.mark.tree_add_on
def test_an_add_on_that_is_not_installed_reads_as_none(monkeypatch):
    monkeypatch.setitem(sys.modules, "atlas.addon", None)  # the import fails
    assert config.add_on() is None


@pytest.mark.tree_add_on
def test_an_add_on_that_cannot_import_what_it_needs_is_raised_not_skipped(monkeypatch):
    """Only the add-on's own absence reads as "not installed": a module it needs that is missing
    (injected) is an error, so a broken add-on never runs Atlas without its values."""

    def broken(name):
        raise ModuleNotFoundError("No module named 'aiohttp'", name="aiohttp")

    monkeypatch.setattr(importlib, "import_module", broken)
    with pytest.raises(ModuleNotFoundError):
        config.add_on()


@pytest.mark.tree_add_on
def test_a_broken_add_on_with_atlas_watch_unset_is_named_not_a_crash(tmp_path, monkeypatch):
    """ATLAS_WATCH unset: where the watch list is read is the add-on's to say, so the add-on is
    imported first. A module it needs that is missing (injected) is the named problem of the
    watch list, as any other failure reading it is, never a bare traceback."""

    def broken(name):
        raise ModuleNotFoundError("No module named 'aiohttp'", name="aiohttp")

    monkeypatch.setattr(importlib, "import_module", broken)
    env = env_for(tmp_path)
    assert "ATLAS_WATCH" not in env
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env)
    assert err.value.problems == [
        "ATLAS_WATCH: the watch list could not be read (ModuleNotFoundError)"
    ]


@pytest.mark.tree_add_on
def test_a_broken_add_on_with_atlas_state_unset_is_named_not_a_crash(tmp_path, monkeypatch):
    """ATLAS_STATE unset: where the state is kept is the add-on's to say too, so the add-on is
    imported first. A module it needs that is missing (injected) is the named problem of the
    state folder, beside the watch list's, never a bare traceback."""

    def broken(name):
        raise ModuleNotFoundError("No module named 'aiohttp'", name="aiohttp")

    monkeypatch.setattr(importlib, "import_module", broken)
    env = env_for(tmp_path, ATLAS_STATE=None)
    with pytest.raises(ConfigError) as err:
        Settings.from_env(env, watch_file(tmp_path))
    assert err.value.problems == [
        "ATLAS_STATE: the state folder could not be found (ModuleNotFoundError)",
        "ATLAS_WATCH: the watch list could not be read (ModuleNotFoundError)",
    ]


PACE_FIELDS = [
    (("checks", "units", "every_min"), TOKEN, "checks.units.every_min must be a positive"),
    (("checks", "units", "failures"), 0, "checks.units.failures must be a whole number of 1"),
    (("checks", "units", "within_min"), -1, "checks.units.within_min must be a number of 0"),
    (("checks", "nonesuch"), {}, "checks.nonesuch is not a known field"),
    (("checks", "units", "colour"), 1, "checks.units.colour is not a known field"),
    (("timing", "tick_s"), TOKEN, "timing.tick_s must be a positive number"),
    (("timing", "cut_off_s"), 0, "timing.cut_off_s must be a positive number"),
    (("timing", "send_every_s"), True, "timing.send_every_s must be a positive number"),
    (("timing", "restart_backoff_s"), [], "timing.restart_backoff_s must be a list of"),
    (("timing", "restart_backoff_s"), TOKEN, "timing.restart_backoff_s must be a list of"),
    (("timing", "outbox_backoff_s"), [30, TOKEN], "timing.outbox_backoff_s must be a list"),
    (("timing", "crash_window_min"), 0, "timing.crash_window_min must be a positive number"),
    (("timing", "crashes_to_report"), 0, "timing.crashes_to_report must be a whole number"),
    (("timing", "fleet_stale_intervals"), 0, "timing.fleet_stale_intervals must be a whole"),
    (("timing", "fact_read", "failures"), TOKEN, "timing.fact_read.failures must be a whole"),
    (("timing", "colour"), 1, "timing.colour is not a known field"),
]


@pytest.mark.parametrize("path, value, message", PACE_FIELDS)
def test_a_bad_pace_field_is_named_without_its_value(tmp_path, path, value, message):
    text = problems(tmp_path, changed(path, value))
    assert f"watch list: {message}" in text
    assert TOKEN not in text


def test_a_check_off_the_tick_is_named_with_the_tick_it_misses(tmp_path):
    every = [watch()["checks"][name]["every_min"] * 60 for name in CHECKS]
    odd = next(s for s in range(TICK_S + 1, 600) if all(seconds % s for seconds in every))
    text = problems(tmp_path, changed(("timing", "tick_s"), odd))
    for name in CHECKS:
        assert f"checks.{name}.every_min must be a multiple of timing.tick_s" in text


def test_a_check_that_can_never_confirm_is_named(tmp_path):
    entry = watch()["checks"]["units"]
    short = (entry["failures"] - 1) * entry["every_min"] / 2  # half of what confirming needs
    text = problems(tmp_path, changed(("checks", "units", "within_min"), short))
    assert "checks.units.within_min must be at least (failures - 1) times every_min" in text


def test_the_restart_and_flapping_windows_are_held_to_the_configured_confirm_windows(tmp_path):
    data = changed(("checks", "units", "within_min"), RESTART_WITHIN + 1)
    data = changed(("checks", "snapshot", "within_min"), FLAP_WITHIN + 1, data)
    text = problems(tmp_path, data)
    assert (
        "unit_restarts.within_min must be at least the units check's confirm window "
        "(checks.units.within_min)"
    ) in text
    assert (
        "container_flapping.within_min must be at least the snapshot check's confirm window "
        "(checks.snapshot.within_min)"
    ) in text


def test_every_check_is_built_at_the_watch_lists_pace(tmp_path):
    data = copy.deepcopy(watch())
    data["checks"]["units"] = {"every_min": 2, "failures": 2, "within_min": 4}
    host = watch()["checks"]["host"]  # the longest interval that still confirms in its window
    host_every = host["within_min"] // (host["failures"] - 1)
    assert host_every != host["every_min"]
    data["checks"]["host"]["every_min"] = host_every
    data["checks"]["certs"] = {"every_min": 60, "failures": 2, "within_min": 120}
    settings = settings_for(tmp_path, data)
    built = by_name(build_checks(settings, clock=lambda: None))
    assert {name: (c.interval, c.confirm) for name, c in built.items()} == {
        name: (p.interval, p.confirm) for name, p in settings.watch.checks.items()
    }
    assert built["units"].interval == timedelta(minutes=2)
    assert built["host"].interval == timedelta(minutes=host_every)
    assert built["certs"].confirm.within == timedelta(hours=2)


# ---- owners: free labels, each with its display name -------------------------------------


def test_the_watch_list_names_its_own_owners_and_their_display_names(tmp_path):
    data = copy.deepcopy(watch())
    names = watch()["owners"]
    moved = f"{names['app']} (live)"  # a display name the list does not have
    data["owners"] = {"ops": names["ops"], "app": moved, "owner": "the owner"}
    data["units"][0]["owner"] = "ops"
    loaded = settings_for(tmp_path, data).watch
    assert loaded.owners["ops"] == names["ops"] and loaded.owners["app"] == moved
    assert list(loaded.owners)[-1] == "owner" and loaded.owners["owner"] == "the owner"
    assert loaded.units[0].owner == "ops"
    assert settings_for(tmp_path).watch.owners == {**watch()["owners"], "owner": "you"}


def test_an_owner_that_is_not_a_label_is_named_with_the_labels(tmp_path):
    stranger = "flaky"  # a recorded unit's name, which is no owner label
    text = problems(tmp_path, changed(("units", 0, "owner"), stranger))
    assert f"watch list: units[0].owner must be one of: {LABELS}" in text
    assert stranger not in text.replace(LABELS, "")


@pytest.mark.parametrize(
    "owners, message",
    [
        # a label with a capital and a space is no label (a name the list does not have)
        ({"Ops Team": watch()["owners"]["ops"]}, "owners.Ops Team must be a label"),
        ({"ops": ""}, "owners.ops must be text"),
        ({"ops": 7}, "owners.ops must be text"),
        (TOKEN, "owners must be a mapping"),
    ],
)
def test_a_bad_owner_entry_is_named(tmp_path, owners, message):
    text = problems(tmp_path, changed(("owners",), owners))
    assert f"watch list: {message}" in text and TOKEN not in text


# ---- only the checks the watch list configures are built ------------------------------------


@pytest.mark.parametrize(
    "name, sections",
    [
        ("units", ["units", "unit_restarts"]),
        ("snapshot", ["snapshot", "container_flapping"]),
        ("host", ["host"]),
        ("web", ["urls"]),
        ("certs", ["certs"]),
        ("deploys", ["deploys"]),
    ],
)
def test_a_check_the_watch_list_leaves_out_is_not_built(tmp_path, name, sections):
    """Without an add-on that requires it, a check's section may be left out."""
    data = watch()
    for section in sections:
        del data[section]
    settings = raw_settings(tmp_path, data)
    built = [c.name for c in build_checks(settings, clock=lambda: None)]
    assert built == [check for check in CHECKS if check != name]
    assert name not in settings.watch.checks and name not in settings.watch.configured


def test_a_companion_section_without_its_check_is_named(tmp_path):
    data = watch()
    del data["units"], data["snapshot"]
    text = raw_error(tmp_path, data)
    assert "watch list: unit_restarts is not a known field" in text
    assert "watch list: container_flapping is not a known field" in text
