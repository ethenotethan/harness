import contextlib
from pathlib import Path
from types import SimpleNamespace

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tui_gateway import server
from tui_gateway.file_serve import register_file, resolve_file
from tui_gateway.media_transport import transform_media_refs


def test_local_media_reference_is_staged_and_rewritten(tmp_path):
    source = tmp_path / "finished clip.mp4"
    source.write_bytes(b"video-bytes")
    seen = {}

    def register_file(session_id: str, source_path: str, *, base_url: str) -> dict | None:
        seen.update(session_id=session_id, source_path=source_path, base_url=base_url)
        return {
            "url": f"{base_url}/v1/files/{session_id}/abc123.mp4"
        }

    transformed = transform_media_refs(
        f"Your video\nMEDIA:{source}",
        "session-1",
        register=register_file,
    )

    assert transformed == (
        "Your video\n"
        "MEDIA:http://localhost:8642/v1/files/session-1/abc123.mp4"
    )
    assert seen == {
        "session_id": "session-1",
        "source_path": str(source),
        "base_url": "http://localhost:8642",
    }


def test_remote_and_missing_media_references_are_unchanged(tmp_path):
    missing = tmp_path / "missing.mp4"

    assert transform_media_refs(
        "MEDIA:https://cdn.example/clip.mp4", "session-1"
    ) == "MEDIA:https://cdn.example/clip.mp4"
    assert transform_media_refs(
        f"MEDIA:{missing}", "session-1"
    ) == f"MEDIA:{missing}"


def test_staged_files_follow_the_active_profile_home(tmp_path):
    profile_home = tmp_path / "profile"
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video-bytes")
    token = set_hermes_home_override(str(profile_home))
    try:
        staged = register_file("session-1", str(source))
        assert staged is not None
        resolved = resolve_file("session-1", Path(staged["url"]).name)
    finally:
        reset_hermes_home_override(token)

    assert resolved is not None
    assert resolved.parent == profile_home / "served-files" / "session-1"
    assert resolved.read_bytes() == b"video-bytes"


def test_profile_media_url_keeps_the_profile_route(tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video-bytes")

    transformed = transform_media_refs(
        f"MEDIA:{source}", "session-1", profile_name="work profile"
    )

    assert transformed.startswith(
        "MEDIA:http://localhost:8642/p/work%20profile/v1/files/session-1/"
    )


def test_credential_paths_are_not_staged(tmp_path):
    profile_home = tmp_path / "profile"
    profile_home.mkdir()
    secret = profile_home / ".env"
    secret.write_text("API_SERVER_KEY=top-secret", encoding="utf-8")
    token = set_hermes_home_override(str(profile_home))
    try:
        transformed = transform_media_refs(f"MEDIA:{secret}", "session-1")
    finally:
        reset_hermes_home_override(token)

    assert transformed == f"MEDIA:{secret}"


def test_complete_turn_payload_exposes_local_media_to_remote_clients(monkeypatch, tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video-bytes")
    monkeypatch.setattr(server, "_get_usage", lambda _agent: {})
    monkeypatch.setattr(server, "render_message", lambda _text, _cols: None)
    monkeypatch.setattr(server, "_clear_inflight_turn", lambda _session: None)
    monkeypatch.setattr(
        "tui_gateway.file_serve.register_file",
        lambda session_id, _path, *, base_url: {
            "url": f"{base_url}/v1/files/{session_id}/abc123.mp4"
        },
    )
    agent = SimpleNamespace(_session_title_hint="Scratch", session_id="agent-session")
    session = {
        "pending_title": None,
        "session_key": "conversation",
        "history_lock": contextlib.nullcontext(),
        "agent": agent,
    }
    turn = SimpleNamespace(
        result={"final_response": f"MEDIA:{source}"},
        agent=agent,
        terminal_callback=None,
        receipt_committed=True,
        receipt_attempted=False,
        marker_key="",
        error_retained=False,
        error_detail="",
        prompt_text="make a video",
    )

    payload, raw, status = server._complete_turn_payload(  # type: ignore[attr-defined]
        session, turn, None, 80
    )

    expected = "MEDIA:http://localhost:8642/v1/files/agent-session/abc123.mp4"
    assert (payload["text"], raw, status) == (expected, expected, "complete")
