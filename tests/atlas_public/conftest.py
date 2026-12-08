"""Every public test runs with no add-on (atlas.config.add_on gives None), whether one is
installed or not.

A test marked `tree_add_on` opts out and sees the tree as it is: an add-on, when one is
installed, else none.

The fixtures at the end are the ones the outbox, client and acceptance tests share."""

import pytest

from atlas import config as atlas_config
from atlas.outbox import Outbox
from atlas.store import Store

from .helpers import Clock, build_findings
from .recorded import OUTBOX_BACKOFF


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "tree_add_on: the test runs with the tree's own add-on situation"
    )


@pytest.fixture(autouse=True)
def no_add_on(request, monkeypatch):
    if request.node.get_closest_marker("tree_add_on") is None:
        monkeypatch.setattr(atlas_config, "add_on", lambda: None)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "atlas.db")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def findings(tmp_path):
    """The recorded snapshot's two problems, by key (journal, container:batch)."""
    return build_findings(tmp_path)


@pytest.fixture
def journal(findings):
    return findings["journal"]


@pytest.fixture
def box(store, clock):
    return Outbox(store, clock=clock, backoff=OUTBOX_BACKOFF)
