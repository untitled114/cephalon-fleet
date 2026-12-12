"""Packaging: the image runs the exact Python and the exact versions his tests run."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIGEST = r"@sha256:[0-9a-f]{64}"


def test_the_image_runs_the_exact_python_the_tests_run():
    # One exact Python release, pinned by digest, and it is the release .python-version gives the
    # tests: a rebuilt image under the same tag changes nothing until a commit changes the line.
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    tested = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"3\.12\.\d+", tested), tested
    (base,) = re.findall(r"(?m)^FROM (\S+)", dockerfile)
    assert re.fullmatch(rf"python:{re.escape(tested)}-slim-[a-z]+{DIGEST}", base), base


def test_the_image_installs_exactly_the_versions_the_tests_run():
    # His dependencies at constraints.txt's versions, then the source, with no build step whose
    # tools a new release could change.
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    (uv,) = re.findall(r"(?m)^COPY --from=(\S+) /uv /usr/local/bin/uv$", dockerfile)
    assert re.fullmatch(rf"ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+{DIGEST}", uv), uv
    installs = re.findall(r"(?m)^RUN .*\binstall\b.*$", dockerfile)
    assert installs == [
        "RUN uv pip install --system --no-cache -r pyproject.toml -c constraints.txt"
    ], installs
