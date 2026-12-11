"""A first-turn provider pick must not be lost to session pre-warming."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

from tui_gateway import server


def test_explicit_session_pick_beats_inflight_default_build(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(json.dumps({
        "model": {"default": "standard", "provider": "custom", "base_url": "http://127.0.0.1:1/v1"},
        "custom_providers": [{"name": "proof", "model": "focused", "models": ["focused"],
                              "base_url": "http://127.0.0.1:2/v1", "api_key": "test"}],
    }))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    snapshot_taken = threading.Event()
    release_build = threading.Event()
    request_progressed = threading.Event()

    class Ready(threading.Event):
        def wait(self, timeout=None):
            request_progressed.set()
            return super().wait(timeout)

    class Agent:
        model = "standard"
        provider = "custom"
        base_url = "http://127.0.0.1:1/v1"
        api_key = "test"
        api_mode = "chat_completions"

        def switch_model(self, *, new_model, new_provider, base_url, **_kwargs):
            self.model, self.provider, self.base_url = new_model, new_provider, base_url

    def make_agent(_sid, _key, **kwargs):
        assert not kwargs.get("model_override"), "the default build must already have taken its snapshot"
        snapshot_taken.set()
        assert release_build.wait(timeout=10)
        return Agent()

    monkeypatch.setattr(server, "_make_agent", make_agent)
    monkeypatch.setattr("tui_gateway.entry.ensure_mcp_discovery_started", lambda: None)
    for side_effect in ("_wire_session_agent", "_announce_built_agent", "_restart_slash_worker",
                        "_persist_live_session_runtime", "_persist_live_session_system_prompt",
                        "_append_model_switch_marker", "_emit_session_info"):
        monkeypatch.setattr(server, side_effect, lambda *_args, **_kwargs: None)

    sid = "prebuild-model-test"
    ready = Ready()
    session = {"agent": None, "agent_ready": ready, "session_key": sid, "history": [],
               "cwd": str(tmp_path), "source": "desktop", "running": False}
    monkeypatch.setitem(server._sessions, sid, session)

    def switch():
        try:
            return server.handle_request({"id": "pick", "method": "config.set", "params": {
                "session_id": sid, "key": "model", "value": "focused --provider custom:proof --session",
            }})
        finally:
            request_progressed.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        server._start_agent_build(sid, session)
        try:
            assert snapshot_taken.wait(timeout=10)
            response = executor.submit(switch)
            # The old implementation returns an ACK here; the fix waits for ready.
            assert request_progressed.wait(timeout=10)
        finally:
            release_build.set()
            session["_agent_build_thread"].join(timeout=10)
        assert ready.is_set()
        result = response.result(timeout=10)
        assert result.get("result", {}).get("scope") == "session", result
        agent = session["agent"]
        assert (agent.model, agent.provider, agent.base_url) == (
            "focused", "custom:proof", "http://127.0.0.1:2/v1",
        )
