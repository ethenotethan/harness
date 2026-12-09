"""Use the existing profile scheduler; commitment reminders never start an agent or send externally."""
import logging
from pathlib import Path
import sqlite3

from hermes_constants import get_hermes_home


def sweep_profile_commitments():
    from tui_gateway.commitments import CommitmentStore
    home = Path(get_hermes_home())
    if not (home / "commitments.sqlite3").exists():
        return 0
    try:
        return CommitmentStore(home).sweep()
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).exception("Commitment reminder sweep failed; next tick will retry")
        return 0
