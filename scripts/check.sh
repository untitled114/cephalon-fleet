#!/usr/bin/env bash
# The definition of "passing" for this repository. CI runs exactly this script.
#
#   scripts/check.sh [--stage amir|lumen|axiom|atlas|shell|all]     (default: all)
#
# Every project's stage builds its environment under .ci/ from pinned requirements only, on a
# uv-managed Python, so a laptop and CI resolve the same interpreter and packages.
#   amir    Amir's own project: tests with his coverage gate, ruff check and format
#   lumen   Lumen's own project: tests at 96% coverage, ruff check and format
#   axiom   Axiom's machinery on Python 3.11 with pinned versions: its tests at 96% coverage,
#           black, isort and ruff
#   atlas   Atlas on Python 3.12 with pinned versions: his tests at 96% coverage, black, isort
#           and ruff
#   shell   shellcheck 0.11.0 on every shell script git tracks
# Every run first checks that CI has one job for each of these stages, so none is left out of CI.
# A skipped test fails its stage. Exit status 0 only if every selected stage passes.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CI="$ROOT/.ci"
export UV_PYTHON_PREFERENCE=only-managed
# Every pytest run loads scripts/check_no_skips.py: a skipped test fails its stage.
export PYTHONPATH="$ROOT/scripts"
PYTEST=(-m pytest -q -p no:cacheprovider -p check_no_skips)
# Each stage runs one exact Python release, so a new release changes nothing until a commit
# changes it here. Lumen's and Amir's are their projects' .python-version (uv sync reads Amir's).
# The linters come from each stage's pinned requirements, as the tests do.
PY_AXIOM="3.11.16"
PY_ATLAS="3.12.14"

ALL_STAGES=(amir lumen axiom atlas shell)
stage="all"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --stage) stage="${2:?--stage needs a name}"; shift ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

# mkenv NAME PYTHON REQUIREMENTS: an environment that matches REQUIREMENTS exactly.
mkenv() {
    local dir="$CI/$1"
    uv venv --quiet --allow-existing --python "$2" "$dir" &&
        uv pip sync --quiet --python "$dir/bin/python" "$ROOT/$3" &&
        echo "$dir/bin/python"
}

run_amir() {
    cd "$ROOT/amir" &&
        UV_PROJECT_ENVIRONMENT="$CI/amir" uv sync --quiet --frozen &&
        "$CI/amir/bin/python" "${PYTEST[@]}" &&
        "$CI/amir/bin/ruff" check . &&
        "$CI/amir/bin/ruff" format --check .
}

run_lumen() {
    local py
    py="$(mkenv lumen "$(<"$ROOT/lumen-bot/.python-version")" lumen-bot/constraints.txt)" || return 1
    cd "$ROOT/lumen-bot" &&
        "$py" "${PYTEST[@]}" tests \
            --cov=. --cov-report=term-missing:skip-covered --cov-fail-under=96 &&
        "$py" -m ruff check . &&
        "$py" -m ruff format --check .
}

run_axiom() {
    local py
    py="$(mkenv axiom "$PY_AXIOM" axiom/requirements.txt)" || return 1
    cd "$ROOT" &&
        uv pip check --python "$py" &&
        "$py" "${PYTEST[@]}" tests/axiom/machinery \
            --cov=axiom --cov-report=term-missing:skip-covered --cov-fail-under=96 &&
        "$py" -m black --check --quiet axiom tests &&
        "$py" -m isort --check-only --quiet axiom tests &&
        "$py" -m ruff check --quiet axiom tests
}

run_atlas() {
    local py
    py="$(mkenv atlas "$PY_ATLAS" atlas/requirements.txt)" || return 1
    cd "$ROOT" &&
        uv pip check --python "$py" &&
        "$py" "${PYTEST[@]}" tests/atlas_public \
            --cov=atlas --cov-report=term-missing:skip-covered --cov-fail-under=96 &&
        "$py" -m black --check --quiet atlas tests/atlas_public &&
        "$py" -m isort --check-only --quiet atlas tests/atlas_public &&
        "$py" -m ruff check --quiet atlas tests/atlas_public
}

run_shell() {
    cd "$ROOT" &&
        git ls-files -z '*.sh' | xargs -0 uvx --quiet --from shellcheck-py==0.11.0.1 shellcheck
}

# CI runs one job per stage, from its own list in ci.yml: a stage missing there would never run
# in CI. The list is read in its one-line form, `stage: [a, b]`; any other form fails, and says so.
ci_runs_every_stage() {
    local listed
    listed="$(sed -n 's/^ *stage: \[\(.*\)\]$/\1/p' "$ROOT/.github/workflows/ci.yml" |
        tr -d ' ' | tr ',' ' ')"
    if [[ -z "$listed" ]]; then
        echo "ci.yml: no one-line 'stage: [...]' list found (this script reads only that form)" >&2
        return 1
    fi
    if [[ "$listed" != "${ALL_STAGES[*]}" ]]; then
        echo "CI's jobs ($listed) are not this script's stages (${ALL_STAGES[*]})" >&2
        return 1
    fi
}

stages=()
if [[ "$stage" == all ]]; then
    stages=("${ALL_STAGES[@]}")
else
    for s in "${ALL_STAGES[@]}"; do
        [[ "$s" == "$stage" ]] && stages=("$s")
    done
fi
[[ ${#stages[@]} -gt 0 ]] || { echo "unknown stage: $stage" >&2; exit 2; }
ci_runs_every_stage || { echo "FAILED: CI's jobs"; exit 1; }

failed=()
for s in "${stages[@]}"; do
    echo "=== $s"
    if ( "run_$s" ); then
        echo "PASS $s"
    else
        echo "FAIL $s"
        failed+=("$s")
    fi
done
if [[ ${#failed[@]} -gt 0 ]]; then
    echo "FAILED: ${failed[*]}"
    exit 1
fi
echo "ALL PASSED: ${stages[*]}"
