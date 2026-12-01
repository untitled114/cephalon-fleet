"""Duviri's moods: the order, the roll-forward and the card, from the real recordings.

`wfcd_duviri_live.json` holds one real record per mood (see the captured README). The order the
code follows must agree with the recording, never with a guess.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from amir import persona
from amir.config.settings import CyclesSettings
from amir.cycles.cards import STATE_COLORS, cycle_card
from amir.cycles.model import NEXT_STATE, WORLD_NAMES, roll_forward
from amir.worldstate.wfcd import CycleSnapshot, parse_cycles

FIXTURE = (
    Path(__file__).parent.parent / "fixtures" / "captured" / "2026-11-30" / "wfcd_duviri_live.json"
)
MOODS = ["joy", "anger", "envy", "sorrow", "fear"]
CYCLE = timedelta(hours=10)
MOOD = timedelta(hours=2)
DURATIONS = CyclesSettings().durations


@pytest.fixture(scope="module")
def records() -> dict[str, dict]:
    listed = json.loads(FIXTURE.read_bytes())["records"]
    return {r["mood"]: r for r in listed}


def snapshot(record: dict) -> CycleSnapshot:
    body = json.dumps({"duviriCycle": record["duviriCycle"]}).encode()
    cycles, errors = parse_cycles(body, worlds=["duviri"])
    assert errors == []
    return cycles["duviri"]


def moods_from(start: str) -> list[str]:
    out = [start]
    while len(out) < len(MOODS):
        out.append(NEXT_STATE[out[-1]])
    return out


def test_duviri_order_matches_the_recording(records):
    # The recording: joy, then anger, then envy, each starting where the last one ended.
    seen = [snapshot(records[m]) for m in ("joy", "anger", "envy")]
    for before, after in zip(seen, seen[1:], strict=False):
        assert after.expiry - before.expiry == MOOD
        assert NEXT_STATE[before.state] == after.state, (before.state, after.state)

    # Archived copies: where each mood sits on the 10-hour grid, counted from joy's slot.
    def slot(snap: CycleSnapshot) -> int:
        start = snap.expiry - MOOD
        return int(start.timestamp() % CYCLE.total_seconds() // MOOD.total_seconds())

    joy_slot = slot(snapshot(records["joy"]))
    order = moods_from("joy")
    for mood in ("sorrow", "fear"):
        assert order.index(mood) == (slot(snapshot(records[mood])) - joy_slot) % len(MOODS), mood
    # The whole chain closes after five moods.
    assert sorted(order) == sorted(MOODS) and NEXT_STATE[order[-1]] == "joy"


def test_duviri_rolls_through_all_five_moods(records):
    joy = snapshot(records["joy"])
    assert (joy.world, joy.state) == ("duviri", "joy")
    seen = []
    for step in range(len(MOODS) + 1):
        now = joy.expiry + step * MOOD
        rolled = roll_forward(joy, now, DURATIONS)
        seen.append(rolled.state)
        assert rolled.expiry == now + MOOD  # each state ends at its expiry, at that instant
    assert seen == [*MOODS[1:], "joy", "anger"]
    # Past a late feed: more than an hour behind still lands in the right mood.
    late = roll_forward(joy, joy.expiry + timedelta(hours=3, minutes=5), DURATIONS)
    assert late.state == "envy" and late.expiry == joy.expiry + timedelta(hours=4)


def test_duviri_card_shows_mood_next_and_when(records):
    joy = snapshot(records["joy"])
    seen_at = datetime(2026, 11, 30, 17, 16, 53, tzinfo=UTC)  # 12:16 ET, the recording
    card = cycle_card(roll_forward(joy, seen_at, DURATIONS))

    unix = 1796061600  # 13:00 ET
    assert int(joy.expiry.timestamp()) == unix
    assert joy.expiry.astimezone(ZoneInfo("America/New_York")).hour == 13
    assert card.title == "Duviri" == WORLD_NAMES["duviri"]
    assert card.description == (
        "Duviri is in **Joy**. Agreeable weather, and I mean to enjoy it.\n\n"
        f"Anger arrives <t:{unix}:R>, at <t:{unix}:t>."
    )
    assert card.footer == persona.footer("Cycle times via warframestat.us")
    assert card.timestamp is None


def test_every_mood_has_its_own_colour_and_voice(records):
    cards = [cycle_card(snapshot(records[m])) for m in MOODS]
    assert len({c.color for c in cards}) == 5
    assert len({c.description.split("\n\n")[0] for c in cards}) == 5
    assert not {STATE_COLORS[m] for m in MOODS} & {
        STATE_COLORS[s] for s in ("day", "night", "warm", "cold", "fass", "vome")
    }
    for mood, card in zip(MOODS, cards, strict=True):
        first, change = card.description.split("\n\n")
        assert f"**{mood.capitalize()}**" in first
        assert change.startswith(f"{NEXT_STATE[mood].capitalize()} arrives <t:")
        for text in (first, change):
            assert text.isascii() and "<@" not in text, text


def test_the_other_three_worlds_read_as_they_always_did():
    expected = {
        ("cetus", "day"): (
            "It is **Day** on the Plains. Pleasant enough, and the Eidolons keep away.",
            "Nightfall",
            0xE0B04A,
        ),
        ("cetus", "night"): (
            "It is **Night** on the Plains. Eidolons are abroad; do mind your step.",
            "Daybreak",
            0x2C3E66,
        ),
        ("vallis", "warm"): (
            "The Vallis is **Warm**, briefly. Do make the most of it.",
            "The cold returns",
            0xD9822B,
        ),
        ("vallis", "cold"): (
            "The Vallis is **Cold**, as is its custom.",
            "The thaw comes",
            0x5DA9E9,
        ),
        ("cambion", "fass"): ("**Fass** holds the Drift, for now.", "Vome takes over", 0xB5653A),
        ("cambion", "vome"): ("**Vome** holds the Drift, for now.", "Fass takes over", 0x4A6FA5),
    }
    expiry = datetime(2026, 11, 30, 18, tzinfo=UTC)
    for (world, state), (line, change, colour) in expected.items():
        card = cycle_card(CycleSnapshot(world, state, expiry))
        assert card.description == f"{line}\n\n{change} <t:1796061600:R>, at <t:1796061600:t>."
        assert card.color == colour
        assert card.title == WORLD_NAMES[world]


def test_world_states_model_chain_voice_and_colours_agree():
    from amir.cycles.model import WORLD_STATES

    assert WORLD_STATES.keys() == WORLD_NAMES.keys()
    for world, states in WORLD_STATES.items():
        for state in states:
            assert NEXT_STATE[state] in states, (world, state)  # closed under NEXT_STATE
            assert state in STATE_COLORS
            assert persona.cycle_state_line(world, state)
            assert persona.cycle_change_line(state, "R", "T")
    assert {s for states in WORLD_STATES.values() for s in states} == NEXT_STATE.keys()
