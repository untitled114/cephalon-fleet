"""Gift alerts grouped into sets, on the real alerts."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from amir.alerts.sets import group

from .conftest import DAGATH, EVENT_TAGS, EVENTS, HISTORY, NYX, TODAY, UNTAGGED, alerts_in

GIFTS = ["LotusGift"]


def sets_at(name, now, *, tags=GIFTS, include_untagged=True):
    return group(alerts_in(name), now, tags=tags, include_untagged=include_untagged)


def test_nyx_is_one_set_of_four():
    (found,) = sets_at(NYX, datetime(2024, 12, 14, 5, 5, tzinfo=UTC))

    assert found.key == "LotusGift:1734051600:1734670740"
    assert found.tag == "LotusGift"
    assert found.activation == datetime(2024, 12, 13, 1, 0, tzinfo=UTC)
    assert found.expiry == datetime(2024, 12, 20, 4, 59, tzinfo=UTC)
    assert found.alerts == alerts_in(NYX)  # in the feed's own order


def test_today_is_two_sets_of_two_oldest_first():
    found = sets_at(TODAY, datetime(2026, 11, 30, 16, 50, tzinfo=UTC))

    assert [s.key for s in found] == [
        "LotusGift:1794855600:1796065200",
        "LotusGift:1795809600:1796068800",
    ]
    assert [len(s.alerts) for s in found] == [2, 2]
    assert [s.alerts for s in sets_at(TODAY, datetime(2026, 11, 30, 19, 30, tzinfo=UTC))] == [
        alerts_in(TODAY)[2:]  # the other set ended at 19:00
    ]


def test_dagath_is_a_set_of_one():
    (found,) = sets_at(DAGATH, datetime(2026, 1, 15, 7, 16, tzinfo=UTC))

    assert found.key == "LotusGift:1768417200:1771441200"
    assert len(found.alerts) == 1


def test_untagged_are_five_sets_of_one():
    alerts = alerts_in(UNTAGGED)
    first = min(a.activation for a in alerts)

    found = group(alerts, first, tags=GIFTS, include_untagged=True)

    assert len(found) == 5
    assert all(s.tag is None and len(s.alerts) == 1 for s in found)
    assert found[0].key == ":1736524800:1736784000"


def test_a_set_is_over_at_its_expiry():
    expiry = datetime(2026, 2, 18, 19, 0, tzinfo=UTC)

    assert len(sets_at(DAGATH, expiry - timedelta(seconds=1))) == 1
    assert sets_at(DAGATH, expiry) == []


@pytest.mark.parametrize("name", [EVENTS, HISTORY])
def test_event_alerts_are_never_in_a_set(name):
    alerts = alerts_in(name)
    events = [a for a in alerts if a.tag in EVENT_TAGS]
    assert {a.tag for a in events} == EVENT_TAGS  # all three kinds are in both fixtures
    for now in sorted({a.activation + timedelta(minutes=1) for a in alerts}):
        found = group(alerts, now, tags=GIFTS, include_untagged=True)
        grouped = [a for s in found for a in s.alerts]
        assert not set(events) & set(grouped)
        wanted = {a.id for a in alerts if a not in events and a.expiry > now}
        assert {a.id for a in grouped} == wanted


def test_without_untagged_only_the_listed_tags_stay():
    now = datetime(2025, 1, 31, 21, 0, tzinfo=UTC)

    assert {s.tag for s in sets_at(HISTORY, now)} == {None, "LotusGift"}
    assert {s.tag for s in sets_at(HISTORY, now, include_untagged=False)} == {"LotusGift"}
    assert {s.tag for s in sets_at(HISTORY, now, tags=[])} == {None}
    assert sets_at(HISTORY, now, tags=[], include_untagged=False) == []


@pytest.mark.parametrize("blank", ["", "  ", None])
def test_no_tag_a_blank_tag_and_none_are_the_same(blank):
    """The feed leaves the key out for an untagged alert; the parser gives None. A blank tag is
    the same alert: same group, same key, and only `include_untagged` lets it in. No real feed
    has shown a blank tag, or two untagged alerts with one run (injected fault)."""
    alerts = alerts_in(UNTAGGED)
    now = alerts[0].activation
    blanked = [replace(a, tag=blank) for a in alerts]

    plain = group(alerts, now, tags=GIFTS, include_untagged=True)
    found = group(blanked, now, tags=GIFTS, include_untagged=True)
    assert [(s.key, s.tag) for s in found] == [(s.key, None) for s in plain]

    mixed = [replace(alerts[0], tag=blank), replace(alerts[0], id="twin")]
    (one,) = group(mixed, now, tags=GIFTS, include_untagged=True)
    assert len(one.alerts) == 2

    for tags in (GIFTS, [*GIFTS, ""]):  # the settings refuse a blank entry; here it names nothing
        assert group(blanked, now, tags=tags, include_untagged=False) == []


def test_two_tags_that_start_together_are_two_sets():
    """One of Nyx's four loses its tag, to show that the tag alone keeps two sets apart. No real
    feed has shown a gift and an untagged alert sharing a run (injected fault)."""
    alerts = alerts_in(NYX)
    mixed = [replace(alerts[0], tag=None), *alerts[1:]]

    found = group(mixed, alerts[0].activation, tags=GIFTS, include_untagged=True)

    assert sorted((s.key, len(s.alerts)) for s in found) == [
        (":1734051600:1734670740", 1),
        ("LotusGift:1734051600:1734670740", 3),
    ]


def test_times_that_share_a_key_share_a_set():
    """The key counts whole seconds, so a set may not be split by less. No real feed has shown
    a time with milliseconds (injected fault)."""
    alerts = alerts_in(NYX)
    odd = [replace(alerts[0], expiry=alerts[0].expiry + timedelta(milliseconds=400)), *alerts[1:]]

    (found,) = group(odd, alerts[0].activation, tags=GIFTS, include_untagged=True)

    assert len(found.alerts) == 4
