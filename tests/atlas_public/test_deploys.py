"""Deploys seen: a deployed tree's content hash changed since Atlas last looked.

The tree is a copy of recorded files (the unit and web recordings) in tmp_path; the change is
failure-injected into one file. The recorded hashes of a real switch of the deployed tree
(deployed_hashes.json) give the baseline and the shape the hashes have.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

import pytest

from atlas.__main__ import Atlas
from atlas.checks.deploys import DeploysCheck, tree_hash
from atlas.config import Settings
from atlas.findings import Kind, Owner, Urgency
from atlas.runner import CheckFailed, Runner
from atlas.store import Store

from .helpers import TAKEN, TREE_HASH
from .recorded import FIXTURES, OWNER_ID, RUNNER, WATCH, pace

DB_USER = json.loads((FIXTURES / "db_role" / "reader.json").read_text())["settings"][
    "ATLAS_DB_USER"
]
ENVIRONMENT = {
    "ATLAS_DISCORD_TOKEN": TREE_HASH,
    "ATLAS_OWNER_ID": str(OWNER_ID),
    "ATLAS_DB_USER": DB_USER,
    "ATLAS_DB_PASSWORD": TREE_HASH,
}
RECORDED = json.loads((FIXTURES / "deployed_hashes.json").read_text())
SKIPPED = (".venv", "__pycache__", ".git")  # the folders the hash leaves out


def counted(top) -> int:
    count = 0
    for _root, dirs, names in os.walk(top):
        dirs[:] = [d for d in dirs if d not in SKIPPED]
        count += len(names)
    return count


@pytest.fixture
def tree(tmp_path):
    """A real tree: the recorded unit states, the recorded web pages in a nested folder, and
    the skipped folders holding a recorded file each."""
    top = tmp_path / "deployed" / "app"
    shutil.copytree(FIXTURES / "systemctl_show", top)
    shutil.copytree(FIXTURES / "web", top / "web")
    for skipped in SKIPPED:
        (top / skipped).mkdir()
        shutil.copy(FIXTURES / "meminfo.txt", top / skipped / "meminfo.txt")
    return top


def check_for(tmp_path, *trees) -> DeploysCheck:
    return DeploysCheck(
        list(trees), state_path=tmp_path / "state" / "deploys.json", **pace("deploys")
    )


async def by_key(check: DeploysCheck) -> dict:
    return {o.key: o for o in await check.run()}


def test_the_hash_is_the_sorted_walk_of_paths_and_content_digests(tree):
    """The documented algorithm, written out again: each file of a sorted walk (the skipped
    folders left out) adds its relative path, a NUL and the sha256 digest of its content."""
    digest = hashlib.sha256()
    for root, dirs, names in os.walk(tree):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED)
        for name in sorted(names):
            path = os.path.join(root, name)
            digest.update(os.path.relpath(path, tree).encode() + b"\0")
            digest.update(hashlib.sha256(Path(path).read_bytes()).digest())
    assert tree_hash(tree) == (counted(tree), digest.hexdigest())
    assert counted(tree) < sum(len(names) for _, _, names in os.walk(tree))  # skipped ones exist


def test_the_hash_has_the_shape_of_the_recorded_hashes(tree):
    files, digest = tree_hash(tree)
    for state in ("before", "after"):
        for entry in RECORDED[state].values():
            assert set(entry) == {"files", "sha256"}
            assert re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
            assert isinstance(entry["files"], int)
    assert re.fullmatch(r"[0-9a-f]{64}", digest) and files == counted(tree)


def test_the_recorded_switch_changed_the_hash_and_the_file_count():
    (path,) = RECORDED["before"]
    before, after = RECORDED["before"][path], RECORDED["after"][path]
    assert before["sha256"] != after["sha256"]
    assert before["files"] != after["files"]


def test_the_skipped_folders_do_not_change_the_hash(tree):
    before = tree_hash(tree)
    for skipped in SKIPPED:
        (tree / skipped / "extra.txt").write_text("changed")
    assert tree_hash(tree) == before


def test_a_renamed_file_changes_the_hash(tree):
    before = tree_hash(tree)
    (tree / "web" / "page.json").rename(tree / "web" / "renamed.json")
    assert tree_hash(tree)[1] != before[1]


async def test_the_first_sight_is_a_baseline_not_a_finding(tmp_path, tree):
    got = await by_key(check_for(tmp_path, tree))
    assert got[f"deploy:{tree}"].ok
    assert got[f"deploy-read:{tree}"].ok
    assert got[f"deploy:{tree}"].title == f"{tree} unchanged"


async def test_a_changed_tree_is_a_deploy_seen(tmp_path, tree):
    check = check_for(tmp_path, tree)
    await check.run()
    old = tree_hash(tree)
    target = tree / "nginx.txt"
    target.write_text(target.read_text() + "\nchanged")
    new = tree_hash(tree)
    obs = (await by_key(check))[f"deploy:{tree}"]
    assert not obs.ok
    assert obs.title == f"deploy seen in {tree}"
    assert (obs.kind, obs.urgency, obs.owner) == (Kind.DRIFT, Urgency.MILD, Owner.BOTS)
    for value in (old[1], new[1]):
        assert value in obs.evidence
    assert f"{old[0]} file(s)" in obs.evidence and f"{new[0]} file(s)" in obs.evidence
    # the next unchanged run recovers it
    assert (await by_key(check))[f"deploy:{tree}"].ok


async def test_the_recorded_before_hash_is_the_baseline_of_a_recorded_switch(tmp_path, tree):
    """The state file holds what Atlas last saw of the tree: the recorded hash from before the
    switch, as the recording gives it. The tree now reads another hash, so it is a deploy seen,
    and the evidence names the recorded hash and its file count and the new ones."""
    (path,) = RECORDED["before"]
    before = RECORDED["before"][path]
    check = check_for(tmp_path, tree)
    check.state_path.parent.mkdir()
    check.state_path.write_text(json.dumps({str(tree): before}))
    files, digest = tree_hash(tree)
    obs = (await by_key(check))[f"deploy:{tree}"]
    assert not obs.ok
    assert obs.evidence == (
        f"hash {before['sha256']} ({before['files']} file(s)) became {digest} ({files} file(s))"
    )
    assert json.loads(check.state_path.read_text()) == {
        str(tree): {"files": files, "sha256": digest}
    }


async def test_a_file_added_to_the_tree_is_a_deploy_seen(tmp_path, tree):
    check = check_for(tmp_path, tree)
    await check.run()
    before = counted(tree)
    shutil.copy(FIXTURES / "statvfs.json", tree / "statvfs.json")
    obs = (await by_key(check))[f"deploy:{tree}"]
    assert not obs.ok
    assert f"{before} file(s)" in obs.evidence and f"{before + 1} file(s)" in obs.evidence


async def test_the_baseline_survives_a_restart(tmp_path, tree):
    await check_for(tmp_path, tree).run()
    (tree / "nginx.txt").write_text("changed")
    obs = (await by_key(check_for(tmp_path, tree)))[f"deploy:{tree}"]  # a new instance
    assert not obs.ok


async def test_the_state_file_is_written_atomically_and_holds_the_last_hash(tmp_path, tree):
    check = check_for(tmp_path, tree)
    await check.run()
    state = tmp_path / "state"
    assert [p.name for p in state.iterdir()] == ["deploys.json"]  # no temp file left behind
    files, digest = tree_hash(tree)
    assert json.loads((state / "deploys.json").read_text()) == {
        str(tree): {"files": files, "sha256": digest}
    }


async def test_an_unreadable_tree_is_a_check_failure(tmp_path, tree):
    gone = tmp_path / "no-such-tree"
    check = check_for(tmp_path, gone, tree)
    got = await by_key(check)
    obs = got[f"deploy-read:{gone}"]
    assert not obs.ok
    assert (obs.kind, obs.urgency, obs.owner) == (Kind.DOWN, Urgency.WARNING, Owner.BOTS)
    assert obs.title == f"Atlas cannot read {gone}"
    assert f"deploy:{gone}" not in got  # never reads as unchanged
    assert f"deploy:{gone}" in check.unknown_prefixes  # unseen, not gone
    assert got[f"deploy:{tree}"].ok and got[f"deploy-read:{tree}"].ok  # the others still report


async def test_a_file_inside_the_tree_that_cannot_be_read_fails_the_tree(tmp_path, tree):
    (tree / "dangling").symlink_to(tmp_path / "nowhere")
    got = await by_key(check_for(tmp_path, tree))
    assert not got[f"deploy-read:{tree}"].ok and f"deploy:{tree}" not in got


async def test_a_path_that_is_a_file_is_unreadable(tmp_path):
    got = await by_key(check_for(tmp_path, FIXTURES / "meminfo.txt"))
    assert not got[f"deploy-read:{FIXTURES / 'meminfo.txt'}"].ok


async def test_an_unreadable_run_keeps_the_last_hash(tmp_path, tree):
    check = check_for(tmp_path, tree)
    await check.run()
    shutil.move(tree, tmp_path / "moved")
    await check.run()  # unreadable: must not touch the baseline
    shutil.move(tmp_path / "moved", tree)
    assert (await by_key(check))[f"deploy:{tree}"].ok


async def test_a_state_file_that_is_not_json_fails_the_check(tmp_path, tree):
    check = check_for(tmp_path, tree)
    check.state_path.parent.mkdir()
    check.state_path.write_text("{not json")
    with pytest.raises(CheckFailed, match="state"):
        await check.run()


def test_the_schedule_and_confirmation(tmp_path, tree):
    check = check_for(tmp_path, tree)
    assert check.name == "deploys"
    assert check.interval == pace("deploys")["interval"]
    assert check.confirm == pace("deploys")["confirm"]
    assert check.absence_means_ok and not check.watches_production


async def test_a_folder_inside_the_tree_that_cannot_be_listed_fails_the_tree(
    tmp_path, tree, monkeypatch
):
    """Failure injection: listing the nested folder is refused (as a mode without read would)."""
    real = os.scandir
    blocked = tree / "web"

    def scandir(path="."):
        if str(path) == str(blocked):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    got = await by_key(check_for(tmp_path, tree))
    assert not got[f"deploy-read:{tree}"].ok and f"deploy:{tree}" not in got


# ---- a tree taken off the watch list ----------------------------------------------------


async def test_a_tree_taken_off_the_watch_list_stops_being_a_finding_silently(tmp_path, tree):
    """The recorded deployed tree's path is not on this machine, so it cannot be read here as
    a stopped mount cannot: the read finding (a warning) opens. After the restart without it in
    the watch list, the finding recovers, and silently: a warning is never DMed."""
    (old,) = RECORDED["before"]
    settings = Settings.from_env(ENVIRONMENT | {"ATLAS_STATE": str(tmp_path)}, WATCH)
    state = settings.state_dir / "deploys.json"
    step = pace("deploys")["interval"]
    before = Atlas(settings, [DeploysCheck([old, tree], state, **pace("deploys"))])
    assert await before.tick_once(TAKEN) == []
    found = before.store.find("deploys", f"deploy-read:{old}")
    assert (found.status, found.urgency) == ("open", Urgency.WARNING)
    after = Atlas(settings, [DeploysCheck([tree], state, **pace("deploys"))])  # the restart
    assert await after.tick_once(TAKEN + step) == []
    assert after.store.get(found.id).status == "recovered"
    assert not after.outbox.used_prefix("")  # nothing was ever queued


async def test_a_watched_tree_that_cannot_be_read_keeps_its_open_deploy_finding(tmp_path, tree):
    """Absence clears only what was seen to be gone: a watched tree that cannot be read this
    run (moved away, failure injection) keeps its open deploy-seen finding."""
    store = Store(tmp_path / "atlas.db")
    check = check_for(tmp_path, tree)
    step = check.interval

    def clock():
        return TAKEN

    runner = Runner(store, [check], clock=clock, **RUNNER)
    await runner.tick(TAKEN)
    target = tree / "nginx.txt"
    target.write_text(target.read_text() + "\nchanged")
    await runner.tick(TAKEN + step)
    seen = store.find("deploys", f"deploy:{tree}")
    assert seen.status == "open"
    shutil.move(tree, tmp_path / "moved")
    await runner.tick(TAKEN + 2 * step)
    assert store.get(seen.id).status == "open"
    assert store.find("deploys", f"deploy-read:{tree}").status == "open"


async def hangs_off_the_loop(check, release) -> tuple[float, object]:
    """Run the check while its state file hangs (a named pipe with no other end yet, as a
    stuck mount holds a read or a write): how long the event loop stalled, and what the run
    gave (its observations, or its error) once `release` opened the pipe's other end."""
    lock, released = threading.Lock(), []

    def once():  # the other end opens once, whichever comes first
        with lock:
            if not released:
                released.append(True)
                release()

    late = threading.Timer(5, once)  # never left hanging, whatever the code under test does
    late.daemon = True
    late.start()
    try:
        running = asyncio.ensure_future(check.run())
        started = time.monotonic()
        await asyncio.sleep(0.05)
        stalled = time.monotonic() - started
        assert not running.done()
        other_end = threading.Thread(target=once, daemon=True)
        other_end.start()
        await asyncio.wait({running})
        # The other end may still be finishing (a reader appending what it read): wait for it.
        await asyncio.to_thread(other_end.join, 5)
    finally:
        late.cancel()
    return stalled, running.exception() or running.result()


async def test_a_hung_state_file_read_leaves_the_event_loop_free(tmp_path, tree):
    """The state file is a named pipe with no writer yet: the read waits off the event loop,
    and the run answers once the state the check last saved (its real hash) comes through."""
    check = check_for(tmp_path, tree)
    await check.run()
    saved = check.state_path.read_text()
    check.state_path.unlink()
    os.mkfifo(check.state_path)

    def write():
        with open(check.state_path, "w") as pipe:
            pipe.write(saved)

    stalled, seen = await hangs_off_the_loop(check, write)
    assert stalled < 1
    assert {o.key: o.ok for o in seen} == {f"deploy-read:{tree}": True, f"deploy:{tree}": True}


async def test_a_hung_state_file_write_leaves_the_event_loop_free(tmp_path, tree):
    """The temp file the state is written through is a named pipe with no reader yet: the
    write waits off the event loop, and goes through once the pipe is read (a pipe cannot be
    synced to disk, so the run then ends with that error, which the runner reports)."""
    check = check_for(tmp_path, tree)
    await check.run()
    temp = check.state_path.with_name(check.state_path.name + ".tmp")
    os.mkfifo(temp)
    read = []

    def drain():
        with open(temp) as pipe:
            read.append(pipe.read())

    stalled, error = await hangs_off_the_loop(check, drain)
    assert stalled < 1
    assert json.loads(read[0]) == json.loads(check.state_path.read_text())
    assert isinstance(error, OSError)
