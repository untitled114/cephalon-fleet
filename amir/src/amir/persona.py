"""Amir Beckett's voice. Pure text helpers: no discord imports."""


def footer(label: str) -> str:
    return f"Amir Beckett · {label}"


def baro_warning_title() -> str:
    return "Baro Ki'Teer is expected"


def baro_arrival_title(location: str) -> str:
    return f"Baro Ki'Teer has arrived at {location}"


def baro_departure_title() -> str:
    return "Last call for Baro Ki'Teer"


def baro_stock_continued_title(part: int) -> str:
    return f"Baro Ki'Teer's wares, continued ({part})"


_CYCLE_STATE_LINES = {
    ("cetus", "day"): "It is **Day** on the Plains. Pleasant enough, and the Eidolons keep away.",
    ("cetus", "night"): "It is **Night** on the Plains. Eidolons are abroad; do mind your step.",
    ("vallis", "warm"): "The Vallis is **Warm**, briefly. Do make the most of it.",
    ("vallis", "cold"): "The Vallis is **Cold**, as is its custom.",
    ("cambion", "fass"): "**Fass** holds the Drift, for now.",
    ("cambion", "vome"): "**Vome** holds the Drift, for now.",
    ("duviri", "joy"): "Duviri is in **Joy**. Agreeable weather, and I mean to enjoy it.",
    ("duviri", "anger"): "Duviri is in **Anger**. Best not to stand near anything fragile.",
    ("duviri", "envy"): "Duviri is in **Envy**. Everyone wants what you have; do keep it close.",
    ("duviri", "sorrow"): "Duviri is in **Sorrow**. A quiet spell; mind the rain.",
    ("duviri", "fear"): "Duviri is in **Fear**. I shall be indoors, should anyone ask.",
}

_CYCLE_CHANGES = {
    "day": "Daybreak",
    "night": "Nightfall",
    "warm": "The thaw comes",
    "cold": "The cold returns",
    "fass": "Fass takes over",
    "vome": "Vome takes over",
    "joy": "Joy arrives",
    "anger": "Anger arrives",
    "envy": "Envy arrives",
    "sorrow": "Sorrow arrives",
    "fear": "Fear arrives",
}


def cycle_state_line(world: str, state: str) -> str:
    """One open world's current state, as a sentence."""
    return _CYCLE_STATE_LINES[(world, state)]


def cycle_change_line(next_state: str, relative: str, clock_time: str) -> str:
    """When the next state begins; `relative` and `clock_time` are Discord timestamps."""
    return f"{_CYCLE_CHANGES[next_state]} {relative}, at {clock_time}."


# What a set's posts are called, by its tag: (the first of its name, any other). No title counts
# the gifts, so it stays the same when a set grows. Any other set is worded like an untagged one. A
# tag added here is written as `alerts.sets` gives it: in lower case.
_ALERT_TITLES = {"LotusGift": ("From the Lotus", "More from the Lotus")}
_ALERT_TITLE = ("An alert worth your while", "Another alert worth your while")
_ALERT_CALLS = {"LotusGift": ("Last call from the Lotus", "Last call for more from the Lotus")}
_ALERT_CALL = (
    "Last call: an alert worth your while",
    "Last call: another alert worth your while",
)

ALERT_REWARD_UNKNOWN = "A reward I cannot name"


def _nth(names: tuple[str, str], nth: int) -> str:
    """Sets that would share a name are told apart by `nth`: 0 for the first, then 1, 2, ..."""
    first, other = names
    if nth == 0:
        return first
    return other if nth == 1 else f"{other} ({nth + 1})"


def alert_title(tag: str | None, nth: int) -> str:
    return _nth(_ALERT_TITLES.get(tag or "", _ALERT_TITLE), nth)


def alert_call_title(tag: str | None, nth: int) -> str:
    return _nth(_ALERT_CALLS.get(tag or "", _ALERT_CALL), nth)


def alert_ended_title(tag: str | None, nth: int) -> str:
    return f"{alert_title(tag, nth)}, now ended"


def alert_call_ended_title(tag: str | None, nth: int) -> str:
    return f"{alert_call_title(tag, nth)}, now ended"


def alert_opening(tag: str | None, gifts: int, until: str) -> str:
    """The first post's opening; `until` is made of Discord timestamps."""
    if tag not in _ALERT_TITLES:
        return f"Someone is being generous. The offer stands until {until}."
    if gifts == 1:
        return f"The Lotus has left a gift for you. It keeps until {until}."
    return f"The Lotus has left gifts for you. They keep until {until}."


def alert_call_opening(gifts: int, until: str) -> str:
    """The last call's opening; `until` is made of Discord timestamps."""
    what = "this" if gifts == 1 else "these"
    return f"If you have been putting {what} off, you have until {until}."


def alert_ended_opening(gifts: int, when: str) -> str:
    """The first post's opening once the set is over; `when` is made of Discord timestamps."""
    it = "it" if gifts == 1 else "them"
    return f"{alert_call_ended_opening(gifts, when)} I do hope you got to {it}."


def alert_call_ended_opening(gifts: int, when: str) -> str:
    """The last call's opening once the set is over; `when` is made of Discord timestamps."""
    this = "this" if gifts == 1 else "these"
    return f"The time for {this} ran out on {when}."


def alert_credits(amount: int) -> str:
    return f"{amount:,} credits"


def alert_credits_line(gifts: int, amount: int, *, over: bool = False) -> str:
    """Said once, when every gift of a set pays the same; `over`: the set has ended."""
    verb = "came" if over else "come"
    return f"{alert_credits(amount)} {verb} with {'it' if gifts == 1 else 'each'}."


def alert_gift_line(rewards: str, mission: str, place: str, amount: int) -> str:
    """One gift and where it is, as far as that is known ("": it is not); `amount` is the credits
    to mention here, 0 for none."""
    where = ", ".join(part for part in (mission, place) if part)
    line = f"{rewards}: {where}" if where else rewards
    return f"{line}, with {alert_credits(amount)}" if amount > 0 else line


def alert_unknown_mission(code: str) -> str:
    """The DM when a gift alert's mission type has no name anywhere yet."""
    return (
        f"A gift alert has a mission type no list names yet: `{code}`. It went out without its"
        " mission. Its name, from the patch notes, goes in my mission_names setting."
    )


def alert_more(count: int) -> str:
    """Ends a list that is too long to show whole."""
    return f"and {count} more"


ROTATIONS_TITLE = "This week's rotations"
ROTATIONS_CIRCUIT = "Circuit"
ROTATIONS_STEEL_CIRCUIT = "Steel Path Circuit"
ROTATIONS_TESHIN = "Teshin's Steel Path reward"
ROTATIONS_ACRITHIS = "Acrithis (reported by players)"
ROTATIONS_ARCHON = "Archon Hunt"
ROTATIONS_DESCENDIA = "Descendia: The Precipice"


def rotations_opening(until: str) -> str:
    """The weekly post's opening; `until` is made of Discord timestamps."""
    return f"The week's offerings, for your consideration. They stand until {until}."


def rotations_reward_line(name: str, cost: int) -> str:
    """What Teshin offers this week, and for how much Steel Essence."""
    return f"{name} for {cost:,} Steel Essence"


def rotations_next_line(name: str) -> str:
    """What Teshin offers next week."""
    return f"Next week: {name}"


def rotations_credit_line(url: str) -> str:
    """Where Acrithis's offers come from; `url` is the configured page's."""
    return f"From the [Warframe wiki]({url})"


def voice_join_line(member_mention: str, channel_mention: str) -> str:
    """Voice-log line for an arrival. Takes mention strings (<@id>, <#id>), never names."""
    return f"{member_mention} has arrived in {channel_mention}."


def voice_move_line(member_mention: str, from_mention: str, to_mention: str) -> str:
    """Voice-log line for a move between channels. Takes mention strings, never names."""
    return f"{member_mention} has moved from {from_mention} to {to_mention}."


def voice_leave_line(member_mention: str, channel_mention: str) -> str:
    """Voice-log line for a departure. Takes mention strings (<@id>, <#id>), never names."""
    return f"{member_mention} has left {channel_mention}. Safe travels."
