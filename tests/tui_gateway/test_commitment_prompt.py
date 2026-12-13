"""First-send capture owns a durable conversation key, never the transient UI handle."""
from hermes_state import SessionDB
from tui_gateway import server
from tui_gateway.commitments import CommitmentStore
import pytest


@pytest.mark.parametrize("persist_user", [True, False])
def test_first_send_persists_commitment_before_agent_turn(monkeypatch, tmp_path, persist_user):
    db = SessionDB(db_path=tmp_path / "state.db")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda _sid: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_register_session_cwd", lambda _session: None)
    monkeypatch.setattr(server, "get_hermes_home", lambda: tmp_path)
    response = server.handle_request({"id": "c", "method": "session.create", "params": {"cols": 96, "source": "desktop"}})
    sid = response["result"]["session_id"]
    key = response["result"]["stored_session_id"]
    session = server._sessions[sid]
    session["profile_home"] = str(tmp_path)
    try:
        assert server._persist_session_row_for_submit("p", session, "Build a timer", capture_commitment=True, persist_user=persist_user) is None
        item, = CommitmentStore(tmp_path).list()
        assert item["source_session_id"] == key != sid
        assert db.get_session(key)
        assert item["status"] == "working"
        assert len(db.get_messages_as_conversation(key)) == int(persist_user)
        assert server._persist_session_row_for_submit("chat", session, "Build a greeting", capture_commitment=False) is None
        assert server._persist_session_row_for_submit(
            "delivery", session, "Please send the completed CI report to me on Telegram",
            capture_commitment=True, persist_user=persist_user,
        ) is None
        assert [row["commitment_id"] for row in CommitmentStore(tmp_path).list()] == [item["commitment_id"]]
    finally:
        server._sessions.pop(sid, None)
        db.close()
