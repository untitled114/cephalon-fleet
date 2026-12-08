"""The DM outbox, on findings the real snapshot check builds from the recordings.

The channel is a code double (no network). The message texts are the titles and evidence of
the recorded snapshot's two problems: its journal (injected past its cap) and its exited
`batch` container.
"""

from datetime import datetime

import pytest

import atlas.outbox as outbox_module
from atlas.outbox import DISCORD_LIMIT, WITHHELD, Outbox
from atlas.store import EST

from .helpers import LOWER_CASE_SECRET_NAME, SECRET_NAMES, TAKEN, TREE_HASH, text_of
from .recorded import MESSAGE_IDS, OUTBOX_BACKOFF

OTHER = "container:batch"

# ---- the outbox -------------------------------------------------------------------


def test_a_queued_dm_is_sent_once(box, journal, clock):
    assert box.queue("journal", text_of(journal)) is True
    assert box.queue("journal", text_of(journal)) is False  # one row per key
    row = box.claim_next()
    assert (row.key, row.text, row.state) == ("journal", text_of(journal), "sending")
    assert box.claim_next() is None  # claimed once
    box.sent(row, MESSAGE_IDS[0])
    assert box.queue("journal", text_of(journal)) is False  # sent rows still hold the key
    assert box.claim_next() is None
    done = box.get("journal")
    assert (done.state, done.message_id) == ("sent", MESSAGE_IDS[0])


def test_a_failed_send_is_retried_then_sent_once(box, journal, clock):
    box.queue("journal", text_of(journal))
    row = box.claim_next()
    box.failed(row, ConnectionError(f"boom {text_of(journal)}"))
    again = box.get("journal")
    assert (again.state, again.attempts) == ("queued", 1)
    assert again.last_error_type == "ConnectionError"  # the type only, never str(exc)
    assert box.claim_next() is None  # not due yet
    clock.advance(seconds=OUTBOX_BACKOFF[0].total_seconds())
    row = box.claim_next()
    assert row.attempts == 1
    box.sent(row, MESSAGE_IDS[0])
    clock.advance(days=1)
    assert box.claim_next() is None  # sent exactly once
    assert box.get("journal").state == "sent"


def test_the_backoff_grows_then_holds_at_the_cap_and_never_drops_a_row(box, journal, clock):
    assert list(OUTBOX_BACKOFF) == sorted(set(OUTBOX_BACKOFF))  # each wait longer than the last
    box.queue("journal", text_of(journal))
    waits = []
    for _ in range(len(OUTBOX_BACKOFF) + 2):
        row = box.claim_next()
        assert row is not None
        box.failed(row, OSError())
        waits.append(box.get("journal").next_try - clock())
        clock.advance(seconds=waits[-1].total_seconds())
    cap = OUTBOX_BACKOFF[-1]
    assert waits == [*OUTBOX_BACKOFF, cap, cap]
    assert box.get("journal").state == "queued"


def test_the_oldest_due_row_goes_first_and_a_not_due_row_is_skipped(box, findings, clock):
    box.queue("journal", text_of(findings["journal"]))
    box.queue("other", text_of(findings[OTHER]))
    first = box.claim_next()
    assert first.key == "journal"
    box.failed(first, OSError())  # journal now waits out its backoff
    assert box.claim_next().key == "other"  # skips the not-due older row


def test_a_send_cut_off_mid_way_is_found_in_the_dms_and_not_resent(box, findings, clock):
    box.queue("journal", text_of(findings["journal"]))
    box.queue("other", text_of(findings[OTHER]))
    cut = box.claim_next()  # the process dies after Discord took it, before sent() ran
    lost = box.claim_next()  # a second row whose send never reached Discord
    earlier, taken = MESSAGE_IDS[:2]
    history = [(earlier, "an unrelated earlier DM"), (taken, cut.text)]
    box.settle_on_start(history)
    found = box.get(cut.key)
    assert (found.state, found.message_id) == ("sent", taken)
    requeued = box.get(lost.key)
    assert requeued.state == "queued" and requeued.next_try <= clock()
    assert box.claim_next().key == lost.key
    assert box.claim_next() is None  # the found one is never sent again


def test_settle_on_start_leaves_queued_and_sent_rows_alone(box, journal):
    box.queue("journal", text_of(journal))
    box.settle_on_start([(MESSAGE_IDS[0], text_of(journal))])
    assert box.get("journal").state == "queued"


def test_no_dm_text_carries_a_secret_value(box, findings, caplog):
    name = "DB_PASSWORD"
    leak = f"{text_of(findings[OTHER])}\n{name}={TREE_HASH}"
    with caplog.at_level("ERROR"):
        assert box.queue("inline", leak) is True  # refused, never silent
    row = box.claim_next()
    assert row.text == WITHHELD.format(key="inline")
    assert TREE_HASH not in row.text and name not in row.text
    assert TREE_HASH not in caplog.text and name not in caplog.text
    assert "inline" in caplog.text  # the key is logged


@pytest.mark.parametrize("sep", ["=", ": ", " = "])
def test_the_guard_catches_a_name_with_a_value_however_it_is_written(box, sep):
    """One name for each word of the secret-name pattern, and one in lower case."""
    for name in (*SECRET_NAMES.values(), LOWER_CASE_SECRET_NAME):
        box.queue(f"{name}{sep}", f"{name}{sep}{TREE_HASH}")
        assert box.get(f"{name}{sep}").text == WITHHELD.format(key=f"{name}{sep}")


def test_a_name_without_a_value_is_not_a_secret(box, findings):
    text = f"{text_of(findings[OTHER])}\nunit file names: DB_PASSWORD"
    box.queue("inline", text)
    assert box.get("inline").text == text  # names only: the guard lets it through


def test_a_time_must_be_aware(store, journal):
    naive = Outbox(store, clock=lambda: TAKEN.replace(tzinfo=None), backoff=OUTBOX_BACKOFF)
    with pytest.raises(ValueError, match="timezone-aware"):
        naive.queue("journal", text_of(journal))


def test_the_default_clock_is_eastern(store, journal):
    box = Outbox(store, backoff=OUTBOX_BACKOFF)
    box.queue("journal", text_of(journal))
    assert box.claim_next().next_try.utcoffset() == datetime.now(EST).utcoffset()


def test_a_claim_that_hits_a_database_error_rolls_back(store, journal, monkeypatch):
    box = Outbox(store, backoff=OUTBOX_BACKOFF)
    box.queue("journal", text_of(journal))
    monkeypatch.setattr(outbox_module, "_row", lambda r: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        box.claim_next()
    monkeypatch.undo()
    assert box.get("journal").state == "queued"


# ---- long texts ---------------------------------------------------------------------


def long_real_text(findings):
    texts = [text_of(f) for f in findings.values()]
    out = texts[0]
    while len(out) <= DISCORD_LIMIT:
        out += "\n\n" + texts[len(out) % len(texts)]
    return out


def drain(box, clock):
    """Claim and send every row that can go, in the order the outbox gives them."""
    rows = []
    while (row := box.claim_next()) is not None:
        rows.append(row)
        box.sent(row, row.id)
    return rows


def test_a_long_text_is_queued_as_ordered_parts_that_rejoin(box, findings, clock):
    text = long_real_text(findings)
    assert len(text) > DISCORD_LIMIT
    assert box.queue("long", text) is True
    rows = drain(box, clock)
    assert [r.key for r in rows] == [f"long#{i}" for i in range(1, len(rows) + 1)]
    assert len(rows) >= 2
    assert all(len(r.text) <= DISCORD_LIMIT for r in rows)
    assert "".join(r.text for r in rows) == text
    assert all(r.text.endswith("\n") for r in rows[:-1])  # cut at line boundaries
    assert box.get("long") is None


def test_requeueing_a_long_key_is_a_no_op_even_after_its_parts_are_sent(box, findings, clock):
    text = long_real_text(findings)
    box.queue("long", text)
    assert all(box.get(row.key).state == "sent" for row in drain(box, clock))
    assert box.queue("long", text) is False
    assert drain(box, clock) == []


def test_a_short_key_that_exists_blocks_a_later_long_one_and_a_long_blocks_a_short(box, findings):
    box.queue("k", "short")
    assert box.queue("k", long_real_text(findings)) is False
    box.queue("j", long_real_text(findings))
    assert box.queue("j", "short") is False


def test_a_single_line_over_the_limit_is_cut_not_lost(box, clock):
    line = "x" * (DISCORD_LIMIT + 1)
    box.queue("one", line)
    rows = drain(box, clock)
    assert [len(r.text) for r in rows] == [DISCORD_LIMIT, 1]
    assert "".join(r.text for r in rows) == line


def test_the_secret_guard_runs_on_the_whole_text_before_splitting(box, findings, clock):
    # the name sits at the end of one part and its value would start the next
    filler = "\n".join([text_of(findings["journal"])] * 30)
    text = f"{filler}\nDB_PASSWORD={TREE_HASH}"
    assert len(text) > DISCORD_LIMIT
    box.queue("leak", text)
    rows = drain(box, clock)
    assert [r.text for r in rows] == [WITHHELD.format(key="leak")]


def test_a_real_line_before_an_overlong_line_is_kept_whole_and_first(box, findings, clock):
    first = text_of(findings["journal"]) + "\n"
    text = first + "y" * (DISCORD_LIMIT + 5)
    box.queue("mixed", text)
    rows = drain(box, clock)
    assert rows[0].text == first
    assert "".join(r.text for r in rows) == text
    assert all(len(r.text) <= DISCORD_LIMIT for r in rows)


# ---- a text that recurs, and one message settling one row --------------------------------


def test_a_recurring_text_already_sent_is_not_mistaken_for_a_crashed_send(box, journal):
    box.queue("journal:1", text_of(journal))
    earlier = box.claim_next()
    box.sent(earlier, MESSAGE_IDS[0])
    box.queue("journal:2", text_of(journal))  # the same finding again, under a new key
    box.claim_next()  # crashed mid-send; Discord never took it
    box.settle_on_start([(MESSAGE_IDS[0], text_of(journal))])
    assert box.get("journal:2").state == "queued"
    assert box.get("journal:1").message_id == MESSAGE_IDS[0]


def test_one_history_message_settles_one_row_only(box, journal):
    for key in ("journal:a", "journal:b"):
        box.queue(key, text_of(journal))
    box.claim_next()
    box.claim_next()
    box.settle_on_start([(MESSAGE_IDS[0], text_of(journal))])
    states = {k: box.get(k).state for k in ("journal:a", "journal:b")}
    assert sorted(states.values()) == ["queued", "sent"]
    assert states["journal:a"] == "sent" and box.get("journal:a").message_id == MESSAGE_IDS[0]


def test_the_newest_unused_matching_message_settles_the_oldest_row_first(box, journal):
    for key in ("journal:a", "journal:b"):
        box.queue(key, text_of(journal))
    box.claim_next()
    box.claim_next()
    older, newer = MESSAGE_IDS[:2]
    box.settle_on_start([(older, text_of(journal)), (newer, text_of(journal))])
    assert (box.get("journal:a").message_id, box.get("journal:b").message_id) == (newer, older)


def test_the_guard_catches_a_quoted_name_in_json_and_in_a_dict_repr(box, findings):
    import json

    leaks = {
        "json": json.dumps({"DB_PASSWORD": TREE_HASH}),
        "repr": repr({"DB_PASSWORD": TREE_HASH}),
        "single": f"'DB_PASSWORD'='{TREE_HASH}'",
    }
    for kind, leak in leaks.items():
        text = f"{text_of(findings[OTHER])}\n{leak}"
        box.queue(kind, text)
        assert box.get(kind).text == WITHHELD.format(key=kind), kind


# ---- parts in order, and the shadow label on every part ------------------------------------


def test_a_later_part_never_goes_before_an_earlier_one_is_sent(box, findings, journal, clock):
    """Parts go out in order. Part 1 is being sent, then fails and waits for its
    retry: part 2 waits all that time, while another key's DM still goes."""
    box.queue("long", long_real_text(findings))
    box.queue("journal", text_of(journal))
    first = box.claim_next()
    assert first.key == "long#1"
    other = box.claim_next()
    assert other.key == "journal"  # part 2 is held, not the other DM
    box.sent(other, other.id)
    assert box.claim_next() is None  # part 1 is still being sent
    box.failed(first, ConnectionError())
    assert box.claim_next() is None  # part 1 waits for its retry, and part 2 behind it
    clock.advance(seconds=OUTBOX_BACKOFF[0].total_seconds())
    again = box.claim_next()
    assert again.key == "long#1"
    box.sent(again, again.id)
    assert box.claim_next().key == "long#2"


def test_every_part_and_the_withheld_notice_carry_the_shadow_label(store, findings, clock):
    """In shadow mode every DM Atlas sends starts "[shadow] "."""
    from atlas.report import SHADOW

    box = Outbox(store, clock=clock, label=SHADOW, backoff=OUTBOX_BACKOFF)
    text = SHADOW + long_real_text(findings)
    box.queue("long", text)
    rows = drain(box, clock)
    assert len(rows) >= 2 and all(r.text.startswith(SHADOW) for r in rows)
    assert all(len(r.text) <= DISCORD_LIMIT for r in rows)
    assert SHADOW + "".join(r.text.removeprefix(SHADOW) for r in rows) == text
    box.queue("inline", f"{SHADOW}{text_of(findings['journal'])}\nDB_PASSWORD={TREE_HASH}")
    assert box.get("inline").text == SHADOW + WITHHELD.format(key="inline")
    box.queue("plain", text_of(findings["journal"]))  # a text that lacks it gets it too
    assert box.get("plain").text == SHADOW + text_of(findings["journal"])


def test_a_message_another_row_owns_is_not_this_rows_send(box, journal):
    """Two rows with one text: the first is sent as a real message; that message is not
    evidence that the second one went."""
    text = text_of(journal)
    box.queue("first", text)
    box.queue("second", text)
    first = box.claim_next()
    owned, older, newest = MESSAGE_IDS[:3]
    box.sent(first, owned)
    second = box.claim_next()
    assert box.found_in(second, [(owned, text)]) is None
    assert box.found_in(second, [(owned, text), (older, text)]) == older
    assert box.found_in(second, [(newest, text), (owned, text), (older, text)]) == newest
