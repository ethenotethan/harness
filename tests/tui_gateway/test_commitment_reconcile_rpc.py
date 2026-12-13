"""Exercise association and provider observations through authenticated Portal RPCs."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

from tests.tui_gateway.test_commitment_follow_rpc import owner_socket, portal_gateway


SOURCE_A = "commitment-source-a"
SOURCE_B = "commitment-source-b"
PR_A = "https://github.com/example/clock/pull/93"
PR_B = "https://github.com/example/clock-ci/pull/97"
ASSOCIATE = "commitments.associate"
RECONCILE = "commitments.reconcile"


def configure_github_peer(_home, base):
    from tui_gateway import commitment_github

    commitment_github.API_BASE = base


@contextmanager
def github_peer():
    states = {93: ("open", "success"), 97: ("open", "failure")}
    requested = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            parts = self.path.split("?")[0].split("/")
            repo = "/".join(parts[2:4])
            number = {"example/clock": 93, "example/clock-ci": 97}[repo]
            state, conclusion = states[number]
            if state == "unavailable":
                self.send_error(503)
                return
            sha = str(number) * 20
            if parts[4:] == ["pulls", str(number)]:
                body = {"html_url": f"https://github.com/{repo}/pull/{number}", "number": number,
                        "state": "closed" if state == "merged" else state, "merged": state == "merged",
                        "head": {"sha": sha}}
            else:
                assert parts[4:] == ["commits", sha, "check-runs"]
                body = {"total_count": 1, "check_runs": [{"status": "completed", "conclusion": conclusion,
                                                         "head_sha": sha}]}
            content = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", states, requested
        finally:
            server.shutdown()
            thread.join()


def result(call, method, **params):
    frame = call(method, **params)
    assert "result" in frame, frame
    return frame["result"]


def test_multi_source_reconciliation_survives_portal_gateway_restart(tmp_path):
    home = tmp_path / "commitment-e2e-reconcile"
    with github_peer() as (base, states, requested):
        prepare = (__name__, "configure_github_peer", base)
        with portal_gateway(home, prepare=prepare) as url, owner_socket(url) as call:
            assert not result(call, "commitments.list")["commitments"]
            initial = result(call, "commitments.capture", session_id=SOURCE_A,
                             text="Review Clock Out Cash In hardening and verify CI")["commitment"]
            cid = initial["commitment_id"]
            key = dict(commitment_id=cid, project_key="clock-out-cash-in", outcome_key="hardening-ci")
            first = result(call, ASSOCIATE, **key, revision=1, source_session_id=SOURCE_A,
                           pull_requests=[PR_A])["commitment"]
            second = result(call, ASSOCIATE, **key, revision=first["revision"], source_session_id=SOURCE_B,
                            pull_requests=[PR_B])["commitment"]
            assert second["source_session_id"] == SOURCE_A
            assert second["source_session_ids"] == [SOURCE_A, SOURCE_B]
            assert second["pull_requests"] == sorted([PR_A, PR_B])
            assert second["source_pull_requests"] == {SOURCE_A: [PR_A], SOURCE_B: [PR_B]}
            assert result(call, ASSOCIATE, **key, revision=second["revision"], source_session_id=SOURCE_B,
                          pull_requests=[PR_B])["commitment"] == second
            assert call(ASSOCIATE, **key, revision=1, source_session_id=SOURCE_B,
                        pull_requests=[PR_B])["error"]["code"] == 4090
            assert {ASSOCIATE, RECONCILE} <= set(result(call, "gateway.capabilities")["capability_names"])
            blocked = result(call, RECONCILE, commitment_id=cid, revision=second["revision"])["commitment"]
            assert blocked["blocker"] == "GitHub checks failed"
            assert PR_B in blocked["next_action"]
            assert {p["url"]: (p["state"], p["checks"]) for p in blocked["github_observations"]} == {
                PR_A: ("open", "passing"), PR_B: ("open", "failing")}
            assert len(requested) == 4
            assert blocked["status"] != "closed" and not blocked["completion_evidence"]
            assert result(call, RECONCILE, commitment_id=cid, revision=blocked["revision"])["commitment"] == blocked
            assert call("commitments.follow.opt_in", commitment_id=cid, source_session_id=SOURCE_B,
                        expected_revision=0)["error"]["code"] == 4001

        with portal_gateway(home, prepare=prepare) as url, owner_socket(url) as call:
            assert result(call, "commitments.list")["commitments"] == [blocked]
            states[93] = ("unavailable", "success")  # second provider read fails after first PR succeeds
            assert call(RECONCILE, commitment_id=cid, revision=blocked["revision"])["error"]["code"] == 5020
            assert result(call, "commitments.list")["commitments"] == [blocked]
            states.update({93: ("merged", "success"), 97: ("open", "success")})
            waiting = result(call, RECONCILE, commitment_id=cid, revision=blocked["revision"])["commitment"]
            assert waiting["blocker"] == "Pull requests still open"
            assert PR_B in waiting["next_action"]
            states[97] = ("merged", "success")
            review = result(call, RECONCILE, commitment_id=cid, revision=waiting["revision"])["commitment"]
            assert review["commitment_id"] == cid and review["revision"] == waiting["revision"] + 1
            assert review["source_session_ids"] == [SOURCE_A, SOURCE_B]
            assert review["blocker"] is None and review["next_actor"] == "user"
            assert review["status"] == "needs_you" and not review["completion_evidence"]

        with portal_gateway(home, prepare=prepare) as url, owner_socket(url) as call:
            assert result(call, "commitments.list")["commitments"] == [review]
            assert result(call, "commitments.history", commitment_id=cid)["history"] == [
                initial, first, second, blocked, waiting, review]
            assert call(RECONCILE, commitment_id=cid, revision=blocked["revision"])["error"]["code"] == 4090
            assert call("commitments.update", commitment_id=cid, revision=review["revision"],
                        changes={"status": "closed"})["error"]["code"] == 4001


def test_association_refuses_mismatched_scope_and_duplicate_outcome(tmp_path, monkeypatch):
    from tui_gateway import forum_members

    home = tmp_path / "commitment-e2e-association-scope"
    home.mkdir()
    with monkeypatch.context() as scope:
        scope.setenv("HERMES_HOME", str(home))
        forum_members.create_account("forumadmin", "Forum Admin", "synthetic-password", role="admin")
        login = forum_members.login("forumadmin", "synthetic-password")
    assert login is not None
    with portal_gateway(home) as url, owner_socket(url) as call:
        a = result(call, "commitments.capture", session_id=SOURCE_A, text="Review clock CI")["commitment"]
        b = result(call, "commitments.capture", session_id=SOURCE_B, text="Test clock CI")["commitment"]
        params = dict(project_key="clock", outcome_key="ci", commitment_id=a["commitment_id"],
                      revision=1, source_session_id=SOURCE_A)
        with owner_socket(url, login[1]) as admin:
            assert not {ASSOCIATE, RECONCILE} & set(result(admin, "gateway.capabilities")["capability_names"])
            assert admin(ASSOCIATE, **params)["error"]["code"] == 4403
            assert admin(RECONCILE, commitment_id=a["commitment_id"], revision=1)["error"]["code"] == 4403
        for invalid in ({"source_session_id": "foreign-source"}, {"pull_requests": ["https://example.invalid/a"]},
                        {"pull_requests": ["https://github.com/example/../pull/93"]}):
            assert call(ASSOCIATE, **dict(params, **invalid))["error"]["code"] == 4001
        binding = result(call, ASSOCIATE, **params, pull_requests=[PR_A])["commitment"]

    with portal_gateway(home) as url, owner_socket(url) as call:
        conflict = call(ASSOCIATE, **dict(params, commitment_id=b["commitment_id"], source_session_id=SOURCE_B))
        assert conflict["error"]["code"] == 4090 and a["commitment_id"] in conflict["error"]["message"]
        assert result(call, "commitments.list")["commitments"] == [b, binding]
    with portal_gateway(tmp_path / "commitment-e2e-association-other") as url, owner_socket(url) as call:
        assert call(ASSOCIATE, **params)["error"]["code"] == 4001
        assert not result(call, "commitments.list")["commitments"]
