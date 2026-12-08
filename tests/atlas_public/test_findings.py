"""Findings: the data model Atlas reasons in."""

from dataclasses import FrozenInstanceError, fields

import pytest

from atlas.findings import Finding, Kind, Observation, Owner, Urgency

from .recorded import FIXTURES


def test_the_vocabulary_is_the_agreed_one():
    assert {k.name for k in Kind} == {
        "DOWN",
        "QUIETLY_WRONG",
        "HEADING_FOR_A_WALL",
        "EXPOSURE",
        "DRIFT",
    }
    assert {u.name for u in Urgency} == {"CRITICAL", "WARNING", "MILD"}
    # The two owner labels the code gives itself; every other one is the watch list's.
    assert (Owner.BOTS, Owner.OWNER) == ("bots", "owner")


def test_a_finding_is_an_observation_plus_its_bookkeeping():
    names = [f.name for f in fields(Observation)]
    assert names == [
        "check",
        "key",
        "ok",
        "kind",
        "urgency",
        "owner",
        "title",
        "evidence",
        "affects",
        "first_check",
        "fingerprint",  # keyword-only, so a Finding's own fields can follow it
    ]
    assert issubclass(Finding, Observation)
    extra = [f.name for f in fields(Finding)][len(names) :]
    assert extra == [
        "id",
        "first_seen",
        "last_seen",
        "status",
        "accepted_reason",
        "evidence_hash",
        "recovered_at",
    ]


def test_an_observation_is_immutable():
    state = (FIXTURES / "systemctl_show" / "nginx.txt").read_text()
    active = next(x for x in state.splitlines() if x.startswith("ActiveState="))
    obs = Observation(
        "unit_active",
        "nginx",
        active == "ActiveState=active",
        Kind.DOWN,
        Urgency.MILD,
        Owner.BOTS,
        "nginx state",
        active,
        "the site answers nobody",
        "systemctl status nginx",
    )
    with pytest.raises(FrozenInstanceError):
        obs.ok = False
