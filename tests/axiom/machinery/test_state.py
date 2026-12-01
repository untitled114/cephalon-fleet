"""Where Axiom keeps his own state: axiom.db in AXIOM_STATE_DIR, else ~/.axiom.db; the message
de-duplication table lives in the same file."""

from axiom_core import dedup, state
from tests.axiom.machinery.fakes import MESSAGE_ID


def test_the_state_file_is_in_the_state_dir_when_one_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv("AXIOM_STATE_DIR", str(tmp_path))

    assert state.db_path() == str(tmp_path / "axiom.db")


def test_without_a_state_dir_the_state_file_is_in_home(monkeypatch, tmp_path):
    monkeypatch.delenv("AXIOM_STATE_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert state.db_path() == str(tmp_path / ".axiom.db")


def test_messages_are_claimed_in_the_state_file(monkeypatch, tmp_path):
    monkeypatch.setenv("AXIOM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(dedup, "_dedup_db_path", None)  # not yet resolved, as at startup

    dedup.init_dedup_table()

    assert (tmp_path / "state" / "axiom.db").is_file()
    assert dedup.claim_message(MESSAGE_ID) is True and dedup.claim_message(MESSAGE_ID) is False
