"""Durable user commitments are not run/session completion flags."""
import pytest


@pytest.mark.parametrize("changes", [
    {"status": []}, {"status": {}}, {"status": "completed"},
    {"next_actor": " "}, {"completion_criteria": " "},
    {"revisit_at": float("nan")}, {"revisit_at": True},
    {"desired_result": " "}, {"source_session_id": "other"},
])
def test_invalid_contract_edits_leave_history_unchanged(tmp_path, changes):
    from tui_gateway.commitments import CommitmentStore
    store = CommitmentStore(tmp_path)
    item = store.capture("source", "Build a timer")
    with pytest.raises(ValueError):
        store.update(item["commitment_id"], 1, changes)
    assert store.get(item["commitment_id"]) == item
    assert len(store.history(item["commitment_id"])) == 1


def test_capture_survives_reopen_and_reuses_followup(tmp_path):
    from tui_gateway.commitments import CommitmentStore

    store = CommitmentStore(tmp_path)
    assert store.capture("conversation-a", "hello") is None
    first = store.capture("conversation-a", "Build a working timer")
    assert first["desired_result"] == "Build a working timer"
    assert first["status"] == "working"
    assert first["next_actor"] == "assistant"
    assert first["completion_criteria"]
    assert store.capture("conversation-a", "Build a working timer")["commitment_id"] == first["commitment_id"]
    assert store.capture("conversation-a", "continue")["commitment_id"] == first["commitment_id"]
    reopened = CommitmentStore(tmp_path)
    assert reopened.get(first["commitment_id"])["source_session_id"] == "conversation-a"
    assert len(reopened.list()) == 1


def test_evidence_revision_and_due_notifications(tmp_path):
    from tui_gateway.commitments import CommitmentStore

    store = CommitmentStore(tmp_path)
    item = store.capture("source", "Fix the timer")
    with pytest.raises(ValueError, match="evidence"):
        store.update(item["commitment_id"], item["revision"], {"status": "closed"})
    item = store.update(item["commitment_id"], item["revision"], {"status": "waiting", "revisit_at": 1})
    assert store.sweep(now=2) == 1
    assert CommitmentStore(tmp_path).sweep(now=3) == 0
    due = store.get(item["commitment_id"])
    assert due["status"] == "needs_you"
    with pytest.raises(ValueError, match="revision"):
        store.update(item["commitment_id"], item["revision"], {"status": "working"})
    store.update(due["commitment_id"], due["revision"], {"revisit_at": 10, "status": "waiting"})
    assert store.sweep(now=9) == 0
    assert store.sweep(now=11) == 1
    due = store.get(item["commitment_id"])
    closed = store.update(due["commitment_id"], due["revision"], {"status": "closed", "completion_evidence": "timer tests pass"})
    assert closed["status"] == "closed"
    assert store.sweep(now=20) == 0
    assert len(store.history(item["commitment_id"])) >= 5
    assert len(store.reminders()) == 2
