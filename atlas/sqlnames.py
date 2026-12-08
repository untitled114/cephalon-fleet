"""What counts as a plain SQL name: the one rule for every name Atlas puts into a query."""

import re

_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def is_plain_name(name: str) -> bool:
    """A letter or underscore, then letters, digits or underscores: nothing to quote or escape."""
    return _PLAIN.fullmatch(name) is not None


def is_plain_table(name: str) -> bool:
    """`table` or `schema.table`, each part a plain name."""
    parts = name.split(".")
    return len(parts) <= 2 and all(is_plain_name(part) for part in parts)
