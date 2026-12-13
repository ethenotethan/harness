"""Exercise installed split handlers, not only storage helpers."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

from tests.waiting import wait_until


def test_installed_commitment_methods(tmp_path, monkeypatch):
    from tui_gateway import server
    monkeypatch.setattr(server, "get_hermes_home", lambda: tmp_path)
    reply = server._methods.get("commitments.list")
    assert reply is not None, "commitments.list must be installed"
    response = reply(7, {})
    assert response["result"]["commitments"] == []
    assert response["result"]["supported"] is True


def test_publish_progress_is_a_separate_durable_occurrence(tmp_path, monkeypatch):
    from hermes_state import SessionDB
    from tui_gateway import server
    from tui_gateway.commitments import CommitmentStore

    monkeypatch.setattr(server, "get_hermes_home", lambda: tmp_path)
    with SessionDB(db_path=tmp_path / "state.db") as db:
        db.create_session("private-a", source="desktop")

    def call(method, **params):
        return server.handle_request({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})

    store = CommitmentStore(tmp_path)
    item = store.capture("private-a", "Build a synthetic timer")
    assert item is not None
    cid = item["commitment_id"]
    params = dict(commitment_id=cid, source_session_id="private-a", update_id="timer-tested", text="Timer tests passed.")
    published = call("commitments.publish_progress", **params)
    assert "result" in published, published
    occurrence = published["result"]["progress_update"]
    assert "commitments.publish_progress" in call("gateway.capabilities")["result"]["capability_names"]
    assert occurrence == {**params, "created_at": occurrence["created_at"]}
    # A newly opened ledger and a new request see the same immutable occurrence.
    assert CommitmentStore(tmp_path).progress_updates() == [occurrence]
    assert call("commitments.publish_progress", **params)["result"]["progress_update"] == occurrence
    snapshot = call("commitments.list")["result"]
    assert snapshot["progress_updates"] == [occurrence]
    assert snapshot["commitments"] == [item]
    assert snapshot["reminders"] == []
    assert call("commitments.history", commitment_id=cid)["result"]["history"] == [item]
    with SessionDB(db_path=tmp_path / "state.db") as db:
        assert db.get_messages("private-a") == []

    store.update(cid, item["revision"], {"revisit_at": 1.0})
    due = call("commitments.list")["result"]
    assert due["progress_updates"] == [occurrence]
    assert [(r["commitment_id"], r["due"]) for r in due["reminders"]] == [(cid, 1.0)]
    assert due["commitments"][0]["status"] == "needs_you"


def test_progress_publisher_is_owner_profile_and_source_bound(tmp_path, monkeypatch):
    from gateway.runtime_bootstrap import _PURPOSE_CAPABILITIES
    from hermes_state import SessionDB
    from tui_gateway import server
    from tui_gateway.commitments import CommitmentStore
    from tui_gateway.ws_legacy_fallback import dispatch_legacy, legacy_fallback_allowed

    launch = tmp_path / "root"
    other = launch / "profiles" / "other"
    other.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setattr(server, "_hermes_home", launch)
    for home in (launch, other):
        with SessionDB(home / "state.db") as db:
            db.create_session("private-a", "desktop")
            db.create_session("private-b", "desktop")
            db.create_session("shared-c", "bot_room")
    store = CommitmentStore(other)
    item = store.capture("private-a", "Build a synthetic timer")
    shared = store.capture("shared-c", "Build a shared timer")
    assert item is not None and shared is not None
    method = "commitments.publish_progress"
    interactive = frozenset(_PURPOSE_CAPABILITIES["interactive"])
    assert not legacy_fallback_allowed(SimpleNamespace(capabilities=interactive), method)

    def call(home, **params):
        actor = SimpleNamespace(profile_id=str(home), capabilities=interactive | {"session:operator"})
        assert legacy_fallback_allowed(actor, method)
        result = dispatch_legacy(server, {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}, None, actor)
        assert result is not None
        return result

    params = dict(commitment_id=item["commitment_id"], source_session_id="private-a", update_id="u1", text="Tests passed.")
    assert call(launch, **params)["error"]["code"] == 4001
    for invalid in (dict(source_session_id="private-b"), dict(source_session_id="transient"),
                    dict(source_session_id="shared-c", commitment_id=shared["commitment_id"]),
                    dict(text=" "), dict(text="x" * 4001), dict(update_id=True)):
        assert call(other, **{**params, **invalid})["error"]["code"] == 4001
    assert call(other, **params, profile="default")["error"]["code"] == 4000
    assert store.progress_updates() == []
    receipt = call(other, **params)["result"]["progress_update"]
    assert call(other, **{**params, "text": "Different text"})["error"]["code"] == 4001
    assert store.progress_updates() == [receipt]
    assert CommitmentStore(launch).progress_updates() == []


def test_progress_replays_over_websocket_after_backend_restart(tmp_path):
    from websockets.sync.client import connect

    home = tmp_path / "commitment-e2e-progress"
    script = Path(__file__).resolve().parents[2] / "scripts/commitments_e2e_gateway.py"

    @contextmanager
    def gateway(phase):
        log = tmp_path / f"{phase}.log"
        with log.open("wb") as output, subprocess.Popen(
            [sys.executable, str(script), "--home", str(home), "--port", "0"],
            stdout=output, stderr=subprocess.STDOUT,
        ) as process:
            def listening_port():
                transcript = log.read_text(encoding="utf-8")
                assert process.poll() is None, transcript
                match = re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)", transcript)
                return match[1] if match else None

            try:
                port = wait_until(listening_port, timeout=20, what="loopback fixture to listen")
                with connect(f"ws://127.0.0.1:{port}/v1/ws", open_timeout=10, close_timeout=3) as ws:
                    request_id = 0

                    def call(method, **params):
                        nonlocal request_id
                        request_id += 1
                        ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}))
                        while (frame := json.loads(ws.recv(timeout=10))).get("id") != request_id:
                            pass
                        return frame

                    yield call
            finally:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    with gateway("before") as call:
        item = call("commitments.capture", session_id="commitment-source-a",
                    text="Build a synthetic timer")["result"]["commitment"]
        cid = item["commitment_id"]
        params = dict(commitment_id=cid, source_session_id="commitment-source-a", update_id="u1", text="Tests passed.")
        assert call("commitments.publish_progress", **{**params, "source_session_id": "commitment-source-b"})["error"]["code"] == 4001
        published = call("commitments.publish_progress", **params)["result"]["progress_update"]
        call("commitments.update", commitment_id=cid, revision=item["revision"], changes={"revisit_at": 1.0})
        before = call("commitments.list")["result"]
        assert before["progress_updates"] == [published]
        assert [(r["commitment_id"], r["due"]) for r in before["reminders"]] == [(cid, 1.0)]

    with gateway("after") as call:
        assert call("commitments.list")["result"] == before
        assert call("commitments.publish_progress", **params)["result"]["progress_update"] == published
        assert call("commitments.list")["result"] == before
