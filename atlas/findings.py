"""The data model: what Atlas observes and what he keeps track of."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Kind(str, Enum):
    DOWN = "down"
    QUIETLY_WRONG = "quietly_wrong"
    HEADING_FOR_A_WALL = "heading_for_a_wall"
    EXPOSURE = "exposure"
    DRIFT = "drift"


class Urgency(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"
    MILD = "mild"


class Owner:
    """Whose a finding is: a free label, each with its display name in the watch list's owners
    (config). These two the code gives itself; the watch list names every other one."""

    BOTS = "bots"  # Atlas and the bots: what Atlas reads of the host, and his own failures
    OWNER = "owner"  # the owner himself


@dataclass(frozen=True)
class Observation:
    """One reading of one check. `evidence` is names-only: never a secret value.

    `fingerprint` is the condition and its band ("disk / above crit", "missed 2026-12-07
    16:46"), without the live reading the evidence shows: an accepted finding reopens when it
    changes, not when a reading moves inside its band. Empty means the evidence is the
    condition."""

    check: str
    key: str
    ok: bool
    kind: Kind
    urgency: Urgency
    owner: str  # a label of the watch list's owners
    title: str
    evidence: str
    affects: str
    first_check: str
    fingerprint: str = field(default="", kw_only=True)


@dataclass(frozen=True)
class Finding(Observation):
    """An observation Atlas has been tracking. `status` is open, recovered or accepted;
    `recovered_at` minus `first_seen` is how long the problem lasted."""

    id: int
    first_seen: datetime
    last_seen: datetime
    status: str
    accepted_reason: str | None
    evidence_hash: str
    recovered_at: datetime | None = None
