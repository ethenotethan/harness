"""Commitment reminders share the existing profile-scoped scheduler cadence."""
def test_profile_tick_creates_due_reminder(tmp_path, monkeypatch):
    from tui_gateway.commitments import CommitmentStore
    from tui_gateway.commitment_tick import sweep_profile_commitments
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = CommitmentStore(tmp_path)
    item = store.capture("source", "Build a timer")
    store.update(item["commitment_id"], 1, {"revisit_at": 1})
    assert sweep_profile_commitments() == 1
    assert sweep_profile_commitments() == 0
    assert store.get(item["commitment_id"])["status"] == "needs_you"
