"""An unfamiliar mood, or any odd field of Duviri's, keeps Duviri's card as it is and stops no
other world. Real snapshots with something changed in them (injected faults)."""

import json
import logging
from datetime import timedelta

import pytest

from amir.config.settings import CyclesSettings
from amir.cycles.model import roll_forward
from amir.cycles.service import CycleService
from amir.publishing.gate import GatedWriter
from amir.storage.repos import CycleCardRepo, PreviewRepo
from amir.worldstate.wfcd import parse_cycles

from ..faults import FAULTS, body, paths, with_fault
from .test_service import RecordingSender

WORLDS = ["cetus", "vallis", "cambion", "duviri"]
DURATIONS = CyclesSettings().durations
CAPTURE = "wfcd_pc_baro_present.json"


@pytest.fixture
def doc(captured):
    """The community feed's four worlds, as captured on 2026-10-24."""
    whole = json.loads(captured(CAPTURE))
    return {key: whole[key] for key in ("cetusCycle", "vallisCycle", "cambionCycle", "duviriCycle")}


def make(db, clock, worlds=WORLDS):
    sender = RecordingSender()
    writer = GatedWriter(sender, PreviewRepo(db, clock), enabled=True)
    service = CycleService(
        writer, CycleCardRepo(db), worlds=worlds, durations=DURATIONS, clock=clock
    )
    return service, sender


def snapshots(doc):
    return parse_cycles(body(doc), WORLDS)[0]


def unknown_logs(caplog):
    return [r.getMessage() for r in caplog.records if "unknown state" in r.getMessage()]


@pytest.mark.parametrize("first", [True, False], ids=["no card yet", "a card is up"])
@pytest.mark.parametrize(
    "state",
    ["wonder", "Joy!", "day", "x" * 5000, "a\nb", "\ud800", " "],
    ids="unseen odd another-worlds long two-lines half blank".split(),
)
async def test_an_unknown_mood_keeps_the_card_and_is_logged_once(
    db, clock, doc, caplog, state, first
):
    """Moods no feed has shown, and another world's (injected), over several polls."""
    caplog.set_level(logging.INFO)
    service, sender = make(db, clock)
    if not first:
        await service.apply_snapshots(snapshots(doc))
        await service.tick()
    held = [s for s in service.current() if s.world == "duviri"]
    odd = with_fault(doc, ("duviriCycle", "state"), state)
    changed = with_fault(odd, ("cetusCycle", "state"), doc["cetusCycle"]["state"])
    for _ in range(3):
        await service.apply_snapshots(snapshots(changed))
        await service.tick()

    assert [s for s in service.current() if s.world == "duviri"] == held
    assert service.failing() == {}
    titles = sorted(card.title for call in sender.sends() for card in call[2])
    duviri = [] if first else ["Duviri"]
    assert titles == sorted(["Plains of Eidolon", "Orb Vallis", "Cambion Drift", *duviri])
    (line,) = unknown_logs(caplog)
    assert "world=duviri" in line and len(line) < 200 and line.isprintable()

    await service.apply_snapshots(snapshots(with_fault(doc, ("duviriCycle", "state"), "awe")))
    assert len(unknown_logs(caplog)) == 2  # another one is news


async def test_the_held_mood_rolls_on_and_a_known_one_takes_over_again(db, clock, doc):
    """Injected: one mood nobody knows in between."""
    service, sender = make(db, clock)
    await service.apply_snapshots(snapshots(doc))
    await service.tick()
    held = snapshots(doc)["duviri"]
    clock.advance((held.expiry - clock.now()).total_seconds() + 60)
    await service.apply_snapshots(snapshots(with_fault(doc, ("duviriCycle", "state"), "wonder")))
    await service.tick()
    assert service.current()[-1] == roll_forward(held, clock.now(), DURATIONS)

    later = with_fault(doc, ("duviriCycle", "state"), "fear")
    when = (service.current()[-1].expiry + timedelta(hours=1)).isoformat()
    later = with_fault(later, ("duviriCycle", "expiry"), when)
    await service.apply_snapshots(snapshots(later))
    await service.tick()

    assert service.current()[-1].state == "fear"
    assert "Fear" in sender.edits()[-1][3][0].description


@pytest.mark.parametrize("fault", FAULTS)
async def test_no_odd_duviri_field_stops_another_world(db, clock, doc, fault):
    """Every field of Duviri's entry, at any depth, with every fault (injected)."""
    for path in [(), *paths(doc["duviriCycle"])]:
        odd = with_fault(doc, ("duviriCycle", *path), FAULTS[fault])

        snaps, errors = parse_cycles(body(odd), WORLDS)

        service, _ = make(db, clock)
        await service.apply_snapshots(snaps)
        await service.tick()
        worlds = [s.world for s in service.current()]
        assert worlds[:3] == WORLDS[:3], path
        assert service.failing() == {}, path
        assert len(errors) <= 1 and all(e.startswith("duviriCycle") for e in errors)
        if path == ("choices",) or path[:1] == ("choices",):
            assert worlds == WORLDS and errors == []


@pytest.mark.parametrize("world,state", [("cetus", "fass"), ("vallis", "joy"), ("duviri", "warm")])
async def test_another_worlds_state_is_unknown_here(db, clock, doc, world, state):
    """Injected: he has no words for it, so the card could not be made."""
    service, _ = make(db, clock)
    await service.apply_snapshots(snapshots(doc))
    before = service.current()

    await service.apply_snapshots(snapshots(with_fault(doc, (f"{world}Cycle", "state"), state)))
    await service.tick()

    assert service.current() == before and service.failing() == {}
