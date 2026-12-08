"""Shared paths and values for Atlas's public tests: the recordings made on a throwaway VM
(their formats in fixtures/README.md, what made each file in its folder's provenance.json) and
the watch list the tests build him from (watch.yaml). Nothing here comes from the add-on."""

import json
from datetime import timedelta
from pathlib import Path

import yaml

from atlas.runner import Confirm

HERE = Path(__file__).resolve().parent
WATCH = HERE / "watch.yaml"
# The folder of the day the recordings were made.
FIXTURES = HERE / "fixtures" / "2026-12-07"
# The owner's Discord id in every test: a real recorded number (statvfs.json's block count for
# "/"), never an invented id. A stranger is STRANGER_ID below.
OWNER_ID = json.loads((FIXTURES / "statvfs.json").read_text())["/"]["blocks"]
# Atlas's own Discord user in the client double: another recorded number (statvfs.json's free
# block count for "/").
ATLAS_ID = json.loads((FIXTURES / "statvfs.json").read_text())["/"]["bfree"]
# A stranger's Discord user id: a recorded number (statvfs.json's block count for "/boot"), neither
# the owner's nor Atlas's.
STRANGER_ID = json.loads((FIXTURES / "statvfs.json").read_text())["/boot"]["blocks"]
# A finding id no finding has in the tests that use it: statvfs.json's free block count for "/boot".
MISSING_FINDING_ID = json.loads((FIXTURES / "statvfs.json").read_text())["/boot"]["bfree"]
assert len({OWNER_ID, ATLAS_ID, STRANGER_ID, MISSING_FINDING_ID}) == 4
# Discord message ids in the outbox's tests, oldest first: recorded numbers (meminfo.txt's
# figures, sorted), never invented ids.
MESSAGE_IDS = sorted(
    int(line.split()[1])
    for line in (FIXTURES / "meminfo.txt").read_text().splitlines()[:5]
    if int(line.split()[1])
)


# An ESPN scoreboard cut recorded 2026-11-24 (Axiom's machinery fixtures, with their own
# provenance): three games, the first tipping at 7:00 PM Eastern that day.
SCOREBOARD_CUT = (
    HERE.parent / "fixtures" / "axiom" / "machinery" / "scoreboard_with_games_in_progress.json"
)


def scoreboard() -> dict:
    """The recorded scoreboard body, as ESPN's endpoint answers."""
    return json.loads(SCOREBOARD_CUT.read_text())["scoreboard"]


def watch() -> dict:
    """The test watch list, as watch.yaml gives it."""
    return yaml.safe_load(WATCH.read_text())


SAFE_WINDOW = timedelta(minutes=watch()["digest"]["safe_window_before_tip_min"])
_TIMING = watch()["timing"]
_READ = _TIMING["fact_read"]
RUNNER = {
    "cut_off": timedelta(seconds=_TIMING["cut_off_s"]),
    "fact_read": Confirm(_READ["failures"], timedelta(minutes=_READ["within_min"])),
}
OUTBOX_BACKOFF = tuple(timedelta(seconds=s) for s in _TIMING["outbox_backoff_s"])
SUPERVISOR = {
    "backoff": tuple(timedelta(seconds=s) for s in _TIMING["restart_backoff_s"]),
    "crash_window": timedelta(minutes=_TIMING["crash_window_min"]),
    "crashes_to_report": _TIMING["crashes_to_report"],
}
FLEET_STALE = _TIMING["fleet_stale_intervals"]


def pace(name: str) -> dict:
    """The interval and confirm of one check in the test watch list, as its constructor takes
    them."""
    entry = watch()["checks"][name]
    return {
        "interval": timedelta(minutes=entry["every_min"]),
        "confirm": Confirm(entry["failures"], timedelta(minutes=entry["within_min"])),
    }
