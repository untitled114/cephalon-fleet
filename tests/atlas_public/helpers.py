"""What the public tests of the runner, the outbox, the Discord client and acceptance share:
findings the real snapshot check builds from the recordings, the recorded disk and memory
readings, and the doubles for the Discord transport (no network). Nothing here comes from the
add-on."""

import asyncio
import copy
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from atlas.checks.snapshot import SnapshotCheck, WatchedContainer
from atlas.checks.units import WatchedUnit
from atlas.config import ConfigError, Settings

from .recorded import ATLAS_ID, FIXTURES, MESSAGE_IDS, OWNER_ID, pace, watch

STATVFS = json.loads((FIXTURES / "statvfs.json").read_text())
MEMINFO = FIXTURES / "meminfo.txt"
SNAPSHOT = json.loads((FIXTURES / "snapshots" / "1.json").read_text())
TAKEN = datetime.fromisoformat(SNAPSHOT["taken_at"])
_WATCH_SNAPSHOT = watch()["snapshot"]
CONTAINERS = [
    WatchedContainer(c["name"], c["owner"], c["production"]) for c in _WATCH_SNAPSHOT["containers"]
]
MAX_AGE = timedelta(minutes=_WATCH_SNAPSHOT["max_age_min"])
_LISTED = {u["name"]: u for u in watch()["units"]}
# A real recorded value that stands in for a secret in the tests that follow it through the
# outbox, the runner's evidence and the logs: a deployed tree's path and its content hash.
_DEPLOYED = json.loads((FIXTURES / "deployed_hashes.json").read_text())["before"]
TREE = next(iter(_DEPLOYED))
TREE_HASH = _DEPLOYED[TREE]["sha256"]
# Two recorded values that stand in for the Discord token and the database password in the tests
# that follow a secret through settings, errors and logs: the deployed tree's content hash before
# the release the recording switches to, and after it.
TOKEN = TREE_HASH
PASSWORD = json.loads((FIXTURES / "deployed_hashes.json").read_text())["after"][TREE]["sha256"]
assert TOKEN != PASSWORD
# Secret-looking names, one for each word of atlas.secrets.SECRET_NAME, each holding that word
# alone: a word the pattern dropped would let its name through. And one in lower case (case is
# ignored). Names are what the guard reads, never values.
SECRET_NAMES = {
    "TOKEN": "ATLAS_DISCORD_TOKEN",
    "PASSWORD": "ATLAS_DB_PASSWORD",
    "KEY": "API_KEY",
    "SECRET": "CLIENT_SECRET",
}
LOWER_CASE_SECRET_NAME = "db_password"
# The database user is the recorded reader role.
DB_USER = json.loads((FIXTURES / "db_role" / "reader.json").read_text())["settings"][
    "ATLAS_DB_USER"
]


def watched_unit(name: str) -> WatchedUnit:
    """One unit of the watch list, as the watch list gives it."""
    unit = _LISTED[name]
    return WatchedUnit(name, unit["owner"], unit["expect_active"], unit["production"])


def over_the_cap(data: dict, share: float = 1.15) -> dict:
    """The recorded journal with its usage failure-injected to `share` of its recorded cap (the
    recording holds the journal at its cap)."""
    data["journal"]["bytes"] = int(share * data["journal"]["bytes"])
    return data


def snapshot_check(path, data, clock=None) -> SnapshotCheck:
    """The real snapshot check on `data` written to `path`, read one minute after it was taken
    unless `clock` says otherwise."""
    path.write_text(json.dumps(data))
    return SnapshotCheck(
        path=path,
        max_age=MAX_AGE,
        containers=CONTAINERS,
        journal_over_cap_pct=_WATCH_SNAPSHOT["journal_over_cap_pct"],
        clock=clock or (lambda: TAKEN + timedelta(minutes=1)),
        **pace("snapshot"),
    )


def snapshot_observations(tmp_path) -> dict:
    """What the real check makes of the recorded snapshot, its journal injected past its cap,
    by key."""
    check = snapshot_check(tmp_path / "snapshot.json", over_the_cap(copy.deepcopy(SNAPSHOT)))
    return {o.key: o for o in asyncio.run(check.run())}


def build_findings(tmp_path) -> dict:
    """The two problems in the recorded snapshot: the journal (injected past its cap) and the
    exited `batch` container, by key."""
    return {key: o for key, o in snapshot_observations(tmp_path).items() if not o.ok}


def fake_statvfs(overrides=None):
    """statvfs on the recording, optionally altered; the overrides are read at each call."""
    overrides = {} if overrides is None else overrides

    def statvfs(mount):
        fields = {**STATVFS[mount], **overrides.get(mount, {})}
        return os.statvfs_result(
            (fields["bsize"], fields["bsize"], fields["blocks"], fields["bfree"],
             fields["bavail"], 0, 0, 0, 0, 255)
        )  # fmt: skip

    return statvfs


def used_pct(fields) -> float:
    used = fields["blocks"] - fields["bfree"]
    return 100 * used / (used + fields["bavail"])


def used_bytes(fields) -> int:
    """A mount's used bytes as the host check keeps its reading: used blocks times their size."""
    return (fields["blocks"] - fields["bfree"]) * fields["bsize"]


def freed(fields, nbytes: int) -> dict:
    """The recorded statvfs of a mount with `nbytes` more free (a failure injection: negative
    `nbytes` takes that much space instead)."""
    return {**fields, "bfree": fields["bfree"] + nbytes // fields["bsize"]}


def text_of(finding) -> str:
    return f"{finding.title}\n{finding.evidence}"


class Msg:
    def __init__(self, id, content, author_id, guild=None, channel=None):
        self.id, self.content = id, content
        self.author = type("A", (), {"id": author_id})()
        self.guild = guild
        self.channel = channel


class Channel:
    """The owner's DM channel as a code double: records sends, replays history."""

    def __init__(self, atlas_id=ATLAS_ID):
        self.atlas_id = atlas_id
        self.sent = []
        self.stored = []
        self.fail_with = None
        self._ids = iter(MESSAGE_IDS)  # each send takes the next recorded id, oldest first

    async def send(self, text):
        if self.fail_with is not None:
            raise self.fail_with
        try:
            message_id = next(self._ids)
        except StopIteration:
            raise AssertionError(
                "the test sends more DMs than the recordings hold ids for"
            ) from None
        self.sent.append(text)
        self.stored.append(Msg(message_id, text, self.atlas_id))
        return Msg(message_id, text, self.atlas_id)

    async def history(self, limit):
        assert limit == 50
        for m in reversed(self.stored[-limit:]):
            yield m


class Clock:
    def __init__(self):
        self.at = TAKEN

    def __call__(self):
        return self.at

    def advance(self, **kw):
        self.at += timedelta(**kw)


GONE = object()  # a field to remove, in changed()


def changed(path: tuple, value, data: dict | None = None) -> dict:
    """The test watch list (or `data`) with one field set, or removed for GONE."""
    data = copy.deepcopy(watch() if data is None else data)
    *parents, last = path
    node = data
    for step in parents:
        node = node[step]
    if value is GONE:
        del node[last]
    else:
        node[last] = value
    return data


def watch_file(tmp_path: Path, data: dict | None = None) -> Path:
    """The test watch list (or `data`) written under tmp_path, its snapshot path inside it."""
    data = copy.deepcopy(watch() if data is None else data)
    if data["snapshot"].get("path") == watch()["snapshot"]["path"]:
        data["snapshot"]["path"] = str(tmp_path / "snapshot.json")
    path = tmp_path / "watch.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def env_for(tmp_path: Path, **changes) -> dict:
    """The four required variables (recorded values as the secrets) and a state folder under
    tmp_path; a change of None leaves that variable out."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    env = {
        "ATLAS_DISCORD_TOKEN": TOKEN,
        "ATLAS_OWNER_ID": str(OWNER_ID),
        "ATLAS_DB_USER": DB_USER,
        "ATLAS_DB_PASSWORD": PASSWORD,
        "ATLAS_STATE": str(state),
    }
    env.update(changes)
    return {name: value for name, value in env.items() if value is not None}


def settings_for(tmp_path: Path, data: dict | None = None, **changes) -> Settings:
    return Settings.from_env(env_for(tmp_path, **changes), watch_file(tmp_path, data))


def problems(tmp_path: Path, data: dict, **changes) -> str:
    """The text of the ConfigError the settings raise for `data`."""
    with pytest.raises(ConfigError) as err:
        settings_for(tmp_path, data, **changes)
    return str(err.value)
