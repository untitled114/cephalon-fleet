"""What a secret-looking name is, and whether a text carries one next to a value.

carries_secret_value is the guard on every DM: the outbox never stores a text it matches.
"""

import re

SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSWORD", re.IGNORECASE)

# A word holding a secret-like name, then = or :, then a value (anything but whitespace).
# The name and the value may be quoted ("NAME": "value" in JSON, 'NAME': 'value' in a repr).
_QUOTE = r"""["']?"""
_NAME_THEN_VALUE = re.compile(
    r"[A-Za-z0-9_.-]*(?:"
    + SECRET_NAME.pattern
    + r")[A-Za-z0-9_.-]*"
    + _QUOTE
    + r"\s*[=:]\s*"
    + _QUOTE
    + r"\S",
    re.IGNORECASE,
)


def carries_secret_value(text: str) -> bool:
    return _NAME_THEN_VALUE.search(text) is not None
