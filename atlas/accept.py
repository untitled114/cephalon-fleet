"""The owner accepts a finding: "accept <id> <reason>". The reason is required.

An accepted finding goes quiet (no alert, no line in the digest's finding sections) until its
condition changes, when the store reopens it: the observation's fingerprint, or its evidence
when it has none. FLEET still lists an accepted unit or container, as "accepted". Only the
owner's DMs reach `handle` (the client enforces that).
"""

import re
from dataclasses import dataclass
from datetime import datetime

from atlas.store import Store

_WORD = re.compile(r"\s*accept\b", re.IGNORECASE)
_ACCEPT = re.compile(r"\s*accept\s+#?(\d+)\s+(\S.*?)\s*", re.IGNORECASE | re.DOTALL)

USAGE = "To accept a finding: accept <id> <reason>. The reason is required."
# The reason is stored and read back in the reply: one longer than this gets the usage reply.
MAX_REASON = 500
# SQLite's INTEGER is a signed 64-bit number: no finding has a larger id, and a larger one
# cannot even be looked up.
SQLITE_MAX_ID = 2**63 - 1


@dataclass(frozen=True)
class Accept:
    finding_id: int
    reason: str


def parse(text: str) -> Accept | None:
    """`accept <id> <reason>` (an optional "#" before the id); None for anything else,
    including an accept with no reason or one over MAX_REASON characters. An id beyond
    SQLite's range reads as SQLITE_MAX_ID + 1, however many digits it has."""
    found = _ACCEPT.fullmatch(text)
    if found is None or len(found.group(2)) > MAX_REASON:
        return None
    return Accept(_finding_id(found.group(1)), found.group(2))


def _finding_id(digits: str) -> int:
    significant = digits.lstrip("0") or "0"
    if len(significant) > len(str(SQLITE_MAX_ID)):
        return SQLITE_MAX_ID + 1  # never int() of a huge string (Python caps its digits)
    return min(int(significant), SQLITE_MAX_ID + 1)


def apply(store: Store, accept: Accept, at: datetime) -> None:
    """Accept the finding. Raises KeyError for an unknown id, ValueError if it is not open."""
    store.accept(accept.finding_id, accept.reason, at)


def handle(store: Store, text: str, at: datetime) -> str | None:
    """The reply to the owner's message, or None when it is not an accept command."""
    if _WORD.match(text) is None:
        return None
    accept = parse(text)
    if accept is None:
        return USAGE
    if accept.finding_id > SQLITE_MAX_ID:
        return f"No finding #{_ACCEPT.fullmatch(text).group(1)}."
    try:
        apply(store, accept, at)
    except KeyError:
        return f"No finding #{accept.finding_id}."
    except ValueError:
        status = store.get(accept.finding_id).status
        return f"Finding #{accept.finding_id} is {status}; nothing to accept."
    title = store.get(accept.finding_id).title
    return (
        f"Accepted #{accept.finding_id}: {title}. Reason: {accept.reason}. "
        "I'll stay quiet about it unless its condition changes, not only a reading in it."
    )
