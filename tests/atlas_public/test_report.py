"""What Atlas says, built from findings that real checks produced on the recordings."""

import copy
import json
import subprocess
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from atlas.checks.host import DISK_KEY_PREFIX, HostCheck
from atlas.checks.snapshot import SnapshotCheck, WatchedContainer
from atlas.checks.units import Restarts, UnitsCheck, WatchedUnit
from atlas.report import FleetLine, Today, Weekly, critical_text, digest_text, recovery_text
from atlas.runner import Runner
from atlas.store import Store

from .helpers import STATVFS, freed, used_bytes
from .recorded import FIXTURES, FLEET_STALE, RUNNER, SAFE_WINDOW, pace, scoreboard, watch

EST = ZoneInfo("America/New_York")
MIN = timedelta(minutes=1)
TUESDAY = datetime(2026, 11, 24, 8, 0, tzinfo=EST)
NOGAMES = Today(0, None, None)
# The recorded scoreboard's three games all fall on this Eastern date.
GAME_DAY = date(2026, 11, 24)
# The tip of the first game and the end of the safe window before it, from the watch list.
FIRST_TIP = datetime(2026, 11, 24, 19, 0, tzinfo=EST)  # the recording's 2026-11-25T00:00Z
WINDOW_ENDS = FIRST_TIP - SAFE_WINDOW
GAMES_LINE = f"3 games, first tip 7:00 PM; safe window until {WINDOW_ENDS:%I:%M %p}.".replace(
    "until 0", "until "
)


def todays_games():
    return Today.from_scoreboard(scoreboard(), GAME_DAY, SAFE_WINDOW)


GIB = 1024**3
# The owners' display names as the watch list gives them, and the owner himself.
OWNERS = {**watch()["owners"], "owner": "you"}
# The units the tests watch, as the watch list lists them: two that serve production, one that
# does not, and one that is inactive on purpose.
_LISTED = {u["name"]: u for u in watch()["units"]}
WATCHED = [
    WatchedUnit(n, _LISTED[n]["owner"], _LISTED[n]["expect_active"], _LISTED[n]["production"])
    for n in ("nginx", "docker", "stopped", "cron")
]
_RULE = watch()["unit_restarts"]
RESTARTS = Restarts(_RULE["count"], timedelta(minutes=_RULE["within_min"]))
# How many failing readings confirm a finding, from the watch list.
UNIT_FAILURES = pace("units")["confirm"].failures
SNAPSHOT_FAILURES = pace("snapshot")["confirm"].failures
SNAPSHOT = json.loads((FIXTURES / "snapshots" / "1.json").read_text())
TAKEN = datetime.fromisoformat(SNAPSHOT["taken_at"])
_SNAPSHOT_WATCH = watch()["snapshot"]
CONTAINERS = [
    WatchedContainer(c["name"], c["owner"], c["production"]) for c in _SNAPSHOT_WATCH["containers"]
]


def real_run(overrides=None):
    """A `run` that answers with the recording of each unit, optionally altered. The overrides
    are read at each call, so a test can change them between runs."""
    overrides = {} if overrides is None else overrides

    def run(argv, **kwargs):
        unit = argv[2]
        text = (FIXTURES / "systemctl_show" / f"{unit}.txt").read_text()
        for key, value in overrides.get(unit, {}).items():
            text = "\n".join(
                f"{key}={value}" if line.startswith(f"{key}=") else line
                for line in text.splitlines()
            )
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")

    return run


class World:
    """The recorded systemctl readings, a unit failed on demand, a real runner and a real store."""

    def __init__(self, tmp_path):
        self.store = Store(tmp_path / "atlas.db")
        self.failed: set[str] = set()
        self.check = UnitsCheck(WATCHED, RESTARTS, run=self._run, **pace("units"))
        self.runner = Runner(self.store, [self.check], clock=lambda: TUESDAY, **RUNNER)

    def _run(self, argv, **kwargs):
        overrides = {u: {"ActiveState": "failed", "SubState": "failed"} for u in self.failed}
        return real_run(overrides)(argv, **kwargs)

    async def fail(self, unit, start):
        """The unit reads failed from `start` on; the finding opens at the reading that
        confirms it, one minute apart, so `UNIT_FAILURES - 1` minutes after `start`."""
        self.failed.add(unit)
        for n in range(UNIT_FAILURES):
            await self.runner.tick(start + n * MIN)
        return self.store.find("units", f"unit:{unit}")

    async def heal(self, unit, at):
        """The unit reads active again; ok holds for the confirm window before `at`, so the
        finding recovers at `at`."""
        self.failed.discard(unit)
        within = self.check.confirm.within
        for n in range(within // MIN, -1, -1):
            await self.runner.tick(at - n * MIN)
        return self.store.find("units", f"unit:{unit}")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def over_cap(data: dict, share: float = 1.15) -> dict:
    """The recorded journal with its usage failure-injected to `share` of its recorded cap (the
    recording holds the journal at its cap: bytes equal the cap)."""
    assert data["journal"]["cap"] == "16M" and data["journal"]["bytes"] == 16 * 1024**2
    data["journal"]["bytes"] = int(share * data["journal"]["bytes"])
    return data


async def snapshot_findings(tmp_path, first_seen, store=None):
    """The recorded snapshot (journal injected past its cap): the open findings by key. The
    exited `batch` container is a finding as recorded."""
    data = over_cap(copy.deepcopy(SNAPSHOT))
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(data))
    check = SnapshotCheck(
        path=path,
        max_age=timedelta(minutes=_SNAPSHOT_WATCH["max_age_min"]),
        containers=CONTAINERS,
        journal_over_cap_pct=_SNAPSHOT_WATCH["journal_over_cap_pct"],
        clock=lambda: TAKEN + MIN,
        **pace("snapshot"),
    )
    store = store or Store(tmp_path / "snapshot.db")
    runner = Runner(store, [check], clock=lambda: first_seen, **RUNNER)
    for n in range(SNAPSHOT_FAILURES):
        await runner.tick(first_seen + n * MIN)
    return {f.key: f for f in store.open_findings()}


def at(day, hour, minute):
    return datetime(2026, 11, day, hour, minute, tzinfo=EST)


async def test_a_critical_dm_says_what_since_whose_and_first_check(world):
    found = await world.fail("nginx", at(24, 2, 15))
    assert found.first_seen == at(24, 2, 16)
    text = critical_text(found, now=at(24, 2, 20), shadow=False, owners=OWNERS)
    assert text == (
        "unit nginx is failed. Since 2:16 AM. Affects production. Owner: Application. "
        "First check: journalctl -u nginx -n 50. "
        f"Finding #{found.id}."
    )
    next_day = critical_text(found, now=at(25, 9, 0), shadow=False, owners=OWNERS)
    assert "Since Tue Nov 24, 2:16 AM." in next_day


async def test_a_recovery_dm_reads_back_down_n_minutes(world):
    found = await world.fail("nginx", at(24, 2, 15))
    back = await world.heal("nginx", at(24, 2, 58))
    assert back.recovered_at - found.first_seen == 42 * MIN
    text = recovery_text(back, back.recovered_at - back.first_seen, shadow=False)
    assert text == "nginx is back, down 42 minutes."
    assert "#" not in text
    assert recovery_text(back, MIN, shadow=False) == "nginx is back, down 1 minute."
    assert recovery_text(back, 119 * MIN, shadow=False).endswith("down 119 minutes.")
    assert recovery_text(back, 125 * MIN, shadow=False).endswith("down 2 hours 5 minutes.")
    assert recovery_text(back, 180 * MIN, shadow=False).endswith("down 3 hours.")
    assert recovery_text(back, 61 * 120 * MIN, shadow=False).endswith("down 122 hours.")


async def test_a_key_without_a_colon_is_its_own_subject(tmp_path):
    journal = (await snapshot_findings(tmp_path, at(24, 6, 0)))["journal"]
    text = recovery_text(journal, 5 * MIN, shadow=False)
    assert text == "journal is back, down 5 minutes."


async def test_shadow_labels_every_text(world):
    found = await world.fail("nginx", at(24, 2, 15))
    assert critical_text(found, now=TUESDAY, shadow=True, owners=OWNERS).startswith(
        "[shadow] unit "
    )
    assert recovery_text(found, MIN, shadow=True).startswith("[shadow] nginx is back")
    quiet = digest_text([], [], [], [], NOGAMES, None, now=TUESDAY, shadow=True, owners=OWNERS)
    assert quiet.startswith("[shadow] Morning digest, Tuesday November 24")
    assert "[shadow]" not in critical_text(found, now=TUESDAY, shadow=False, owners=OWNERS)


async def test_today_names_the_safe_window_before_first_tip():
    today = todays_games()
    assert today.games == 3
    assert today.first_tip == FIRST_TIP
    assert today.window_ends == WINDOW_ENDS
    text = digest_text([], [], [], [], today, None, now=TUESDAY, shadow=False, owners=OWNERS)
    assert f"TODAY\n{GAMES_LINE}" in text


async def test_a_day_with_no_games_says_so():
    today = Today.from_scoreboard(scoreboard(), GAME_DAY - timedelta(days=1), SAFE_WINDOW)
    assert today == NOGAMES
    text = digest_text([], [], [], [], today, None, now=TUESDAY, shadow=False, owners=OWNERS)
    assert text.endswith("TODAY\nNo games.")


async def test_one_game_is_not_games():
    body = {"events": scoreboard()["events"][:1]}
    today = Today.from_scoreboard(body, GAME_DAY, SAFE_WINDOW)
    text = digest_text([], [], [], [], today, None, now=TUESDAY, shadow=False, owners=OWNERS)
    assert "1 game, first tip 7:00 PM;" in text


async def test_a_quiet_day_reads_all_quiet():
    fleet = [FleetLine("nginx", "up")]
    text = digest_text(
        [],
        [],
        [],
        fleet,
        todays_games(),
        None,
        now=TUESDAY,
        shadow=False,
        owners=OWNERS,
    )
    assert text == (
        "Morning digest, Tuesday November 24\n"
        "All quiet. Nothing new, nothing open.\n"
        "\n"
        "TODAY\n"
        f"{GAMES_LINE}\n"
        "\n"
        "FLEET\n"
        "nginx: up"
    )


async def test_a_quiet_digest_still_shows_a_service_atlas_has_not_seen(tmp_path):
    """No finding is open or new, but the recorded unit has no reading in the store: "All
    quiet" speaks of findings only, and FLEET still says what Atlas does not know."""
    store = Store(tmp_path / "atlas.db")
    unseen = FleetLine.from_store(
        store,
        UnitsCheck.name,
        "unit:nginx",
        "nginx",
        TUESDAY,
        MIN,
        stale_intervals=FLEET_STALE,
    )
    text = digest_text(
        [], [], [], [unseen], NOGAMES, None, now=TUESDAY, shadow=False, owners=OWNERS
    )
    assert "All quiet. Nothing new, nothing open." in text
    assert text.endswith("FLEET\nnginx: no reading yet")


async def test_the_digest_has_new_still_open_wall_today_fleet(world, tmp_path):
    found = await snapshot_findings(tmp_path, at(21, 9, 0), store=world.store)
    nginx = await world.fail("nginx", at(24, 2, 15))
    await world.heal("nginx", at(24, 2, 58))
    cron = await world.fail("cron", at(24, 3, 1))
    await world.heal("cron", at(24, 3, 20))
    docker = await world.fail("docker", at(24, 7, 31))
    wall = found["journal"]
    fleet = [FleetLine("nginx", "up since 2:58 AM"), FleetLine("cron", "up")]
    text = digest_text(
        [found["container:batch"]],
        [world.store.get(nginx.id), world.store.get(cron.id), docker],
        [wall],
        fleet,
        todays_games(),
        None,
        now=TUESDAY,
        shadow=False,
        owners=OWNERS,
    )
    assert text == EXPECTED_FULL


EXPECTED_FULL = f"""\
Morning digest, Tuesday November 24

NEW
#3 nginx down 2:16 to 2:58 AM, recovered
#4 unit cron is failed, recovered at 3:20 AM
#5 docker down since 7:32 AM, still open

STILL OPEN
#1 container batch is not running well, open 2 days, Application

HEADING FOR A WALL
#2 the journal is past its size cap (rotation is not keeping up), bots

TODAY
{GAMES_LINE}

FLEET
nginx: up since 2:58 AM
cron: up"""


async def test_criticals_appear_in_the_digest_only_as_their_outcome(world):
    nginx = await world.fail("nginx", at(24, 2, 15))
    nginx = await world.heal("nginx", at(24, 2, 58))
    docker = await world.fail("docker", at(24, 7, 31))
    text = digest_text(
        [], [nginx, docker], [], [], NOGAMES, None, now=TUESDAY, shadow=False, owners=OWNERS
    )
    assert f"#{nginx.id} nginx down 2:16 to 2:58 AM, recovered" in text
    assert f"#{docker.id} docker down since 7:32 AM, still open" in text
    assert "Affects" not in text and "First check" not in text and "journalctl" not in text


async def test_a_range_across_midnight_names_the_day_and_both_ends(world):
    await world.fail("nginx", at(23, 23, 41))
    back = await world.heal("nginx", at(24, 0, 20))
    text = digest_text([], [back], [], [], NOGAMES, None, now=TUESDAY, shadow=False, owners=OWNERS)
    assert f"#{back.id} nginx down Mon Nov 23, 11:42 PM to 12:20 AM, recovered" in text


async def test_ages_read_in_days_or_hours(world, tmp_path):
    found = await snapshot_findings(tmp_path, at(21, 9, 0))
    batch = found["container:batch"]
    now_days = digest_text(
        [batch], [], [], [], NOGAMES, None, now=at(24, 9, 5), shadow=False, owners=OWNERS
    )
    assert (
        f"STILL OPEN\n#{batch.id} container batch is not running well, open 3 days, Application"
        in now_days
    )
    hours = digest_text(
        [batch], [], [], [], NOGAMES, None, now=at(21, 14, 2), shadow=False, owners=OWNERS
    )
    assert ", open 5 hours, Application" in hours
    one = digest_text(
        [batch], [], [], [], NOGAMES, None, now=at(22, 9, 2), shadow=False, owners=OWNERS
    )
    assert ", open 1 day, Application" in one
    brief = digest_text(
        [batch], [], [], [], NOGAMES, None, now=at(21, 9, 40), shadow=False, owners=OWNERS
    )
    assert ", open under an hour, Application" in brief


async def test_a_recovered_warning_shows_when_it_recovered(world):
    await world.fail("cron", at(24, 3, 0))
    back = await world.heal("cron", at(24, 3, 20))
    text = digest_text([], [back], [], [], NOGAMES, None, now=TUESDAY, shadow=False, owners=OWNERS)
    assert f"NEW\n#{back.id} unit cron is failed, recovered at 3:20 AM" in text


async def test_a_new_warning_still_open_shows_its_owner(world):
    cron = await world.fail("cron", at(24, 3, 0))
    text = digest_text([], [cron], [], [], NOGAMES, None, now=TUESDAY, shadow=False, owners=OWNERS)
    assert f"NEW\n#{cron.id} unit cron is failed, Operations" in text


async def test_an_owner_prints_by_the_display_name_it_is_given(world):
    found = await world.fail("nginx", at(24, 2, 15))
    named = critical_text(found, now=TUESDAY, shadow=False, owners={"app": "the web crew"})
    assert "Owner: the web crew." in named
    # a label with no display name (taken off the watch list since) prints as itself
    assert "Owner: app." in critical_text(found, now=TUESDAY, shadow=False, owners={})
    text = digest_text([found], [], [], [], NOGAMES, None, now=TUESDAY, shadow=False, owners={})
    assert f"#{found.id} unit nginx is failed, open 5 hours, app" in text


# What the end of the week's disk readings adds to each mount's used space: the one
# failure-injected reading (a whole GiB on the root, half a GiB on the smaller boot mount).
GROWTH = {"/": GIB, "/boot": GIB // 2}
# What a cleanup gives back on the root mount by the end of the week: the one failure-injected
# reading of the shrinking week.
SHRINK = 2 * GIB
DOWN_MINUTES = 6 * 60 - (UNIT_FAILURES - 1)  # failed for 6 hours, down from the confirming reading


async def weekly_world(tmp_path):
    """A week of real unit checks (nginx failed for 6 hours, checked every minute then) and two
    disk readings per mount: the recorded statvfs at the start of the week and, at the end, the
    same recording with its free blocks reduced by GROWTH (the one failure-injected reading)."""
    world = World(tmp_path)
    start = at(16, 8, 0)
    for hour in range(0, 7 * 24 + 1):
        moment = start + timedelta(hours=hour)
        if hour == 20:
            world.failed.add("nginx")
            await world.runner.tick(moment)
            for minute in range(1, 360):
                await world.runner.tick(moment + minute * MIN)
        if hour == 26:
            world.failed.discard("nginx")
        if 20 < hour < 26:
            continue
        if hour != 20:
            await world.runner.tick(moment)
        if hour in (0, 7 * 24):
            for mount, st in STATVFS.items():
                if hour:  # the injection: the free blocks of GROWTH gone
                    st = freed(st, -GROWTH[mount])
                key = f"{DISK_KEY_PREFIX}{mount}"
                world.store.add_reading(HostCheck.name, key, moment, used_bytes(st))
    return world


async def test_monday_adds_the_weekly_trends(tmp_path):
    world = await weekly_world(tmp_path)
    monday = at(23, 8, 0)
    weekly = Weekly.from_store(world.store, monday)
    assert weekly.disk_growth_gib == {"/": 1.0, "/boot": 0.5}
    assert weekly.uptime_pct["nginx"] == pytest.approx(100 * (1 - DOWN_MINUTES / 10080))
    assert weekly.uptime_pct["docker"] == 100.0
    assert Weekly.from_store(world.store, at(24, 8, 0)) is None  # Tuesday
    wall = (await snapshot_findings(tmp_path / "s", at(23, 6, 0)))["journal"]
    text = digest_text([], [], [wall], [], NOGAMES, weekly, now=monday, shadow=False, owners=OWNERS)
    assert "WEEK\nDisk /: +1.0 GiB\nDisk /boot: +0.5 GiB\n" in text
    assert "Uptime nginx: 96.4%\n" in text
    assert text.endswith("Uptime stopped: 100.0%")
    assert text.startswith("Morning digest, Monday November 23")
    only = Weekly.from_store(world.store, monday, unit_keys=["unit:nginx"])
    assert list(only.uptime_pct) == ["nginx"]


async def test_a_week_with_no_readings_has_no_weekly_lines(tmp_path):
    store = Store(tmp_path / "empty.db")
    weekly = Weekly.from_store(store, at(23, 8, 0))
    assert weekly == Weekly({}, {})
    text = digest_text(
        [], [], [], [], NOGAMES, weekly, now=at(23, 8, 0), shadow=False, owners=OWNERS
    )
    assert "WEEK" not in text


async def test_negative_growth_keeps_its_sign(tmp_path):
    """The recorded root mount early in the week and, late in it, the same recording with the
    free blocks of SHRINK given back (the one failure-injected reading)."""
    store = Store(tmp_path / "shrink.db")
    root = STATVFS["/"]
    store.add_reading(HostCheck.name, f"{DISK_KEY_PREFIX}/", at(17, 8, 0), used_bytes(root))
    later = used_bytes(freed(root, SHRINK))
    store.add_reading(HostCheck.name, f"{DISK_KEY_PREFIX}/", at(22, 8, 0), later)
    weekly = Weekly.from_store(store, at(23, 8, 0))
    assert weekly.disk_growth_gib == {"/": -SHRINK / GIB} == {"/": -2.0}
    wall = (await snapshot_findings(tmp_path / "s", at(23, 6, 0)))["journal"]
    text = digest_text(
        [], [], [wall], [], NOGAMES, weekly, now=at(23, 8, 0), shadow=False, owners=OWNERS
    )
    assert "Disk /: -2.0 GiB" in text


async def test_stale_readings_and_unseen_units_add_no_weekly_lines(tmp_path):
    store = Store(tmp_path / "old.db")
    root = used_bytes(STATVFS["/"])  # the recorded root mount, read before the week
    store.add_reading(HostCheck.name, f"{DISK_KEY_PREFIX}/", at(1, 8, 0), root)
    unseen = ["unit:nginx"]  # a recorded unit this store holds no observation of
    weekly = Weekly.from_store(store, at(23, 8, 0), unit_keys=unseen)
    assert weekly == Weekly({}, {})


async def test_a_range_on_an_earlier_day_names_the_day_once(world):
    await world.fail("nginx", at(23, 2, 15))
    back = await world.heal("nginx", at(23, 2, 58))
    text = digest_text([], [back], [], [], NOGAMES, None, now=TUESDAY, shadow=False, owners=OWNERS)
    assert f"#{back.id} nginx down Mon Nov 23, 2:16 to 2:58 AM, recovered" in text


async def test_a_quiet_monday_still_carries_the_week(tmp_path):
    world = await weekly_world(tmp_path)
    monday = at(23, 8, 0)
    weekly = Weekly.from_store(world.store, monday)
    today = Today.from_scoreboard(scoreboard(), monday.date(), SAFE_WINDOW)
    assert today == NOGAMES  # the recording's games are on Tuesday
    text = digest_text([], [], [], [], today, weekly, now=monday, shadow=False, owners=OWNERS)
    assert text == (
        "Morning digest, Monday November 23\n"
        "All quiet. Nothing new, nothing open.\n"
        "\n"
        "TODAY\n"
        "No games.\n"
        "\n"
        "WEEK\n"
        "Disk /: +1.0 GiB\n"
        "Disk /boot: +0.5 GiB\n"
        "Uptime cron: 100.0%\n"
        "Uptime docker: 100.0%\n"
        "Uptime nginx: 96.4%\n"
        "Uptime stopped: 100.0%"
    )


async def test_the_week_follows_the_checks_own_names(tmp_path, monkeypatch):
    world = await weekly_world(tmp_path)
    monkeypatch.setattr(HostCheck, "name", "renamed-host")
    monkeypatch.setattr(UnitsCheck, "name", "renamed-units")
    assert Weekly.from_store(world.store, at(23, 8, 0)) == Weekly({}, {})  # nothing under them
