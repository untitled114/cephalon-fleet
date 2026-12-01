"""The registry of optional rules: none is part of the public Axiom, and a missing add-on is
normal unless the deployment requires it (AXIOM_REQUIRE_LIVE_RULES=1)."""

import importlib.abc
import sys

import pytest

from axiom_core import rules


def test_no_rule_is_installed_without_the_add_on(without_live_rules):
    assert rules.installed() == ()


def test_a_missing_add_on_is_normal_unless_required(without_live_rules, monkeypatch):
    monkeypatch.delenv("AXIOM_REQUIRE_LIVE_RULES", raising=False)
    rules.require()
    monkeypatch.setenv("AXIOM_REQUIRE_LIVE_RULES", "1")
    with pytest.raises(RuntimeError, match="AXIOM_REQUIRE_LIVE_RULES"):
        rules.require()


class _BrokenInside(importlib.abc.MetaPathFinder):
    """The add-on is there but one of its own imports is missing (failure injection)."""

    def find_spec(self, name, path=None, target=None):
        if name == "axiom_core.live_rules":
            raise ModuleNotFoundError("No module named 'psycopg2'", name="psycopg2")
        return None


def test_a_broken_add_on_is_raised_not_read_as_missing(monkeypatch):
    monkeypatch.delitem(sys.modules, "axiom_core.live_rules", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_BrokenInside(), *sys.meta_path])
    rules._reset()
    try:
        with pytest.raises(ModuleNotFoundError) as error:
            rules.installed()
        assert error.value.name == "psycopg2"
    finally:
        rules._reset()


def test_the_base_rule_contributes_nothing():
    rule = rules.Rule()
    assert rule.label == "" and rule.jobs(object()) == []
