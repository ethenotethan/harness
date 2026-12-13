"""Private registration and recipient selection through the Portal adapter."""

import asyncio
import json
from pathlib import Path
import stat

import httpx
import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from tests.tui_gateway.test_commitment_follow_rpc import owner_socket, portal_gateway

CAPABILITY = "push.private_commitments.v2"
DEVICE = dict(
    installation_id="10000000-0000-4000-8000-000000000001",
    gateway_scope="a" * 64,
    token="1" * 64,
    platform="ios",
    bundle_id="com.test.portal",
    registration_generation=1,
)


def test_private_registration_requires_owner_and_keeps_legacy_separate(
    tmp_path, monkeypatch
):
    from tui_gateway import forum_members, server

    home = tmp_path / "commitment-e2e-push-auth"
    home.mkdir()
    with monkeypatch.context() as scoped:
        scoped.setenv("HERMES_HOME", str(home))
        forum_members.create_account(
            "otheradmin", "Forum Admin", "synthetic-password", role="admin"
        )
        login = forum_members.login("otheradmin", "synthetic-password")
    assert login is not None

    with portal_gateway(home) as url:
        with pytest.raises(InvalidStatus) as denied:
            with connect(url, open_timeout=5):
                pytest.fail("an unauthenticated client connected")
        assert denied.value.response.status_code == 401
        with owner_socket(url) as owner, owner_socket(url, login[1]) as admin:
            assert (
                CAPABILITY
                in owner("gateway.capabilities")["result"]["capability_names"]
            )
            assert (
                CAPABILITY
                not in admin("gateway.capabilities")["result"]["capability_names"]
            )
            for method in ("push.register", "push.unregister"):
                params = (
                    DEVICE
                    if method == "push.register"
                    else {
                        k: DEVICE[k]
                        for k in ("installation_id", "gateway_scope", "registration_generation")
                    }
                )
                assert admin(method, **params)["error"]["code"] == 4403
                req = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                assert server.dispatch(req)["error"]["code"] == 4403
            assert (
                owner("push.register", **dict(DEVICE, gateway_scope=None))["error"][
                    "code"
                ]
                == 4001
            )
            assert (
                owner("push.register", **dict(DEVICE, gateway_scope="A" * 64))["error"][
                    "code"
                ]
                == 4001
            )
            assert (
                owner("push.register", **dict(DEVICE, token="not hex"))["error"]["code"]
                == 4001
            )
            assert (
                owner("push.register", **dict(DEVICE, profile="default"))["error"][
                    "code"
                ]
                == 4000
            )
            assert owner("push.register", token="legacy-token")["result"]["registered"]
            receipt = owner("push.register", **DEVICE)["result"]
            assert receipt["registered"] and receipt["private_commitments"]
            assert receipt["entry"] == {}
            assert (
                owner("push.unregister", token=DEVICE["token"])["result"]["removed"]
                is False
            )
    assert DEVICE["token"] not in (home / "push_tokens.json").read_text()


def test_private_push_routes_only_to_registered_devices_after_restart(tmp_path):
    from tui_gateway.apns_sender import _send_one, notify_all
    from tui_gateway.private_push import prepare_commitment_pushes

    home = tmp_path / "commitment-e2e-push-owner"
    other = tmp_path / "commitment-e2e-push-other"
    second = dict(
        DEVICE,
        installation_id="10000000-0000-4000-8000-000000000002",
        token="2" * 64,
        gateway_scope="b" * 64,
        bundle_id="com.test.portal.mac",
        platform="macos",
    )
    rotated = dict(DEVICE, token="3" * 64, gateway_scope="c" * 64, registration_generation=2)
    source = "commitment-source-a"
    with portal_gateway(home) as url, owner_socket(url) as call:
        item = call(
            "commitments.capture", session_id=source, text="Build PRIVATE DETAILS"
        )["result"]["commitment"]
        key = dict(commitment_id=item["commitment_id"], source_session_id=source)
        assert call("push.register", **DEVICE)["result"]["private_commitments"]
        assert call("push.register", **second)["result"]["private_commitments"]
        assert call("push.register", token="legacy")["result"]["registered"]
        collision = dict(second, token=DEVICE["token"])
        assert call("push.register", **collision)["error"]["code"] == 4090
        assert call("push.register", **dict(collision, registration_generation=2))["error"]["code"] == 4001
        # Token rejection must roll back the generation as well as the device write.
        assert call("push.register", **dict(second, registration_generation=2))["result"]["registered"]
        assert not prepare_commitment_pushes(
            home, key["commitment_id"], source, "progress"
        )
        assert call("commitments.follow.opt_in", **key, expected_revision=0)["result"][
            "follow"
        ]["enabled"]
        assert call("push.register", **rotated)["result"]["private_commitments"]
    assert stat.S_IMODE((home / "private_push.sqlite3").stat().st_mode) == 0o600

    with portal_gateway(other) as url, owner_socket(url) as call:
        assert call("push.register", **DEVICE)["result"]["private_commitments"]
        assert not prepare_commitment_pushes(
            other, key["commitment_id"], source, "progress"
        )

    requests = []

    def fake_provider(request):
        requests.append(
            (
                request.url.path,
                request.headers["apns-topic"],
                json.loads(request.content),
            )
        )
        return httpx.Response(200)

    with portal_gateway(home) as url, owner_socket(url) as call:
        cid = key["commitment_id"]
        assert not prepare_commitment_pushes(
            home, cid, "commitment-source-b", "progress"
        )
        with httpx.Client(transport=httpx.MockTransport(fake_provider)) as client:
            for kind in ("progress", "needs_attention"):
                for entry, payload in prepare_commitment_pushes(
                    home, cid, source, kind
                ):
                    _send_one(
                        client,
                        {"host": "https://apns.invalid", "bundle_id": "unused"},
                        entry,
                        payload,
                        "synthetic-provider-token",
                    )
        bodies = [
            "A followed commitment was updated.",
            "A followed commitment needs your attention.",
        ]
        assert requests == [
            (
                f"/3/device/{device['token']}",
                device["bundle_id"],
                {
                    "aps": {"alert": {"title": "Portal", "body": body}},
                    "portal_route": "private_thread_v1",
                    "gateway_scope": device["gateway_scope"],
                    "source_session_id": source,
                },
            )
            for body in bodies
            for device in (rotated, second)
        ]

        def unregister(device):
            params = {
                k: device[k] for k in ("installation_id", "gateway_scope", "registration_generation")
            }
            return call("push.unregister", **params)

        assert unregister(DEVICE)["error"]["code"] == 4090
        assert not unregister(dict(rotated, gateway_scope=second["gateway_scope"],
                                   registration_generation=3))["result"]["removed"]
        assert unregister(dict(rotated, registration_generation=4))["result"]["removed"]
        assert not unregister(dict(rotated, registration_generation=5))["result"]["removed"]
        assert [
            entry["token"]
            for entry, _ in prepare_commitment_pushes(home, cid, source, "progress")
        ] == [second["token"]]
        assert not call("commitments.follow.revoke", **key, expected_revision=1)[
            "result"
        ]["follow"]["enabled"]
        assert not prepare_commitment_pushes(home, cid, source, "progress")
    with pytest.raises(ValueError, match="not supported by broadcast"):
        notify_all("Portal", "Generic text", extra=requests[0][2])


def test_delayed_registration_cannot_replace_newer_binding(tmp_path):
    from tui_gateway.private_push import PrivatePushRegistry

    home = tmp_path / "commitment-e2e-push-order"
    old = dict(DEVICE, registration_generation=1)
    new = dict(DEVICE, registration_generation=2, token="9" * 64)
    with portal_gateway(home) as url, owner_socket(url) as call:
        assert call("push.register", **new)["result"]["registered"]
    with portal_gateway(home) as url, owner_socket(url) as call:
        assert call("push.register", **old).get("error", {}).get("code") == 4090
    assert [entry["token"] for entry in PrivatePushRegistry(home).recipients()] == [new["token"]]


def test_revocation_fences_absent_inflight_registration_and_is_owner_scoped(tmp_path):
    from tui_gateway.private_push import PrivatePushRegistry

    home, other = (tmp_path / f"commitment-e2e-push-{name}" for name in ("first", "second"))
    old = dict(DEVICE)
    revoke = {k: old[k] for k in ("installation_id", "gateway_scope")}
    with portal_gateway(other) as url, owner_socket(url) as call:
        assert call("push.register", **old)["result"]["registered"]
    with portal_gateway(home) as url, owner_socket(url) as call:
        assert call("push.unregister", **revoke, registration_generation=2)["result"] == {
            "private_commitments": True, "removed": False, "registration_generation": 2,
        }
    with portal_gateway(home) as url, owner_socket(url) as call:
        assert call("push.register", **old)["error"]["code"] == 4090
        assert call("push.register", **dict(old, registration_generation=3))["result"]["registered"]
        assert call("push.unregister", **revoke, registration_generation=2)["error"]["code"] == 4090
        assert call("push.unregister", **revoke, registration_generation=4)["result"]["removed"]
    assert PrivatePushRegistry(home).recipients() == []
    assert [row["token"] for row in PrivatePushRegistry(other).recipients()] == [old["token"]]


def test_native_ticket_does_not_grant_private_push_registration(tmp_path):
    from tests.gateway.fixtures.local_recovery_probe import (
        child_env,
        daemon,
        rpc,
        websocket,
    )

    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / "state", tmp_path / "user"
    home.mkdir(mode=0o700)
    user.mkdir()
    (home / "config.yaml").write_text("gateway:\n  multiplex_profiles: false\n")
    env = dict(
        child_env(),
        HOME=str(user),
        USERPROFILE=str(user),
        HERMES_HOME=str(home),
        PYTHONPATH=str(root),
        OPENAI_API_KEY="synthetic",
        OPENAI_BASE_URL="http://127.0.0.1:9/v1",
    )

    async def exercise(description):
        async with websocket(home, description) as ws:
            ready = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert ready["params"]["type"] == "gateway.ready"
            caps = await rpc(ws, "gateway.capabilities")
            assert CAPABILITY not in caps.get("result", {}).get("capability_names", [])
            for method, params in (
                ("push.register", DEVICE),
                (
                    "push.unregister",
                    {
                        k: DEVICE[k]
                        for k in ("installation_id", "gateway_scope", "registration_generation")
                    },
                ),
            ):
                reply = await rpc(ws, method, **params)
                assert reply["error"]["code"] in (4403, -32601), reply

    with daemon(root, home, env, barrier=False) as (_, description):
        asyncio.run(exercise(description))
    assert not (home / "private_push.sqlite3").exists()
    assert not (home / "push_tokens.json").exists()
