"""Follow consent through the authenticated Portal adapter and real process restarts."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from tests.waiting import wait_until


@contextmanager
def portal_gateway(home, *, prepare=None):
    script = Path(__file__).resolve().parents[2] / "scripts/commitments_e2e_gateway.py"
    command = [sys.executable, str(script)]
    if prepare is not None:
        module, function, *values = prepare
        command = [sys.executable, "-c", """
import importlib, runpy, sys
script, module, name, count = sys.argv[1:5]
end = 5 + int(count)
values = sys.argv[5:end]
del sys.argv[1:end]
def prepare(home):
    getattr(importlib.import_module(module), name)(home, *values)
runpy.run_path(script)['main'](prepare=prepare)
""", str(script), module, function, str(len(values)), *values]
    log = home.parent / "portal.log"
    with log.open("wb") as output, subprocess.Popen(
        [*command, "--home", str(home), "--port", "0", "--portal-auth"],
        stdout=output, stderr=subprocess.STDOUT,
    ) as process:
        def listening_port():
            transcript = log.read_text(encoding="utf-8")
            assert process.poll() is None, transcript
            match = re.search(r"Portal WebSocket listening on (\d+)", transcript)
            return match[1] if match else None

        try:
            port = wait_until(listening_port, timeout=20, what="Portal adapter to listen")
            yield f"ws://127.0.0.1:{port}/v1/ws"
        finally:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@contextmanager
def owner_socket(url, token="synthetic-portal-key"):
    with connect(url, open_timeout=5, close_timeout=3,
                 additional_headers={"Authorization": f"Bearer {token}"}) as ws:
        request_id = 0

        def call(method, **params):
            nonlocal request_id
            request_id += 1
            ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}))
            while (frame := json.loads(ws.recv(timeout=5))).get("id") != request_id:
                pass
            return frame

        yield call


def test_follow_requires_owner_and_exact_private_source(tmp_path, monkeypatch):
    from hermes_state import SessionDB
    from tui_gateway import forum_members, server
    from tui_gateway.commitments import CommitmentStore

    home = tmp_path / "commitment-e2e-follow-auth"
    home.mkdir()
    with monkeypatch.context() as scoped:
        scoped.setenv("HERMES_HOME", str(home))
        forum_members.create_account("otheradmin", "Forum Admin", "synthetic-password", role="admin")
        login = forum_members.login("otheradmin", "synthetic-password")
    assert login is not None
    with SessionDB(db_path=home / "state.db") as db:
        db.create_session("shared-source", source="bot_room")
    shared = CommitmentStore(home).capture("shared-source", "Build a shared timer")
    assert shared is not None

    method = "commitments.follow.opt_in"
    with portal_gateway(home) as url, owner_socket(url) as call:
        item = call("commitments.capture", session_id="commitment-source-a",
                    text="Build a private timer")["result"]["commitment"]
        key = dict(commitment_id=item["commitment_id"], source_session_id="commitment-source-a")
        params = dict(key, expected_revision=0)
        with owner_socket(url, login[1]) as admin:
            assert method not in admin("gateway.capabilities")["result"]["capability_names"]
            assert admin(method, **params)["error"]["code"] == 4403
        assert server.dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["error"]["code"] == 4403
        assert call(method, **params, profile="default")["error"]["code"] == 4000
        assert call(method, commitment_id=shared["commitment_id"], source_session_id="shared-source",
                    expected_revision=0)["error"]["code"] == 4001
        assert call(method, **key)["error"]["code"] == 4001
        assert call(method, **dict(params, source_session_id="unknown-live-handle"))["error"]["code"] == 4001
        assert call(method, **dict(params, expected_revision=9007199254740992))["error"]["code"] == 4001
        assert call("commitments.follow.get", **key)["result"]["follow"]["revision"] == 0
        # Even a revoke from the default-off state fences an already-issued first opt-in.
        revoked = call("commitments.follow.revoke", **params)["result"]["follow"]
        assert revoked["revision"] == 1 and revoked["enabled"] is False
        assert call(method, **params)["error"]["code"] == 4090

    # The second profile has the same durable session key but not the first profile's commitment.
    with portal_gateway(tmp_path / "commitment-e2e-other-profile") as url, owner_socket(url) as call:
        assert call("commitments.follow.get", **key)["error"]["code"] == 4001
        assert not call("commitments.list")["result"]["commitments"]


def test_follow_lifecycle_survives_portal_gateway_restart(tmp_path):
    home = tmp_path / "commitment-e2e-follow"
    get, enable, revoke = ("commitments.follow.get", "commitments.follow.opt_in", "commitments.follow.revoke")
    with portal_gateway(home) as url:
        with pytest.raises(InvalidStatus) as denied:
            with connect(url, open_timeout=5):
                pytest.fail("an unauthenticated client connected")
        assert denied.value.response.status_code == 401
        with owner_socket(url) as call:
            item = call("commitments.capture", session_id="commitment-source-a",
                        text="Build a synthetic timer")["result"]["commitment"]
            params = dict(commitment_id=item["commitment_id"], source_session_id="commitment-source-a")
            reply = call(get, **params)
            assert "result" in reply, reply
            assert reply["result"]["follow"] == {**params, "enabled": False, "revision": 0, "updated_at": None}
            assert {get, enable, revoke} <= set(call("gateway.capabilities")["result"]["capability_names"])
            wrong_source = {**params, "source_session_id": "commitment-source-b"}
            assert call(enable, **wrong_source, expected_revision=0)["error"]["code"] == 4001
            assert call(enable, **params, expected_revision=True)["error"]["code"] in {4000, 4001}
            enabled = call(enable, **params, expected_revision=0)["result"]["follow"]
            assert enabled == {**params, "enabled": True, "revision": 1, "updated_at": enabled["updated_at"]}
            assert call(enable, **params, expected_revision=0)["result"]["follow"] == enabled
            assert call("commitments.history", commitment_id=item["commitment_id"])["result"]["history"] == [item]

    with portal_gateway(home) as url, owner_socket(url) as call:
        assert call(get, **params)["result"]["follow"] == enabled
        assert call(enable, **params, expected_revision=0)["result"]["follow"] == enabled
        revoked = call(revoke, **params, expected_revision=1)["result"]["follow"]
        assert revoked == {**params, "enabled": False, "revision": 2, "updated_at": revoked["updated_at"]}

    with portal_gateway(home) as url, owner_socket(url) as call:
        assert call(get, **params)["result"]["follow"] == revoked
        assert call(revoke, **params, expected_revision=1)["result"]["follow"] == revoked
        assert call(enable, **params, expected_revision=0)["error"]["code"] == 4090
        assert call(get, **params)["result"]["follow"] == revoked
