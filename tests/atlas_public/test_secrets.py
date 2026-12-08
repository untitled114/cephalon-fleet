"""What a secret-looking name is, as the guard on every DM reads it."""

import re

import pytest

from atlas.secrets import SECRET_NAME, carries_secret_value

from .helpers import LOWER_CASE_SECRET_NAME, SECRET_NAMES, TREE_HASH

NAMES = [*SECRET_NAMES.values(), LOWER_CASE_SECRET_NAME]


def test_each_example_name_holds_one_word_alone():
    for word, name in SECRET_NAMES.items():
        assert [w for w in SECRET_NAMES if re.search(w, name, re.IGNORECASE)] == [word]


@pytest.mark.parametrize("name", NAMES)
def test_the_name_pattern_matches_every_name_the_guard_names(name):
    # The guard only widened how a name is written (quotes), not which names count.
    assert SECRET_NAME.search(name)


@pytest.mark.parametrize("name", NAMES)
def test_a_secret_name_counts_with_a_value_after_it_and_not_without(name):
    assert carries_secret_value(f"{name}={TREE_HASH}")
    assert carries_secret_value(f'"{name}": "{TREE_HASH}"')
    assert not carries_secret_value(name)
