"""Deploys seen: a deployed tree's content changed since Atlas last looked.

The hash is tree_hash below. A change is a mild DRIFT finding the digest lists and a later
code reading can pick up. Atlas keeps the last hash per tree in his own state file.
A tree taken off the watch list stops being a finding (its open ones clear); a watched tree
that cannot be read keeps its deploy finding as it was. The trees and the state file are read
and written in a thread: a mount that hangs holds that thread, never the event loop.
"""

import asyncio
import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path

from atlas.findings import Kind, Observation, Owner, Urgency
from atlas.runner import CheckFailed, Confirm

SKIPPED_DIRS = (".venv", "__pycache__", ".git")


def _raise(error: OSError) -> None:
    raise error


def tree_hash(top: Path) -> tuple[int, str]:
    """(file count, sha256) of a tree: a sorted walk skipping .venv, __pycache__ and .git, each
    file contributing its relative path, a NUL and the sha256 digest of its content. A tree that
    cannot be walked or a file that cannot be read raises OSError: Atlas must never read a
    missing folder as "unchanged"."""
    top = Path(top)
    if not top.is_dir():
        raise NotADirectoryError(str(top))
    digest, count = hashlib.sha256(), 0
    for root, dirs, names in os.walk(top, onerror=_raise):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        for name in sorted(names):
            path = os.path.join(root, name)
            digest.update(os.path.relpath(path, top).encode() + b"\0")
            with open(path, "rb") as handle:
                digest.update(hashlib.sha256(handle.read()).digest())
            count += 1
    return count, digest.hexdigest()


class DeploysCheck:
    name = "deploys"
    watches_production = False
    # Its keys name the watched trees: a tree taken off the watch list clears its findings.
    absence_means_ok = True

    def __init__(
        self, trees: list[Path], state_path: Path, *, interval: timedelta, confirm: Confirm
    ):
        self.interval, self.confirm = interval, confirm
        self.trees = [Path(t) for t in trees]
        self.state_path = Path(state_path)
        self.unknown_prefixes: set[str] = set()

    async def run(self) -> list[Observation]:
        self.unknown_prefixes = set()
        state = await asyncio.to_thread(self._load)
        observations: list[Observation] = []
        for tree in self.trees:
            try:
                files, sha = await asyncio.to_thread(tree_hash, tree)
            except OSError as exc:  # this tree only: the others still report
                observations.append(self._read(tree, False, type(exc).__name__))
                self.unknown_prefixes.add(f"deploy:{tree}")  # unseen, not gone
                continue
            observations.append(self._read(tree, True, "read"))
            observations.append(self._deploy(tree, state.get(str(tree)), files, sha))
            state[str(tree)] = {"files": files, "sha256": sha}
        await asyncio.to_thread(self._save, state)
        return observations

    def _load(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise CheckFailed(f"Atlas's deploy state file ({type(exc).__name__})") from exc
        return state

    def _save(self, state: dict) -> None:
        """Atomic: write a temp file beside the state file, then rename it over."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.state_path.with_name(self.state_path.name + ".tmp")
        with open(temp, "w") as handle:
            handle.write(json.dumps(state, indent=1) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.state_path)

    def _deploy(self, tree: Path, last: dict | None, files: int, sha: str) -> Observation:
        changed = last is not None and last["sha256"] != sha
        evidence = (
            f"hash {last['sha256']} ({last['files']} file(s)) became {sha} ({files} file(s))"
            if changed
            else f"hash {sha} ({files} file(s))"
        )
        return Observation(
            check=self.name,
            key=f"deploy:{tree}",
            ok=not changed,
            kind=Kind.DRIFT,
            urgency=Urgency.MILD,
            owner=Owner.BOTS,
            title=f"deploy seen in {tree}" if changed else f"{tree} unchanged",
            evidence=evidence,
            affects=f"what runs from {tree}",
            first_check=f"ls -lt {tree} | head; the deploy log for {tree}",
        )

    def _read(self, tree: Path, ok: bool, detail: str) -> Observation:
        return Observation(
            check=self.name,
            key=f"deploy-read:{tree}",
            ok=ok,
            kind=Kind.DOWN,
            urgency=Urgency.WARNING,
            owner=Owner.BOTS,
            title=f"Atlas cannot read {tree}" if not ok else f"{tree} reads fine",
            evidence=detail,
            affects=f"deploys of {tree} go unseen",
            first_check=f"ls -ld {tree}; the permissions Atlas's user has on it",
        )
