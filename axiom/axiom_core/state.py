"""Where Axiom keeps his own state on disk: axiom.db in AXIOM_STATE_DIR, else ~/.axiom.db."""

import os


def db_path() -> str:
    """Axiom's state file: <AXIOM_STATE_DIR>/axiom.db, else ~/.axiom.db."""
    if state_dir := os.environ.get("AXIOM_STATE_DIR"):
        return os.path.join(state_dir, "axiom.db")
    return os.path.expanduser("~/.axiom.db")
