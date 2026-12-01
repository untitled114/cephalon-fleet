"""Rules that plug into Axiom. They live in an optional add-on (axiom_core.live_rules); the core
never names one, it reads whichever are installed. Without the add-on there are none; a deployment
that needs them sets AXIOM_REQUIRE_LIVE_RULES=1 and calls require() as it starts."""

from __future__ import annotations

import os
from typing import Any

from .components import optional

ADD_ON = "axiom_core.live_rules"
REQUIRED = "AXIOM_REQUIRE_LIVE_RULES"


class Rule:
    """One rule: what an operator reads it as, and the jobs it adds to the scheduler. The defaults
    contribute nothing."""

    label: str = ""

    def jobs(self, axiom: Any) -> list:
        return []


_installed: tuple[Rule, ...] | None = None


def installed() -> tuple[Rule, ...]:
    """The installed rules, in the add-on's order; () without the add-on. Loaded once."""
    global _installed
    if _installed is None:
        add_on = optional(ADD_ON)
        _installed = tuple(add_on.RULES) if add_on else ()
    return _installed


def require() -> None:
    """Refuse to go on without the rules when the deployment requires them."""
    if os.environ.get(REQUIRED) == "1" and not installed():
        raise RuntimeError(
            f"Axiom's live rules add-on is required ({REQUIRED}=1) but isn't installed"
        )


def _reset() -> None:
    """Forget the loaded rules (tests switch the add-on in and out)."""
    global _installed
    _installed = None
