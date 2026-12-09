"""Resolve a live native id to a durable conversation key, never store a transient sid."""
from pathlib import Path


def durable_source(session_id):
    from hermes_constants import get_hermes_home
    from tui_gateway import server
    with server._sessions_lock:
        live = server._sessions.get(session_id)
        if live is not None:
            home = Path(live.get("profile_home") or server._launch_home()).resolve()
            if home != Path(get_hermes_home()).resolve():
                raise ValueError("source profile mismatch")
            session_id = live.get("session_key") or session_id
    # Explicit DB handle is profile-bound even when another session is active.
    from hermes_state import SessionDB
    db = SessionDB(db_path=Path(get_hermes_home()) / "state.db")
    try:
        if not db.get_session(session_id):
            raise ValueError("durable source session not found")
        return session_id
    finally:
        db.close()
