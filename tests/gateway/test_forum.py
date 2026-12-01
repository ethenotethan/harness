"""The forum: its members, its channels, the RPCs, the agent's replies to a
mention, and what a member's socket is allowed to do."""

import asyncio
import contextvars
import json
import threading

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hermes_constants import reset_hermes_home_override, set_hermes_home_override

OWNER_KEY = "owner-key-0123456789abcdef"


@pytest.fixture
def hermes_home(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    token = set_hermes_home_override(home)
    try:
        yield home
    finally:
        reset_hermes_home_override(token)


@pytest.fixture
def events(monkeypatch):
    from tui_gateway import server

    seen = []
    monkeypatch.setattr(
        server, "_broadcast_global_event", lambda name, payload=None, **kw: seen.append((name, payload)))
    return seen


class _Socket:
    """A transport as the forum handlers see it: only who it belongs to."""

    def __init__(self, member=None):
        self.forum_member = member
        self.frames = []

    def write(self, obj):
        self.frames.append(obj)
        return True

    def close(self):
        pass


def _call(method, params=None, *, member=None):
    from tui_gateway import server

    return server.dispatch(
        {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}, _Socket(member))


def _general():
    from tui_gateway import forum_store

    return forum_store.list_channels()[0]


# ── Members ──────────────────────────────────────────────────────────────


def test_an_invited_member_connects_with_a_token_that_is_never_stored(hermes_home):
    from tui_gateway import forum_members as members

    member, token = members.invite("  Ada   Lovelace ", "member")
    assert member["name"] == "Ada Lovelace" and member["role"] == "member"
    assert token.startswith("hfm_")
    assert members.authenticate(token) == member
    assert token not in (hermes_home / "forum" / "members.json").read_text()

    assert members.authenticate(token + "x") is None
    assert members.authenticate("") is None
    assert members.authenticate(OWNER_KEY) is None


def test_revoking_stops_the_token_and_keeps_the_person_out_of_the_list(hermes_home):
    from tui_gateway import forum_members as members

    member, token = members.invite("Ada")
    assert members.revoke(member["id"]) is True
    assert members.authenticate(token) is None
    assert members.is_active(member["id"]) is False
    assert [m["id"] for m in members.list_members()] == ["owner"]
    assert members.revoke(member["id"]) is False

    # The name is free again once its holder is gone.
    assert members.invite("Ada")[0]["id"] != member["id"]


@pytest.mark.parametrize("name, role, message", [
    ("", "member", "name is required"),
    ("x" * 41, "member", "exceeds"),
    ("Ada", "root", "role must be"),
    (None, "member", "must be a string"),
])
def test_invalid_invitations_are_refused(hermes_home, name, role, message):
    from tui_gateway import forum_members as members

    with pytest.raises(ValueError, match=message):
        members.invite(name, role)


def test_two_people_cannot_share_a_name(hermes_home):
    from tui_gateway import forum_members as members

    members.rename("owner", "Grace")
    members.invite("Ada")
    with pytest.raises(ValueError, match="already in use"):
        members.invite("ada")
    with pytest.raises(ValueError, match="already in use"):
        members.invite("GRACE")


def test_a_member_is_held_to_the_forum_and_an_admin_is_not(hermes_home):
    from tui_gateway import forum_members as members

    member, _ = members.invite("Ada")
    admin, _ = members.invite("Grace", "admin")
    assert members.is_restricted(member) is True
    assert members.is_restricted(admin) is False
    assert members.is_restricted(None) is False

    assert members.member_may_call("forum.message.post")
    assert members.member_may_call("gateway.capabilities")
    for method in ("session.list", "files.read", "artifact.delete", "artifact.share", "artifact.action.invoke",
                   "forumx.post", None):
        assert not members.member_may_call(method)
    # Shared surfaces are reachable method by method; what is shared is checked per call.
    assert members.member_may_call("artifact.get") and members.member_may_call("artifact.list")

    def event(kind):
        return {"jsonrpc": "2.0", "method": "event", "params": {"type": kind, "payload": {}}}

    assert members.member_may_receive(event("forum.message.posted"))
    assert members.member_may_receive({"jsonrpc": "2.0", "id": 1, "result": {}})
    assert not members.member_may_receive(event("artifact.changed"))
    assert not members.member_may_receive(event("message.delta"))
    # What the gateway asks of a client is not for a member to answer.
    assert not members.member_may_receive({"jsonrpc": "2.0", "id": "srv-1", "method": "approval.request", "params": {}})


# ── Accounts ─────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_carried_lockouts():
    from tui_gateway import forum_members

    forum_members._failures.clear()


def test_an_account_signs_in_with_its_password_and_each_device_gets_its_own_token(hermes_home):
    from tui_gateway import forum_members as members

    ada = members.create_account(" Ada ", "Ada Lovelace", "correct horse", "member")
    assert ada["username"] == "ada" and ada["role"] == "member"
    stored = (hermes_home / "forum" / "members.json").read_text()
    assert "correct horse" not in stored and "scrypt$" in stored

    assert members.login("ada", "wrong horse") is None
    assert members.login("nobody", "correct horse") is None
    laptop = members.login("ADA", "correct horse")
    phone = members.login("ada", "correct horse")
    assert laptop[0] == phone[0] == ada and laptop[1] != phone[1]
    assert members.authenticate(laptop[1]) == ada and members.authenticate(phone[1]) == ada
    assert laptop[1] not in (hermes_home / "forum" / "members.json").read_text()

    # Signing one device out leaves the other in; only its own token does it.
    assert members.logout(ada["id"], laptop[1]) is True
    assert members.authenticate(laptop[1]) is None and members.authenticate(phone[1]) == ada
    assert members.logout("u-someone-else", phone[1]) is False


def test_changing_a_password_signs_every_other_device_out(hermes_home):
    from tui_gateway import forum_members as members

    ada = members.create_account("ada", "Ada", "correct horse")
    laptop, phone = members.login("ada", "correct horse")[1], members.login("ada", "correct horse")[1]

    assert members.set_password(ada["id"], "battery staple", keep_token=laptop) == ada
    assert members.authenticate(laptop) == ada and members.authenticate(phone) is None
    assert members.login("ada", "correct horse") is None
    assert members.login("ada", "battery staple")[0] == ada

    members.revoke(ada["id"])
    assert members.login("ada", "battery staple") is None and members.authenticate(laptop) is None


@pytest.mark.parametrize("username, name, password, message", [
    ("a", "Ada", "correct horse", "username must be"),
    ("Ada Lovelace", "Ada", "correct horse", "username must be"),
    ("ada", "Ada", "short", "at least 8"),
    ("ada", "Ada", "x" * 201, "exceeds"),
    ("ada", "", "correct horse", "name is required"),
])
def test_invalid_accounts_are_refused(hermes_home, username, name, password, message):
    from tui_gateway import forum_members as members

    with pytest.raises(ValueError, match=message):
        members.create_account(username, name, password)


def test_usernames_and_names_are_each_used_once(hermes_home):
    from tui_gateway import forum_members as members

    members.create_account("ada", "Ada", "correct horse")
    with pytest.raises(ValueError, match="username"):
        members.create_account("ADA", "Someone Else", "correct horse")
    with pytest.raises(ValueError, match="name"):
        members.create_account("ada2", "ada", "correct horse")


def test_nobody_can_take_the_name_of_the_agent_the_owner_or_another_person(hermes_home, events):
    """A message carries its author's name and nothing else a reader checks."""
    from tui_gateway import forum_members as members

    members.rename("owner", "Ethen")
    ada = members.create_account("ada", "Ada", "correct horse")
    bo, _ = members.invite("Bo")

    for name in ("Portal", "portal", " PORTAL ", "System", "ethen", "Bo"):
        assert _call("forum.member.rename", {"name": name}, member=ada)["error"]["code"] == 4002, name
    for name in ("Portal", "System", "bo", "ADA", "Ethen"):
        with pytest.raises(ValueError, match="already in use"):
            members.create_account("eve", name, "correct horse")
        with pytest.raises(ValueError, match="already in use"):
            members.invite(name)
    # The key's holder makes an admin account in the name they already go by.
    assert members.create_account("ethen", "Ethen", "correct horse", "admin")["name"] == "Ethen"
    with pytest.raises(ValueError, match="username"):
        members.create_account("portal", "Someone", "correct horse")
    assert _call("forum.member.rename", {"name": "ada"}, member=bo)["error"]["code"] == 4002

    # Keeping your own name, or changing only its case, is not taking someone's.
    assert _call("forum.member.rename", {"name": "ADA"}, member=ada)["result"]["member"]["name"] == "ADA"
    assert members.rename("owner", "E.")["name"] == "E."
    # A name is free again once its holder is gone.
    members.revoke(bo["id"])
    assert _call("forum.member.rename", {"name": "Bo"}, member=ada)["result"]["member"]["name"] == "Bo"


def test_a_sign_in_that_loses_a_race_with_a_revoke_or_a_password_change_is_refused(hermes_home, monkeypatch):
    from tui_gateway import forum_members as members

    ada = members.create_account("ada", "Ada", "correct horse")
    real = members._password_matches

    def revoke_meanwhile(stored, password):
        matched = real(stored, password)
        members.revoke(ada["id"])
        return matched

    monkeypatch.setattr(members, "_password_matches", revoke_meanwhile)
    assert members.login("ada", "correct horse") is None

    bo = members.create_account("bo", "Bo", "correct horse")

    def change_meanwhile(stored, password):
        matched = real(stored, password)
        monkeypatch.setattr(members, "_password_matches", real)
        members.set_password(bo["id"], "battery staple")
        return matched

    monkeypatch.setattr(members, "_password_matches", change_meanwhile)
    assert members.login("bo", "correct horse") is None
    assert members.login("bo", "battery staple")[0] == bo


def test_wrong_passwords_lock_a_username_out_for_a_while_and_a_right_one_clears_the_count(hermes_home, monkeypatch):
    from tui_gateway import forum_members as members

    key = "ada|10.0.0.9"
    for _ in range(members.MAX_FAILURES - 1):
        members.note_sign_in(key, False)
        assert members.sign_in_blocked(key) == 0
    members.note_sign_in(key, True)
    assert members.sign_in_blocked(key) == 0

    for _ in range(members.MAX_FAILURES):
        members.note_sign_in(key, False)
    assert 0 < members.sign_in_blocked(key) <= members.LOCKOUT_SECONDS
    assert members.sign_in_blocked("ada|10.0.0.10") == 0, "another address is not locked out with it"

    real = members.time.time
    monkeypatch.setattr(members.time, "time", lambda: real() + members.LOCKOUT_SECONDS + 1)
    assert members.sign_in_blocked(key) == 0


def test_the_account_rpcs_keep_passwords_to_their_owner_and_the_managers(hermes_home, events):
    from tui_gateway import forum_members as members

    made = _call("forum.member.create", {
        "username": "ethen", "name": "Ethen", "password": "correct horse", "role": "admin"})["result"]["member"]
    assert made["role"] == "admin" and made["username"] == "ethen"
    ada = _call("forum.member.create", {"username": "ada", "name": "Ada", "password": "correct horse"},
                member=made)["result"]["member"]
    token = members.login("ada", "correct horse")[1]

    assert _call("forum.member.create", {"username": "eve", "name": "Eve", "password": "correct horse"},
                 member=ada)["error"]["code"] == 4403
    assert _call("forum.member.create", {"username": "ada", "name": "Other", "password": "correct horse"}
                 )["error"]["code"] == 4002

    # Your own password needs the current one, and keeps this device signed in.
    change = {"password": "battery staple", "token": token}
    assert _call("forum.member.set_password", change, member=ada)["error"]["code"] == 4403
    assert _call("forum.member.set_password", {**change, "current_password": "nope"}, member=ada)["error"]["code"] == 4403
    assert _call("forum.member.set_password", {**change, "password": "short", "current_password": "correct horse"},
                 member=ada)["error"]["code"] == 4002
    assert "result" in _call("forum.member.set_password", {**change, "current_password": "correct horse"}, member=ada)
    assert members.authenticate(token) == ada

    # A member cannot reset someone else; a manager can, and it signs them out.
    assert _call("forum.member.set_password", {"member_id": made["id"], "password": "battery staple"},
                 member=ada)["error"]["code"] == 4403
    assert "result" in _call("forum.member.set_password", {"member_id": ada["id"], "password": "new password"})
    assert members.authenticate(token) is None and members.login("ada", "new password")

    again = members.login("ada", "new password")[1]
    assert _call("forum.logout", {"token": again}, member=made)["result"] == {"signed_out": False}
    assert _call("forum.logout", {"token": again}, member=ada)["result"] == {"signed_out": True}
    assert members.authenticate(again) is None


# ── Channels and messages ────────────────────────────────────────────────


def test_a_forum_starts_with_general_and_channels_are_named_like_slugs(hermes_home):
    from tui_gateway import forum_store as store

    assert [c["name"] for c in store.list_channels()] == ["general"]
    created = store.create_channel("#Dev-Ops", "Deploys\nand alerts", created_by="owner")
    assert created["name"] == "dev-ops" and created["topic"] == "Deploys and alerts"
    assert [c["name"] for c in store.list_channels()] == ["dev-ops", "general"]

    for bad in ("", "has space", "-lead", "x" * 33, None):
        with pytest.raises(ValueError):
            store.create_channel(bad, created_by="owner")
    with pytest.raises(ValueError, match="already exists"):
        store.create_channel("DEV-OPS", created_by="owner")


def test_messages_page_backwards_and_replies_join_the_top_level_thread(hermes_home):
    from tui_gateway import forum_store as store

    channel = _general()
    ada = {"id": "u-1", "name": "Ada"}
    posted = [store.post_message(channel["id"], f"message {i}", author=ada) for i in range(5)]
    assert [m["seq"] for m in posted] == sorted(m["seq"] for m in posted)

    newest = store.list_messages(channel["id"], limit=2)
    assert [m["body"] for m in newest] == ["message 3", "message 4"]
    older = store.list_messages(channel["id"], before_seq=newest[0]["seq"], limit=2)
    assert [m["body"] for m in older] == ["message 1", "message 2"]

    reply = store.post_message(channel["id"], "a reply", author=ada, thread_id=posted[0]["id"])
    nested = store.post_message(channel["id"], "a reply to the reply", author=ada, thread_id=reply["id"])
    assert reply["thread_id"] == nested["thread_id"] == posted[0]["id"]

    assert _general()["last_seq"] == nested["seq"] and _general()["message_count"] == 7


def test_invalid_messages_are_refused(hermes_home):
    from tui_gateway import forum_store as store

    channel = _general()
    other = store.create_channel("other", created_by="owner")
    ada = {"id": "u-1", "name": "Ada"}
    root = store.post_message(channel["id"], "hello", author=ada)

    with pytest.raises(ValueError, match="required"):
        store.post_message(channel["id"], "   ", author=ada)
    with pytest.raises(ValueError, match="exceeds"):
        store.post_message(channel["id"], "x" * 8001, author=ada)
    with pytest.raises(ValueError, match="control characters"):
        store.post_message(channel["id"], "bell\x07", author=ada)
    with pytest.raises(LookupError):
        store.post_message("c-nope", "hello", author=ada)
    with pytest.raises(LookupError):
        store.post_message(other["id"], "wrong channel", author=ada, thread_id=root["id"])


def test_an_archived_channel_keeps_its_history_and_takes_no_more_messages(hermes_home):
    from tui_gateway import forum_store as store

    channel = store.create_channel("old", created_by="owner")
    store.post_message(channel["id"], "kept", author={"id": "u-1", "name": "Ada"})
    assert store.archive_channel(channel["id"])["archived_at"]
    assert store.archive_channel(channel["id"]) is None

    assert [c["name"] for c in store.list_channels()] == ["general"]
    assert "old" in [c["name"] for c in store.list_channels(include_archived=True)]
    assert [m["body"] for m in store.list_messages(channel["id"])] == ["kept"]
    with pytest.raises(ValueError, match="archived"):
        store.post_message(channel["id"], "late", author={"id": "u-1", "name": "Ada"})


def test_a_reply_left_working_by_a_dead_process_is_marked_failed_on_the_next_start(hermes_home):
    from tui_gateway import forum_agent, forum_store as store

    channel = _general()
    stuck = store.post_message(channel["id"], "", author=forum_agent.AGENT, kind="agent", status="working")
    assert store.get_message(stuck["id"])["status"] == "working"

    store._recovered.clear()  # what a new process starts with
    settled = store.get_message(stuck["id"])
    assert settled["status"] == "failed" and "restarted" in settled["body"]


# ── RPCs ─────────────────────────────────────────────────────────────────


def test_the_caller_is_whoever_the_socket_belongs_to(hermes_home, events):
    from tui_gateway import forum_members as members

    ada, _ = members.invite("Ada")
    assert _call("forum.whoami")["result"]["me"]["role"] == "owner"
    who = _call("forum.whoami", member=ada)["result"]
    assert who["me"] == ada and who["agent"]["mention"] == "@portal"

    channel = _general()
    posted = _call("forum.message.post", {"channel_id": channel["id"], "body": "hi"}, member=ada)["result"]
    assert posted["message"]["author"] == {"id": ada["id"], "name": "Ada", "kind": "user"}
    assert posted.get("reply") is None
    # A client cannot post as someone else: there is no author param to send.
    forged = _call("forum.message.post", {"channel_id": channel["id"], "body": "hi", "author": "owner"}, member=ada)
    assert forged["error"]["code"] == 4000

    assert events == [("forum.message.posted", {"channel_id": channel["id"], "message": posted["message"]})]


def test_only_the_owner_or_an_admin_manages_members_and_channels(hermes_home, events):
    from tui_gateway import forum_members as members

    ada, _ = members.invite("Ada")
    grace, _ = members.invite("Grace", "admin")
    channel = _call("forum.channel.create", {"name": "dev", "topic": "code"}, member=ada)["result"]["channel"]

    assert _call("forum.member.invite", {"name": "Eve"}, member=ada)["error"]["code"] == 4403
    assert _call("forum.member.revoke", {"member_id": grace["id"]}, member=ada)["error"]["code"] == 4403
    assert _call("forum.channel.archive", {"channel_id": channel["id"]}, member=ada)["error"]["code"] == 4403
    assert _call("forum.member.rename", {"member_id": grace["id"], "name": "G"}, member=ada)["error"]["code"] == 4403

    assert _call("forum.member.rename", {"name": "Ada L."}, member=ada)["result"]["member"]["name"] == "Ada L."
    invited = _call("forum.member.invite", {"name": "Eve"}, member=grace)["result"]
    assert members.authenticate(invited["token"])["id"] == invited["member"]["id"]
    assert _call("forum.channel.archive", {"channel_id": channel["id"]}, member=grace)["result"]["channel"]["archived_at"]
    assert _call("forum.member.revoke", {"member_id": ada["id"]})["result"] == {"revoked": ada["id"]}

    assert [name for name, _ in events] == [
        "forum.channel.changed", "forum.member.changed", "forum.member.changed",
        "forum.channel.changed", "forum.member.changed",
    ]


def test_the_rpcs_answer_not_found_and_invalid_input_with_their_codes(hermes_home, events):
    channel = _general()
    assert _call("forum.message.list", {"channel_id": "c-nope"})["error"]["code"] == 4004
    assert _call("forum.message.post", {"channel_id": "c-nope", "body": "x"})["error"]["code"] == 4004
    assert _call("forum.message.post", {"channel_id": channel["id"], "body": ""})["error"]["code"] == 4002
    assert _call("forum.channel.create", {"name": "no spaces"})["error"]["code"] == 4002
    assert _call("forum.member.invite", {"name": ""})["error"]["code"] == 4002
    assert _call("forum.member.revoke", {"member_id": "u-nope"})["error"]["code"] == 4004
    assert _call("forum.message.list", {"channel_id": channel["id"], "limit": 500})["result"]["messages"] == []
    assert events == []


def test_a_page_says_whether_older_messages_remain(hermes_home, events):
    channel = _general()
    for i in range(3):
        _call("forum.message.post", {"channel_id": channel["id"], "body": f"m{i}"})
    page = _call("forum.message.list", {"channel_id": channel["id"], "limit": 2})["result"]
    assert [m["body"] for m in page["messages"]] == ["m1", "m2"] and page["has_more"] is True
    rest = _call("forum.message.list", {
        "channel_id": channel["id"], "limit": 2, "before_seq": page["messages"][0]["seq"]})["result"]
    assert [m["body"] for m in rest["messages"]] == ["m0"] and rest["has_more"] is False


def test_the_capability_is_advertised():
    assert "forum.message" in _call("gateway.capabilities")["result"]["capability_names"]


# ── The agent ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("body, mentioned", [
    ("@portal what broke?", True),
    ("hey @Portal, look", True),
    ("(@portal)", True),
    ("mail me at ada@portal.dev", False),
    ("ask @portalfan", False),
    ("the portal is down", False),
    ("@@portal", False),
])
def test_a_mention_is_the_handle_on_its_own(body, mentioned):
    from tui_gateway import forum_agent

    assert forum_agent.mentions_agent(body) is mentioned


class _Agent:
    """Stands in for the session handlers the forum calls in-process."""

    def __init__(self, monkeypatch):
        from tui_gateway import forum_agent, server

        self.created, self.resumed, self.prompts = [], [], []
        self.reply = lambda prompt: {"status": "settled", "text": "Deploy 41 failed on a migration."}
        self.hold = None  # set to a threading.Event to keep a turn running
        self.then_fallback = False  # also send what the turn thread sends when it ends
        self.profile_home = None  # the home bound while the turn reports back
        self.done = threading.Event()
        monkeypatch.setitem(server._methods, "session.create", self._create)
        monkeypatch.setitem(server._methods, "session.resume", self._resume)
        monkeypatch.setitem(server._methods, "prompt.submit", self._submit)
        monkeypatch.setattr(server, "_sessions", {})
        monkeypatch.setattr(forum_agent, "_busy", set())
        monkeypatch.setattr(forum_agent, "_runtime", {})
        # The forum profile exists and is sandboxed, unless a test says otherwise.
        monkeypatch.setattr(forum_agent, "agent_problem", lambda profile="forum": None)
        self.server = server

    def _create(self, rid, params):
        sid = f"live{len(self.created)}"
        self.created.append(params)
        self.server._sessions[sid] = {"running": False}
        return {"result": {"session_id": sid, "stored_session_id": f"stored{len(self.created) - 1}"}}

    def _resume(self, rid, params):
        self.resumed.append(params["session_id"])
        self.server._sessions["resumed"] = {"running": False}
        return {"result": {"session_id": "resumed"}}

    def _submit(self, rid, params):
        self.prompts.append((params["session_id"], params["text"]))
        callback = params["_forum_terminal_callback"]

        def finish():
            if self.hold is not None:
                self.hold.wait(5)
            # A real turn reports back with the agent profile's home bound, not the forum's.
            token = set_hermes_home_override(self.profile_home) if self.profile_home else None
            try:
                callback(self.reply(params["text"]))
            finally:
                if token is not None:
                    reset_hermes_home_override(token)
            if self.then_fallback:
                callback({"status": "failed", "text": "", "error": "the agent did not start", "fallback": True})
            self.done.set()

        # The real turn thread shares the gateway's home; here it is a per-test override.
        threading.Thread(target=contextvars.copy_context().run, args=(finish,), daemon=True).start()
        return {"result": {"status": "streaming"}}

    def wait(self):
        assert self.done.wait(5), "the agent's turn never finished"
        self.done.clear()


def _updated(events):
    return [payload["message"] for name, payload in events if name == "forum.message.updated"]


def test_a_mention_is_answered_in_the_thread_by_a_session_named_for_the_channel(hermes_home, events, monkeypatch):
    from tui_gateway import forum_members as members, forum_store as store

    agent = _Agent(monkeypatch)
    ada, _ = members.invite("Ada")
    channel = _general()
    _call("forum.message.post", {"channel_id": channel["id"], "body": "deploys look red"}, member=ada)

    posted = _call("forum.message.post", {"channel_id": channel["id"], "body": "@portal what broke?"})["result"]
    placeholder = posted["reply"]
    assert placeholder["status"] == "working" and placeholder["thread_id"] == posted["message"]["id"]
    assert placeholder["author"] == {"id": "portal", "name": "Portal", "kind": "agent"}
    agent.wait()

    # Never the owner's own agent: every forum session is the forum profile's.
    assert agent.created == [{"profile": "forum", "title": "#general: what broke?", "close_on_disconnect": False}]
    sid, prompt = agent.prompts[0]
    assert sid == "live0"
    assert "mentioned in #general" in prompt and "Ada: deploys look red" in prompt
    assert prompt.endswith(f"{members.owner()['name']}: @portal what broke?")

    settled = store.get_message(placeholder["id"])
    assert settled["body"] == "Deploy 41 failed on a migration."
    assert "status" not in settled and settled["session_id"] == "stored0"
    assert _updated(events) == [settled]


def test_later_mentions_in_a_thread_continue_its_session_with_only_what_is_new(hermes_home, events, monkeypatch):
    from tui_gateway import forum_members as members

    agent = _Agent(monkeypatch)
    ada, _ = members.invite("Ada")
    channel = _general()
    root = _call("forum.message.post", {"channel_id": channel["id"], "body": "@portal what broke?"})["result"]["message"]
    agent.wait()

    thread = {"channel_id": channel["id"], "thread_id": root["id"]}
    _call("forum.message.post", {**thread, "body": "it was the migration"}, member=ada)
    _call("forum.message.post", {**thread, "body": "@portal can you roll it back?"}, member=ada)
    agent.wait()

    assert len(agent.created) == 1
    assert agent.prompts[1] == ("live0", "Ada: it was the migration\nAda: @portal can you roll it back?")

    # After a restart the live session is gone: the stored one is resumed.
    agent.server._sessions.clear()
    _call("forum.message.post", {**thread, "body": "@portal and now?"}, member=ada)
    agent.wait()
    assert agent.resumed == ["stored0"] and agent.prompts[2][0] == "resumed" and len(agent.created) == 1

    # A mention under another top-level message is another session.
    _call("forum.message.post", {"channel_id": channel["id"], "body": "@portal unrelated"})
    agent.wait()
    assert len(agent.created) == 2


def test_a_mention_while_the_thread_is_being_answered_is_refused_not_queued(hermes_home, events, monkeypatch):
    agent = _Agent(monkeypatch)
    agent.hold = threading.Event()
    channel = _general()
    first = _call("forum.message.post", {"channel_id": channel["id"], "body": "@portal one"})["result"]
    second = _call("forum.message.post", {
        "channel_id": channel["id"], "thread_id": first["message"]["id"], "body": "@portal two"})["result"]

    assert second["reply"]["status"] == "failed" and "still answering" in second["reply"]["body"]
    agent.hold.set()
    agent.wait()
    assert len(agent.prompts) == 1

    third = _call("forum.message.post", {
        "channel_id": channel["id"], "thread_id": first["message"]["id"], "body": "@portal three"})["result"]
    assert third["reply"]["status"] == "working"
    agent.wait()


@pytest.mark.parametrize("outcome, expected", [
    ({"status": "failed", "text": "", "error": "provider returned 529"}, "provider returned 529"),
    ({"status": "cancelled", "text": "partial"}, "stopped before a reply"),
    ({"status": "settled", "text": "   "}, "without a reply"),
])
def test_a_turn_that_does_not_produce_a_reply_says_why(hermes_home, events, monkeypatch, outcome, expected):
    from tui_gateway import forum_store as store

    agent = _Agent(monkeypatch)
    agent.reply = lambda prompt: outcome
    posted = _call("forum.message.post", {"channel_id": _general()["id"], "body": "@portal go"})["result"]
    agent.wait()
    settled = store.get_message(posted["reply"]["id"])
    assert settled["status"] == "failed" and expected in settled["body"]


def test_a_reply_is_written_to_the_forum_even_though_the_turn_reports_from_the_agents_profile(
        hermes_home, events, monkeypatch, tmp_path):
    from tui_gateway import forum_store as store

    agent = _Agent(monkeypatch)
    agent.profile_home = tmp_path / "profiles" / "forum"
    agent.profile_home.mkdir(parents=True)
    posted = _call("forum.message.post", {"channel_id": _general()["id"], "body": "@portal what broke?"})["result"]
    agent.wait()

    settled = store.get_message(posted["reply"]["id"])
    assert settled["body"] == "Deploy 41 failed on a migration." and "status" not in settled
    assert _updated(events) == [settled]
    assert not (agent.profile_home / "forum").exists(), "the forum must not grow a second database in the agent's profile"


def test_a_turn_that_ends_without_reporting_still_settles_the_reply(hermes_home, events, monkeypatch):
    """The agent never built, or the turn was cancelled before it was ready:
    the turn thread ends and nothing calls the callback with an outcome."""
    from tui_gateway import forum_agent, forum_store as store

    agent = _Agent(monkeypatch)
    agent.reply = lambda prompt: {"status": "failed", "text": "", "error": "no API key for this profile", "fallback": True}
    posted = _call("forum.message.post", {"channel_id": _general()["id"], "body": "@portal hello"})["result"]
    agent.wait()
    settled = store.get_message(posted["reply"]["id"])
    assert settled["status"] == "failed"
    assert settled["body"] == "The agent could not answer: no API key for this profile."
    assert forum_agent.claim(posted["message"]["id"]) is True


def test_the_word_that_a_turns_thread_ended_does_not_overwrite_its_reply(hermes_home, events, monkeypatch):
    from tui_gateway import forum_store as store

    agent = _Agent(monkeypatch)
    agent.then_fallback = True
    posted = _call("forum.message.post", {"channel_id": _general()["id"], "body": "@portal hello"})["result"]
    agent.wait()
    settled = store.get_message(posted["reply"]["id"])
    assert settled["body"] == "Deploy 41 failed on a migration." and "status" not in settled
    assert len(_updated(events)) == 1


def test_a_session_that_cannot_start_fails_the_reply_and_frees_the_thread(hermes_home, events, monkeypatch):
    from tui_gateway import forum_agent, forum_store as store, server

    agent = _Agent(monkeypatch)
    monkeypatch.setitem(server._methods, "session.create", lambda rid, params: {
        "error": {"code": 5000, "message": "no model is configured"}})
    posted = _call("forum.message.post", {"channel_id": _general()["id"], "body": "@portal go"})["result"]
    for _ in range(200):
        if store.get_message(posted["reply"]["id"]).get("status") == "failed":
            break
        threading.Event().wait(0.02)
    settled = store.get_message(posted["reply"]["id"])
    assert settled["status"] == "failed" and "no model is configured" in settled["body"]
    assert forum_agent.claim(posted["message"]["id"]) is True
    assert agent.prompts == []


# ── Whose agent answers ──────────────────────────────────────────────────


@pytest.fixture
def forum_profile(tmp_path, monkeypatch):
    """Where the forum profile would live; a test creates it to make it exist."""
    from hermes_cli import profiles

    from hermes_constants import get_hermes_home

    root = tmp_path / "profiles"

    def profile_dir(name):
        return get_hermes_home() if name == "default" else root / name

    def create(name, **kwargs):
        # What a clone leaves behind: the owner's config and keys, none of their data.
        (root / name).mkdir(parents=True)
        (root / name / "config.yaml").write_text(
            "model:\n  default: big-model\nterminal:\n  backend: local\n  docker_forward_env:\n    - GITHUB_TOKEN\n"
            "memory:\n  provider: honcho\n  memory_enabled: true\n"
            "mcp_servers:\n  bank:\n    command: bank-mcp\n")
        (root / name / ".env").write_text("ANTHROPIC_API_KEY=sk-secret\nexport TERMINAL_BACKEND=local\n# note\nBANK_TOKEN=t\n")
        # ...and, as the real clone does, the owner's built-in memory.
        (root / name / "memories").mkdir()
        (root / name / "memories" / "MEMORY.md").write_text("The owner's savings are at Bank X.")
        (root / name / "memories" / "USER.md").write_text("The owner lives at 1 Private Road.")
        return root / name

    monkeypatch.setattr(profiles, "profile_exists", lambda name: profile_dir(name).is_dir())
    monkeypatch.setattr(profiles, "get_profile_dir", profile_dir)
    monkeypatch.setattr(profiles, "create_profile", create)
    return root / "forum"


def test_the_forum_agent_runs_only_as_its_own_sandboxed_profile(forum_profile):
    from tui_gateway import forum_agent

    assert "hermes profile create forum" in forum_agent.agent_problem()

    forum_profile.mkdir(parents=True)
    assert "not sandboxed" in forum_agent.agent_problem()  # no config at all is the local backend
    (forum_profile / "config.yaml").write_text("terminal:\n  backend: local\n")
    assert "not sandboxed" in forum_agent.agent_problem()

    (forum_profile / "config.yaml").write_text("terminal:\n  backend: docker\n")
    assert forum_agent.agent_problem() is None

    # The profile's .env overrides its config.yaml, in either direction.
    (forum_profile / ".env").write_text("TERMINAL_BACKEND=local\n")
    assert "not sandboxed" in forum_agent.agent_problem()
    (forum_profile / "config.yaml").write_text("terminal:\n  backend: local\n")
    (forum_profile / ".env").write_text('export TERMINAL_BACKEND="docker"\n')
    assert forum_agent.agent_problem() is None
    (forum_profile / ".env").unlink()

    # The owner can accept an unsandboxed agent, but only by saying exactly that.
    (forum_profile / "config.yaml").write_text("terminal:\n  backend: local\nforum:\n  allow_unsandboxed_agent: yes please\n")
    assert "not sandboxed" in forum_agent.agent_problem()
    (forum_profile / "config.yaml").write_text("terminal:\n  backend: local\nforum:\n  allow_unsandboxed_agent: true\n")
    assert forum_agent.agent_problem() is None

    (forum_profile / "config.yaml").write_text("terminal: [unbalanced\n")
    assert "could not be read" in forum_agent.agent_problem()


def test_a_mention_is_refused_in_the_channel_until_the_forum_agent_is_safe_to_run(
        hermes_home, events, monkeypatch, forum_profile):
    from tui_gateway import forum_agent, forum_store as store

    # The real check, against a profile that does not exist yet. No session
    # handler is faked: none may be reached.
    monkeypatch.setattr(forum_agent, "_busy", set())
    posted = _call("forum.message.post", {"channel_id": _general()["id"], "body": "@portal read my files"})["result"]
    for _ in range(200):
        if store.get_message(posted["reply"]["id"]).get("status") == "failed":
            break
        threading.Event().wait(0.02)
    settled = store.get_message(posted["reply"]["id"])
    assert settled["status"] == "failed" and "never run as the owner's own agent" in settled["body"]
    assert "session_id" not in settled
    status = _call("forum.agent.status")["result"]
    assert status["profile"] == "forum" and status["ready"] is False and "hermes profile create" in status["problem"]
    forum_agent.release(posted["message"]["id"])


def test_setting_up_the_forum_agent_clones_the_owners_and_sandboxes_it_to_the_shared_folders(
        hermes_home, forum_profile, tmp_path):
    import hermes_yaml as yaml
    from tui_gateway import forum_agent, forum_members as members

    ada, _ = members.invite("Ada")
    repo, docs = tmp_path / "infra", tmp_path / "docs"
    repo.mkdir()
    docs.mkdir()
    assert _call("forum.agent.setup", {"folders": [{"path": str(repo)}]}, member=ada)["error"]["code"] == 4403

    result = _call("forum.agent.setup", {
        "folders": [{"path": str(repo), "write": True}, {"path": str(docs)}]})["result"]
    assert result["profile"] == "forum" and result["created"] is True
    assert result["folders"] == [f"{repo.resolve()}:/workspace/infra", f"{docs.resolve()}:/workspace/docs:ro"]
    # Names only, so the owner can see what the clone holds without it leaving the gateway.
    assert result["keys"] == ["ANTHROPIC_API_KEY", "BANK_TOKEN"] and "sk-secret" not in json.dumps(result)
    # The clone came with the owner's memory files and memory provider. Neither stays.
    assert result["removed"] == ["mcp_servers", "memories/MEMORY.md", "memories/USER.md", "memory.provider (honcho)"]
    assert not (forum_profile / "memories" / "MEMORY.md").exists()
    assert not (forum_profile / "memories" / "USER.md").exists()
    assert "problem" not in result and forum_agent.agent_problem() is None

    config = yaml.safe_load((forum_profile / "config.yaml").read_text())
    assert config["model"] == {"default": "big-model"}  # the same brain
    assert config["terminal"]["backend"] == "docker"
    assert config["terminal"]["docker_forward_env"] == [] and "mcp_servers" not in config
    assert config["memory"] == {"memory_enabled": True} and config["forum"] == {"memory_cleared": True}
    assert "TERMINAL_BACKEND" not in (forum_profile / ".env").read_text()
    assert "ANTHROPIC_API_KEY=sk-secret" in (forum_profile / ".env").read_text()

    # Running it again changes what is shared and does not clone twice. What the forum
    # agent has noted for itself since is its own, and is kept.
    (forum_profile / "memories" / "MEMORY.md").write_text("The team deploys on Tuesdays.")
    again = _call("forum.agent.setup", {"folders": [{"path": str(docs)}]})["result"]
    assert again["created"] is False and again["folders"] == [f"{docs.resolve()}:/workspace/docs:ro"]
    assert again["removed"] == [] and (forum_profile / "memories" / "MEMORY.md").read_text().startswith("The team")


def test_an_agent_that_may_remember_the_owner_does_not_answer(hermes_home, forum_profile):
    """A forum agent made before setup cleared memory, or one whose memory
    provider was switched back on."""
    import hermes_yaml as yaml
    from tui_gateway import forum_agent

    forum_profile.mkdir(parents=True)
    (forum_profile / "memories").mkdir()
    config = forum_profile / "config.yaml"
    config.write_text("terminal:\n  backend: docker\n")
    assert forum_agent.agent_problem() is None

    (forum_profile / "memories" / "USER.md").write_text("The owner lives at 1 Private Road.")
    assert "may still hold the gateway owner's memory" in forum_agent.agent_problem()
    assert _call("forum.agent.setup", {"folders": []})["result"]["removed"] == ["memories/USER.md"]
    assert forum_agent.agent_problem() is None

    settled = yaml.safe_load(config.read_text())
    settled["memory"] = {"provider": "honcho"}
    config.write_text(yaml.safe_dump(settled))
    assert "shares one model of the gateway's owner" in forum_agent.agent_problem()
    settled["forum"]["allow_shared_memory"] = True
    config.write_text(yaml.safe_dump(settled))
    assert forum_agent.agent_problem() is None
    # Setup takes the opt-in away again along with the provider.
    assert _call("forum.agent.setup", {"folders": []})["result"]["removed"] == ["memory.provider (honcho)"]
    assert "allow_shared_memory" not in yaml.safe_load(config.read_text())["forum"]


def test_a_folder_that_would_hand_over_the_owners_files_is_refused(hermes_home, forum_profile, tmp_path):
    from pathlib import Path

    file = tmp_path / "notes.txt"
    file.write_text("x")
    for bad in ("/", str(Path.home()), str(Path.home().parent), str(hermes_home), str(hermes_home / "artifacts"),
                str(hermes_home.parent), "relative/path", str(tmp_path / "missing"), str(file), ""):
        refused = _call("forum.agent.setup", {"folders": [{"path": bad}]})
        assert refused["error"]["code"] == 4002, bad
    assert not forum_profile.exists(), "a refused setup must not leave a half-made agent behind"
    assert _call("forum.agent.setup", {"profile": "default", "folders": []})["error"]["code"] == 4002


def test_a_channels_agent_is_the_owners_choice_and_never_the_owners_own_agent(
        hermes_home, events, forum_profile, monkeypatch):
    from tui_gateway import forum_members as members

    ada, _ = members.invite("Ada")
    channel = _general()
    assert channel["agent_profile"] == "forum"
    for profile in ("forum", "ops"):
        _call("forum.agent.setup", {"profile": profile, "folders": []})

    bind = {"channel_id": channel["id"], "agent_profile": "ops"}
    assert _call("forum.channel.update", bind, member=ada)["error"]["code"] == 4403
    assert _call("forum.channel.update", {**bind, "agent_profile": "default"})["error"]["code"] == 4002
    assert _call("forum.channel.update", {**bind, "agent_profile": "nope"})["error"]["code"] == 4002
    assert _call("forum.channel.update", bind)["result"]["channel"]["agent_profile"] == "ops"

    # The thread's session follows the channel: rebinding starts it over as the new agent.
    agent = _Agent(monkeypatch)
    root = _call("forum.message.post", {"channel_id": channel["id"], "body": "@portal status?"}, member=ada)
    agent.wait()
    assert "result" in _call("forum.channel.update", {"channel_id": channel["id"], "agent_profile": "forum"})
    _call("forum.message.post", {
        "channel_id": channel["id"], "thread_id": root["result"]["message"]["id"], "body": "@portal again?"})
    agent.wait()
    assert [created["profile"] for created in agent.created] == ["ops", "forum"]


def test_anyone_in_the_forum_reads_what_the_agent_did_in_a_thread_and_nothing_else(
        hermes_home, events, monkeypatch):
    import contextlib

    from tui_gateway import forum_agent, forum_members as members, server

    agent = _Agent(monkeypatch)
    ada, _ = members.invite("Ada")
    posted = _call("forum.message.post", {"channel_id": _general()["id"], "body": "@portal what broke?"})["result"]
    agent.wait()
    asked = []

    class _Store:
        def get_resume_conversations(self, session_id):
            asked.append(session_id)
            history = [
                {"role": "user", "content": "Grace: @portal what broke?", "timestamp": 10.0},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "t1", "function": {"name": "terminal", "arguments": '{"command": "git log -1"}'}}]},
                {"role": "tool", "tool_call_id": "t1", "content": "SECRET OUTPUT " * 50},
                {"role": "assistant", "content": "Deploy 41 failed on a migration."},
            ]
            return history, history

    @contextlib.contextmanager
    def profile_db(params):
        asked.append(params["profile"])
        yield _Store()

    monkeypatch.setattr(server, "_profile_db", profile_db)
    monkeypatch.setattr(server, "_profile_home", lambda profile: None)

    seen = _call("forum.thread.session", {"message_id": posted["reply"]["id"]}, member=ada)["result"]
    assert asked == ["forum", "stored0"] and seen["profile"] == "forum" and seen["session_id"] == "stored0"
    assert [row["role"] for row in seen["messages"]] == ["user", "tool", "assistant"]
    assert seen["messages"][1]["name"] == "terminal" and "SECRET OUTPUT" not in json.dumps(seen)
    assert seen["messages"][2]["text"] == "Deploy 41 failed on a migration."

    # A store that fails says so without repeating what failed: that text can name local paths.
    class _Broken:
        def get_resume_conversations(self, session_id):
            raise OSError("/Users/owner/.hermes/profiles/forum/state.db is locked")

    @contextlib.contextmanager
    def broken_db(params):
        yield _Broken()

    monkeypatch.setattr(server, "_profile_db", broken_db)
    failed = _call("forum.thread.session", {"message_id": posted["reply"]["id"]}, member=ada)["error"]
    assert failed == {"code": 4004, "message": "the session could not be read"}
    monkeypatch.setattr(server, "_profile_db", profile_db)

    # Not a person's message, and not a thread bound to the owner's own agent.
    assert _call("forum.thread.session", {"message_id": posted["message"]["id"]})["error"]["code"] == 4004
    assert _call("forum.thread.session", {"message_id": "m-nope"})["error"]["code"] == 4004
    monkeypatch.setattr(forum_agent, "is_launch_profile", lambda profile: True)
    assert _call("forum.thread.session", {"message_id": posted["reply"]["id"]}, member=ada)["error"]["code"] == 4403


# ── A member's socket ────────────────────────────────────────────────────


def _app() -> web.Application:
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter

    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": OWNER_KEY}))
    app = web.Application()
    app.router.add_get("/v1/ws", adapter._handle_ws)
    app.router.add_post("/v1/forum/login", adapter._handle_forum_login)
    return app


@pytest.mark.asyncio
async def test_signing_in_over_http_gives_a_token_that_opens_the_socket(hermes_home):
    from tui_gateway import forum_members as members

    ada = members.create_account("ada", "Ada", "correct horse")
    async with TestClient(TestServer(_app())) as cli:
        wrong = await cli.post("/v1/forum/login", json={"username": "ada", "password": "wrong horse"})
        unknown = await cli.post("/v1/forum/login", json={"username": "nobody", "password": "correct horse"})
        assert wrong.status == unknown.status == 401
        assert await wrong.json() == await unknown.json(), "a wrong username reads the same as a wrong password"
        assert (await cli.post("/v1/forum/login", json={"username": "ada"})).status == 400
        assert (await cli.post("/v1/forum/login", data="not json")).status == 400

        signed_in = await cli.post("/v1/forum/login", json={"username": "Ada", "password": "correct horse"})
        body = await signed_in.json()
        assert signed_in.status == 200 and body["member"] == ada
        assert "password" not in json.dumps(body) and "sha256" not in json.dumps(body)

        ws = await _open(cli, body["token"])
        assert (await _rpc(ws, "forum.whoami"))["result"]["me"] == ada
        assert (await _rpc(ws, "session.list"))["error"]["code"] == 4403
        await ws.close()


@pytest.mark.asyncio
async def test_too_many_wrong_passwords_are_refused_even_with_the_right_one(hermes_home):
    from tui_gateway import forum_members as members

    members.create_account("ada", "Ada", "correct horse")
    async with TestClient(TestServer(_app())) as cli:
        for _ in range(members.MAX_FAILURES):
            assert (await cli.post("/v1/forum/login", json={"username": "ada", "password": "wrong"})).status == 401
        locked = await cli.post("/v1/forum/login", json={"username": "ada", "password": "correct horse"})
        assert locked.status == 429 and (await locked.json())["error"]["retry_after"] > 0


async def _recv(ws, timeout: float = 5.0) -> dict:
    msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
    assert msg.type.name == "TEXT", msg
    return json.loads(msg.data)


async def _open(cli, key):
    ws = await cli.ws_connect(f"/v1/ws?api_key={key}")
    assert (await _recv(ws))["params"]["type"] == "gateway.ready"
    return ws


async def _rpc(ws, method, params=None, rid=1):
    await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}))
    while True:
        frame = await _recv(ws)
        if frame.get("id") == rid:
            return frame


@pytest.mark.asyncio
async def test_a_member_token_opens_the_socket_and_reaches_only_the_forum(hermes_home):
    from tui_gateway import forum_members as members

    ada, token = members.invite("Ada")
    async with TestClient(TestServer(_app())) as cli:
        refused = await cli.get("/v1/ws?api_key=hfm_not-a-token")
        assert refused.status == 401

        ws = await _open(cli, token)
        assert (await _rpc(ws, "forum.whoami"))["result"]["me"] == ada
        assert "forum" in (await _rpc(ws, "gateway.capabilities"))["result"]["capability_names"]
        for method in ("session.list", "artifact.delete", "files.browse", "prompt.submit"):
            refused = await _rpc(ws, method)
            assert refused["error"] == {"code": 4403, "message": "this connection is limited to the forum"}
        await ws.close()


@pytest.mark.asyncio
async def test_a_member_hears_the_forum_and_nothing_else_the_gateway_broadcasts(hermes_home):
    from tui_gateway import forum_members as members, server

    _, token = members.invite("Ada")
    async with TestClient(TestServer(_app())) as cli:
        member = await _open(cli, token)
        owner = await _open(cli, OWNER_KEY)
        channel = (await _rpc(owner, "forum.channel.list"))["result"]["channels"][0]

        await asyncio.to_thread(server._broadcast_global_event, "architecture.changed", {
            "service": "svc", "revision": "r1", "source": "local", "reason": "snapshot"})
        await _rpc(owner, "forum.message.post", {"channel_id": channel["id"], "body": "hello all"})

        frame = await _recv(member)
        assert frame["params"]["type"] == "forum.message.posted"
        assert frame["params"]["payload"]["message"]["body"] == "hello all"
        await member.close()
        await owner.close()


@pytest.mark.asyncio
async def test_an_admin_token_has_the_owners_reach_under_their_own_name(hermes_home):
    from tui_gateway import forum_members as members

    grace, token = members.invite("Grace", "admin")
    async with TestClient(TestServer(_app())) as cli:
        ws = await _open(cli, token)
        assert (await _rpc(ws, "forum.whoami"))["result"]["me"] == grace
        assert "error" not in await _rpc(ws, "artifact.list")
        await ws.close()


@pytest.mark.asyncio
async def test_a_revoked_member_is_cut_off_on_the_socket_they_already_have(hermes_home):
    from tui_gateway import forum_members as members

    ada, token = members.invite("Ada")
    async with TestClient(TestServer(_app())) as cli:
        ws = await _open(cli, token)
        assert "result" in await _rpc(ws, "forum.whoami")
        members.revoke(ada["id"])
        await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "forum.whoami", "params": {}}))
        closed = await asyncio.wait_for(ws.receive(), timeout=5)
        assert closed.type.name in ("CLOSE", "CLOSING", "CLOSED")

        again = await cli.get(f"/v1/ws?api_key={token}")
        assert again.status == 401


# ── A channel's context ──────────────────────────────────────────────────


def test_anyone_in_the_forum_edits_a_channels_brief_and_omitted_fields_stay(hermes_home, events):
    from tui_gateway import forum_members as members

    ada, _ = members.invite("Ada")
    channel = _general()
    assert channel["context"] == ""

    updated = _call("forum.channel.update", {
        "channel_id": channel["id"], "context": "Deploys run from ~/infra.\nStaging first."}, member=ada)
    assert updated["result"]["channel"]["context"] == "Deploys run from ~/infra.\nStaging first."
    topic = _call("forum.channel.update", {"channel_id": channel["id"], "topic": "ops"})["result"]["channel"]
    assert topic["topic"] == "ops" and topic["context"].startswith("Deploys run")
    cleared = _call("forum.channel.update", {"channel_id": channel["id"], "context": ""})["result"]["channel"]
    assert cleared["context"] == "" and cleared["topic"] == "ops"

    assert _call("forum.channel.update", {"channel_id": "c-nope", "context": "x"})["error"]["code"] == 4004
    assert _call("forum.channel.update", {"channel_id": channel["id"], "context": "x" * 6001})["error"]["code"] == 4002
    assert [(name, payload["change"]) for name, payload in events] == [("forum.channel.changed", "updated")] * 3


def test_a_new_session_starts_with_the_channels_brief_and_what_was_said_in_other_threads(
        hermes_home, events, monkeypatch):
    from tui_gateway import forum_members as members

    agent = _Agent(monkeypatch)
    ada, _ = members.invite("Ada")
    channel = _general()
    _call("forum.channel.update", {"channel_id": channel["id"], "context": "Deploys run from ~/infra."})

    first = _call("forum.message.post", {"channel_id": channel["id"], "body": "@portal what broke?"}, member=ada)
    agent.wait()
    _call("forum.message.post", {
        "channel_id": channel["id"], "thread_id": first["result"]["message"]["id"], "body": "thanks"}, member=ada)

    # Another top-level mention is another session. The channel is all it knows.
    _call("forum.message.post", {"channel_id": channel["id"], "body": "@portal so is it safe to redeploy?"})
    agent.wait()

    assert len(agent.created) == 2
    sid, prompt = agent.prompts[1]
    assert sid == "live1"
    assert "want you to know about it:\nDeploys run from ~/infra." in prompt
    assert ("Ada: @portal what broke?\n"
            "  Portal: Deploy 41 failed on a migration.\n"
            "  Ada: thanks") in prompt
    assert prompt.endswith("@portal so is it safe to redeploy?")

    # The first session was told the brief too, and had no conversation to be shown.
    assert "Deploys run from ~/infra." in agent.prompts[0][1]
    assert "recent conversation" not in agent.prompts[0][1]


def test_what_a_new_session_is_shown_is_bounded_and_leaves_out_unfinished_replies(hermes_home):
    from tui_gateway import forum_agent, forum_store as store

    channel = _general()
    ada = {"id": "u-1", "name": "Ada"}
    for i in range(45):
        store.post_message(channel["id"], f"note {i}", author=ada)
    store.post_message(channel["id"], "x" * 2000, author=ada)
    store.post_message(channel["id"], "", author=forum_agent.AGENT, kind="agent", status="working")
    store.post_message(channel["id"], "it broke", author=forum_agent.AGENT, kind="agent", status="failed")
    asked = store.post_message(channel["id"], "@portal summarise", author=ada)

    shown = store.context_before(asked)
    assert len(shown) == store.CONTEXT_MESSAGES
    assert shown[0]["body"] == "note 6" and all(m["author"]["kind"] == "user" for m in shown)
    assert len(shown[-1]["body"]) == store.CONTEXT_MESSAGE_CHARS and shown[-1]["body"].endswith("…")
    # Cutting what the agent is shown does not touch what is stored.
    assert len(store.list_messages(channel["id"], limit=4)[0]["body"]) == 2000


def test_prompt_submit_tells_the_forum_when_the_turn_thread_ends_without_an_outcome(hermes_home, monkeypatch):
    """The real handler: the turn body is replaced by one that returns without
    reporting, as it does when the agent fails to build."""
    from tui_gateway import server

    monkeypatch.setattr(server, "_restart_completed_failed_agent_build", lambda *a, **k: True)
    created = server._methods["session.create"]("t-1", {"close_on_disconnect": False})["result"]
    session = server._sessions[created["session_id"]]
    session["agent_error"] = "model credentials are missing"
    heard, done = [], threading.Event()

    def callback(result):
        heard.append(result)
        done.set()

    monkeypatch.setattr(server, "_run_after_agent_ready", lambda *a, **k: False)
    started = server._methods["prompt.submit"]("t-2", {
        "session_id": created["session_id"], "text": "hello", "_forum_terminal_callback": callback})
    assert started["result"]["status"] == "streaming"
    assert done.wait(5)
    assert heard == [{"status": "failed", "text": "", "error": "model credentials are missing", "fallback": True}]

    # A turn that WAS started runs on its own thread and reports for itself. The
    # submit thread ending is not its end: saying so would fail a reply on its way.
    heard.clear()
    done.clear()
    session["running"] = False
    ended = threading.Event()

    def started_turn(*a, **k):
        ended.set()
        return True

    monkeypatch.setattr(server, "_run_after_agent_ready", started_turn)
    server._methods["prompt.submit"]("t-2b", {
        "session_id": created["session_id"], "text": "hello", "_forum_terminal_callback": callback})
    assert ended.wait(5)
    session["_run_thread"].join(5)
    assert heard == []

    # A client cannot set the callback: only a callable is accepted, and JSON carries none.
    session["running"] = False
    refused = server._methods["prompt.submit"]("t-3", {
        "session_id": created["session_id"], "text": "hello", "_forum_terminal_callback": "x"})
    assert refused["error"]["code"] == 4124
    server._sessions.pop(created["session_id"], None)


# ── What the owner has shared ────────────────────────────────────────────


def test_an_artifact_is_shared_by_its_folder_unless_it_says_otherwise(hermes_home):
    from tui_gateway import artifact_store as store

    store.set_artifact("q3", "markdown", "# Q3", category="Reports")
    store.set_artifact("taxes", "markdown", "# Taxes", category="Finance")
    store.set_artifact("loose", "markdown", "# Loose")
    assert not any(store.is_shared(store.get_artifact(i)) for i in ("q3", "taxes", "loose"))

    assert store.set_folder_shared("reports", True) == ["reports"]
    assert store.is_shared(store.get_artifact("q3")) and not store.is_shared(store.get_artifact("taxes"))

    # The artifact's own mark wins over its folder, either way.
    store.set_shared("q3", False)
    store.set_shared("taxes", True)
    store.set_shared("loose", True)
    assert [store.is_shared(store.get_artifact(i)) for i in ("q3", "taxes", "loose")] == [False, True, True]
    store.set_shared("q3", None)
    assert store.is_shared(store.get_artifact("q3"))

    # Sharing is metadata: no revision, and an edit does not undo it.
    before = store.get_artifact("taxes")["rev"]
    assert len(store.list_revisions("taxes")) == 1
    store.set_artifact("taxes", "markdown", "# Taxes 2")
    assert store.get_artifact("taxes")["rev"] == before + 1 and store.is_shared(store.get_artifact("taxes"))

    assert store.set_folder_shared("Reports", False) == []
    assert not store.is_shared(store.get_artifact("q3"))
    assert store.set_shared("missing", True) is None
    with pytest.raises(ValueError):
        store.set_folder_shared("", True)


def test_a_members_call_is_let_through_only_for_what_is_shared(hermes_home):
    from tui_gateway import artifact_store as store, sharing

    ada = {"id": "u-1", "username": "ada", "name": "Ada", "role": "member"}
    store.set_artifact("q3", "markdown", "# Q3", category="Reports")
    store.set_artifact("taxes", "markdown", "# Taxes", category="Finance")
    store.set_folder_shared("Reports", True)

    def check(method, **params):
        return sharing.check_member_request(method, params, ada), params

    assert check("artifact.list") == (None, {})
    assert check("artifact.get", id="q3")[0] is None
    # Private and missing read the same: a member cannot tell which.
    assert check("artifact.get", id="taxes")[0] == check("artifact.get", id="nope")[0] == {
        "code": 4004, "message": "artifact not found"}
    for method, key in (("artifact.revisions", "id"), ("artifact.comment.list", "artifact_id")):
        assert check(method, **{key: "taxes"})[0]["code"] == 4004
        assert check(method, **{key: "q3"})[0] is None

    # An edit is attributed to the member, whatever the client claimed.
    problem, sent = check("artifact.set", id="q3", kind="markdown", content="# Q3!", updated_by="agent")
    assert problem is None and sent["updated_by"] == "member:ada"
    assert check("artifact.set", id="taxes", kind="markdown", content="x")[0]["code"] == 4004
    # Not what wires a page to gateway-side handlers, and not where it is filed.
    assert check("artifact.set", id="q3", kind="html", content="x", actions=[{"type": "intent"}])[0]["code"] == 4403
    assert check("artifact.set", id="q3", kind="html", content="x", queries=[])[0]["code"] == 4403
    assert check("artifact.set", id="q3", kind="markdown", content="x", category="Finance")[0]["code"] == 4403
    assert check("artifact.set", id="q3", kind="markdown", content="x", category="reports")[0] is None
    # A new one has to land somewhere shared.
    assert check("artifact.set", id="new", kind="markdown", content="x")[0]["code"] == 4403
    assert check("artifact.set", id="new", kind="markdown", content="x", category="Finance")[0]["code"] == 4403
    assert check("artifact.set", id="new", kind="markdown", content="x", category="Reports")[0] is None

    problem, sent = check("artifact.comment.add", artifact_id="q3", body="hm", author="owner")
    assert problem is None and sent["author"] == "member:ada"
    assert check("artifact.comment.resolve", artifact_id="q3", comment_id="c", resolved_by="agent")[1]["resolved_by"] == "member:ada"

    assert check("artifact.delete", id="q3")[0]["code"] == 4403
    assert sharing.check_member_request("artifact.get", None, ada)["code"] == 4004

    def changed(**payload):
        return sharing.member_may_receive_event("artifact.changed", payload)

    assert changed(id="q3") and not changed(id="taxes") and not changed(id="q3", deleted=True)
    assert sharing.member_may_receive_event("artifact.comment.changed", {"artifact_id": "q3"})
    assert not sharing.member_may_receive_event("artifact.comment.changed", {"artifact_id": "taxes"})
    assert not sharing.member_may_receive_event("artifact.query.changed", {"artifact_id": "q3"})


@pytest.mark.asyncio
async def test_a_member_sees_and_edits_shared_artifacts_and_cannot_tell_the_private_ones_exist(hermes_home):
    from tui_gateway import artifact_store as store, forum_members as members

    members.create_account("ada", "Ada", "correct horse")
    store.set_artifact("q3", "markdown", "# Q3", title="Q3", category="Reports")
    store.set_artifact("taxes", "markdown", "# My taxes", title="Taxes", category="Finance")
    token = members.login("ada", "correct horse")[1]

    async with TestClient(TestServer(_app())) as cli:
        member = await _open(cli, token)
        owner = await _open(cli, OWNER_KEY)

        assert (await _rpc(member, "artifact.list"))["result"] == {"artifacts": [], "shared_folders": []}
        assert (await _rpc(member, "artifact.get", {"id": "q3"}))["error"]["code"] == 4004

        # Only the owner changes what is shared.
        assert (await _rpc(member, "artifact.share_folder", {"category": "Finance"}))["error"]["code"] == 4403
        assert (await _rpc(member, "artifact.share", {"id": "taxes", "shared": True}))["error"]["code"] == 4403
        assert (await _rpc(owner, "artifact.share_folder", {"category": "Reports"}))["result"] == {
            "shared_folders": ["Reports"]}

        listed = (await _rpc(member, "artifact.list"))["result"]
        assert [a["id"] for a in listed["artifacts"]] == ["q3"] and listed["artifacts"][0]["shared"] is True
        assert "taxes" not in json.dumps(listed) and "Finance" not in json.dumps(listed)
        assert (await _rpc(member, "artifact.get", {"id": "q3"}))["result"]["artifact"]["content"] == "# Q3"
        assert (await _rpc(member, "artifact.get", {"id": "taxes"}))["error"] == {
            "code": 4004, "message": "artifact not found"}
        # The owner still sees everything, with what is shared marked.
        everything = (await _rpc(owner, "artifact.list"))["result"]["artifacts"]
        assert {a["id"]: a["shared"] for a in everything} == {"q3": True, "taxes": False}

        edited = await _rpc(member, "artifact.set", {
            "id": "q3", "kind": "markdown", "content": "# Q3, corrected", "updated_by": "agent"})
        assert edited["result"]["artifact"]["updated_by"] == "member:ada"
        assert store.get_artifact("q3")["content"] == "# Q3, corrected"
        assert (await _rpc(member, "artifact.set", {
            "id": "taxes", "kind": "markdown", "content": "gone"}))["error"]["code"] == 4004
        assert store.get_artifact("taxes")["content"] == "# My taxes"
        for method, params in (
            ("artifact.delete", {"id": "q3"}), ("artifact.categorize", {"id": "q3", "category": "Finance"}),
            ("artifact.action.invoke", {"artifact_id": "q3"}), ("artifact.query.invoke", {"artifact_id": "q3"}),
        ):
            assert (await _rpc(member, method, params))["error"]["code"] == 4403, method

        # Sharing one private artifact reaches the member's socket; an edit to a private one does not.
        await _rpc(owner, "artifact.set", {"id": "taxes", "kind": "markdown", "content": "# My taxes 2"})
        await _rpc(owner, "artifact.share", {"id": "taxes", "shared": True})
        frame = await _recv(member)
        assert frame["params"]["type"] == "artifact.changed"
        assert frame["params"]["payload"]["id"] == "taxes" and frame["params"]["payload"]["shared"] is True
        await member.close()
        await owner.close()
