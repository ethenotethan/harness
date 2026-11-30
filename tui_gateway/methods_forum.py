"""``forum.*`` — channels several people on one gateway chat in, and where a
message that mentions ``@portal`` is answered by an agent session.

Who the caller is comes from the socket, never from params: the member a
connection authenticated as (``forum_members.caller``), or the owner. Messages
live in ``forum_store``, the people in ``forum_members``, the agent's side in
``forum_agent``. Every change is broadcast to every connected client; a
member's connection is sent nothing else. Contract:
website/docs/developer-guide/api/forum.md.
"""
from __future__ import annotations

from .method_ctx import HandlerRegistry

_registry = HandlerRegistry()
method = _registry.method

# No module-level helpers below: ``HandlerRegistry.install`` rebinds each handler's
# globals to the server module, so anything a body needs must be imported inside
# it or be a server global (``_ok``, ``_err``, ``current_transport``).


@method("forum.whoami")
def _(rid, params: dict) -> dict:
    """Who this connection is in the forum, and how the agent is addressed."""
    from tui_gateway import forum_agent, forum_members

    return _ok(rid, {
        "me": forum_members.caller(current_transport()),
        # ``problem`` is why a mention would be refused right now (the agent's
        # profile is missing or its terminal is not sandboxed); absent when it would run.
        "agent": {**forum_agent.AGENT, "mention": forum_agent.MENTION},
    })


@method("forum.member.list")
def _(rid, params: dict) -> dict:
    from tui_gateway import forum_members

    return _ok(rid, {"members": forum_members.list_members()})


@method("forum.member.invite")
def _(rid, params: dict) -> dict:
    """Add a person and return the token they connect with. It is shown here
    once and cannot be read back."""
    from tui_gateway import forum_members

    if not forum_members.is_manager(forum_members.caller(current_transport())):
        return _err(rid, 4403, "only the owner or an admin can invite members")
    try:
        member, token = forum_members.invite(params.get("name"), params.get("role") or "member")
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    _broadcast_global_event("forum.member.changed", {"member_id": member["id"], "change": "invited"})
    return _ok(rid, {"member": member, "token": token})


@method("forum.member.create")
def _(rid, params: dict) -> dict:
    """Add a person who signs in with a username and a password. The person
    who runs the gateway makes their own ``admin`` account this way."""
    from tui_gateway import forum_members

    if not forum_members.is_manager(forum_members.caller(current_transport())):
        return _err(rid, 4403, "only the owner or an admin can create accounts")
    try:
        member = forum_members.create_account(
            params.get("username"), params.get("name"), params.get("password"), params.get("role") or "member")
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    _broadcast_global_event("forum.member.changed", {"member_id": member["id"], "change": "invited"})
    return _ok(rid, {"member": member})


@method("forum.member.set_password")
def _(rid, params: dict) -> dict:
    """Change a password. Your own needs the current one and keeps this device
    signed in (pass its ``token``); an owner or admin resets anyone's, which
    signs that person out everywhere."""
    from tui_gateway import forum_members

    me = forum_members.caller(current_transport())
    member_id = params.get("member_id") or me["id"]
    own = member_id == me["id"]
    if not own and not forum_members.is_manager(me):
        return _err(rid, 4403, "only the owner or an admin can reset someone else's password")
    if own and not forum_members.password_is(member_id, params.get("current_password")):
        return _err(rid, 4403, "the current password is wrong")
    try:
        member = forum_members.set_password(
            member_id, params.get("password"), keep_token=params.get("token") if own else None)
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    if member is None:
        return _err(rid, 4004, f"no account with a password: {member_id!r}")
    return _ok(rid, {"member": member})


@method("forum.logout")
def _(rid, params: dict) -> dict:
    """Sign this device out: the token it names stops working. Only the
    caller's own token is accepted."""
    from tui_gateway import forum_members

    me = forum_members.caller(current_transport())
    return _ok(rid, {"signed_out": forum_members.logout(me["id"], params.get("token"))})


@method("forum.member.rename")
def _(rid, params: dict) -> dict:
    """Change a display name: anyone their own, a manager anyone's."""
    from tui_gateway import forum_members

    me = forum_members.caller(current_transport())
    member_id = params.get("member_id") or me["id"]
    if member_id != me["id"] and not forum_members.is_manager(me):
        return _err(rid, 4403, "only the owner or an admin can rename someone else")
    try:
        member = forum_members.rename(member_id, params.get("name"))
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    if member is None:
        return _err(rid, 4004, f"member not found: {member_id!r}")
    _broadcast_global_event("forum.member.changed", {"member_id": member["id"], "change": "renamed"})
    return _ok(rid, {"member": member})


@method("forum.member.revoke")
def _(rid, params: dict) -> dict:
    """Stop a member's token working. Their open connection is refused on its
    next request; what they wrote stays."""
    from tui_gateway import forum_members

    if not forum_members.is_manager(forum_members.caller(current_transport())):
        return _err(rid, 4403, "only the owner or an admin can revoke members")
    member_id = params.get("member_id") or ""
    if not forum_members.revoke(member_id):
        return _err(rid, 4004, f"member not found: {member_id!r}")
    _broadcast_global_event("forum.member.changed", {"member_id": member_id, "change": "revoked"})
    return _ok(rid, {"revoked": member_id})


@method("forum.channel.list")
def _(rid, params: dict) -> dict:
    from tui_gateway import forum_store

    return _ok(rid, {"channels": forum_store.list_channels(bool(params.get("include_archived")))})


@method("forum.channel.create")
def _(rid, params: dict) -> dict:
    from tui_gateway import forum_members, forum_store

    me = forum_members.caller(current_transport())
    try:
        channel = forum_store.create_channel(params.get("name"), params.get("topic") or "", created_by=me["id"])
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    _broadcast_global_event("forum.channel.changed", {"channel": channel, "change": "created"})
    return _ok(rid, {"channel": channel})


@method("forum.channel.update")
def _(rid, params: dict) -> dict:
    """Change a channel's topic or its context, the brief every session the
    agent starts in the channel is given. Anyone in the forum may: whoever can
    mention the agent can already tell it the same thing."""
    from tui_gateway import forum_store

    channel_id = params.get("channel_id") or ""
    agent_profile = params.get("agent_profile")
    if agent_profile is not None:
        # Which agent answers in a channel is what the channel can reach. The owner's call.
        from hermes_cli import profiles
        from tui_gateway import forum_agent, forum_members

        if not forum_members.is_manager(forum_members.caller(current_transport())):
            return _err(rid, 4403, "only the owner or an admin can choose a channel's agent")
        if forum_agent.is_launch_profile(agent_profile):
            return _err(rid, 4002, "a channel cannot be bound to this gateway's own agent")
        if not profiles.profile_exists(agent_profile):
            return _err(rid, 4002, f"no profile named {agent_profile!r}; set it up as a forum agent first")
    try:
        channel = forum_store.update_channel(
            channel_id, topic=params.get("topic"), context=params.get("context"), agent_profile=agent_profile)
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    if channel is None:
        return _err(rid, 4004, f"channel not found: {channel_id!r}")
    _broadcast_global_event("forum.channel.changed", {"channel": channel, "change": "updated"})
    return _ok(rid, {"channel": channel})


@method("forum.agent.status")
def _(rid, params: dict) -> dict:
    """Whether a profile may answer in the forum, and why not when it may not."""
    from tui_gateway import forum_agent

    profile = params.get("profile") or forum_agent.PROFILE
    problem = forum_agent.agent_problem(profile)
    return _ok(rid, {"profile": profile, "ready": problem is None, **({"problem": problem} if problem else {})})


@method("forum.agent.setup")
def _(rid, params: dict) -> dict:
    """Make a profile a forum agent: a clone of the owner's agent, sandboxed to
    the folders given. Owner or admin only. See ``forum_agent.setup_agent``."""
    from tui_gateway import forum_agent, forum_members

    if not forum_members.is_manager(forum_members.caller(current_transport())):
        return _err(rid, 4403, "only the owner or an admin can set up a forum agent")
    try:
        return _ok(rid, forum_agent.setup_agent(
            params.get("profile") or forum_agent.PROFILE, params.get("folders") or []))
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    except Exception as exc:
        logger.exception("forum.agent.setup failed")
        return _err(rid, 5000, str(exc))


@method("forum.channel.archive")
def _(rid, params: dict) -> dict:
    """Hide a channel and close it to new messages. History is kept."""
    from tui_gateway import forum_members, forum_store

    if not forum_members.is_manager(forum_members.caller(current_transport())):
        return _err(rid, 4403, "only the owner or an admin can archive a channel")
    channel_id = params.get("channel_id") or ""
    channel = forum_store.archive_channel(channel_id)
    if channel is None:
        return _err(rid, 4004, f"channel not found: {channel_id!r}")
    _broadcast_global_event("forum.channel.changed", {"channel": channel, "change": "archived"})
    return _ok(rid, {"channel": channel})


@method("forum.message.list")
def _(rid, params: dict) -> dict:
    """A page of a channel, oldest first: the newest messages, or the ones
    before ``before_seq``. ``has_more`` says older ones remain."""
    from tui_gateway import forum_store

    channel_id = params.get("channel_id") or ""
    if forum_store.get_channel(channel_id) is None:
        return _err(rid, 4004, f"channel not found: {channel_id!r}")
    limit = params.get("limit")
    limit = max(1, min(limit, forum_store.MAX_PAGE)) if isinstance(limit, int) and not isinstance(limit, bool) else 50
    # One extra row is read to learn whether anything older exists.
    messages = forum_store.list_messages(channel_id, before_seq=params.get("before_seq"), limit=limit + 1)
    has_more = len(messages) > limit
    return _ok(rid, {"messages": messages[1:] if has_more else messages, "has_more": has_more})


@method("forum.message.post")
def _(rid, params: dict) -> dict:
    """Post as the caller. A message that mentions the agent also gets a reply
    from it in the same thread: ``reply`` is its placeholder, ``working`` until
    ``forum.message.updated`` brings the text."""
    import threading

    from tui_gateway import forum_agent, forum_members, forum_store

    me = forum_members.caller(current_transport())
    channel_id = params.get("channel_id") or ""
    try:
        message = forum_store.post_message(
            channel_id, params.get("body"), author=me, thread_id=params.get("thread_id") or None)
    except LookupError as exc:
        return _err(rid, 4004, str(exc))
    except ValueError as exc:
        return _err(rid, 4002, str(exc))
    _broadcast_global_event("forum.message.posted", {"channel_id": channel_id, "message": message})
    result = {"message": message}
    if forum_agent.mentions_agent(message["body"]):
        root_id = message.get("thread_id") or message["id"]
        claimed = forum_agent.claim(root_id)
        placeholder = forum_store.post_message(
            channel_id,
            "" if claimed else "Portal is still answering earlier in this thread. Mention it again when it has.",
            author=forum_agent.AGENT, thread_id=root_id, kind="agent",
            status="working" if claimed else "failed")
        _broadcast_global_event("forum.message.posted", {"channel_id": channel_id, "message": placeholder})
        result["reply"] = placeholder
        if claimed:
            import contextvars
            import sys

            # The caller's context carries which home the forum lives in; the thread
            # unbinds the caller's socket itself (forum_agent.answer).
            threading.Thread(
                target=contextvars.copy_context().run, name="forum-mention", daemon=True,
                args=(forum_agent.answer, sys.modules["tui_gateway.server"]),
                kwargs={"channel": forum_store.get_channel(channel_id), "message": message,
                        "placeholder": placeholder},
            ).start()
    return _ok(rid, result)


@method("forum.thread.session")
def _(rid, params: dict) -> dict:
    """What the agent did to write one of its replies: the transcript of the
    session behind that thread, read-only. It is the channel agent's session,
    in the channel agent's profile, so anyone in the forum may read it; the
    owner's own sessions are not reachable from here. Tool calls are shown by
    name and a short preview, never with their output."""
    from tui_gateway import forum_agent, forum_store

    message = forum_store.get_message(params.get("message_id"))
    if message is None or message["author"]["kind"] != "agent" or not message.get("session_id"):
        return _err(rid, 4004, "that message has no agent session")
    root_id = message.get("thread_id") or message["id"]
    channel = forum_store.get_channel(message["channel_id"]) or {}
    profile = forum_store.thread_profile(root_id) or channel.get("agent_profile") or forum_agent.PROFILE
    if forum_agent.is_launch_profile(profile):
        return _err(rid, 4403, "that session is not a forum agent's")
    try:
        with _profile_db({"profile": profile}) as db:
            if db is None:
                return _err(rid, 5008, "the agent's session store is unavailable")
            _, history = db.get_resume_conversations(message["session_id"])
        rows = _history_to_messages(history, profile_home=_profile_home(profile), image_urls=False)
    except Exception:
        # The reason stays in the log: an exception's text can name paths on this machine,
        # and a member has no business with those.
        logger.exception("forum.thread.session failed")
        return _err(rid, 4004, "the session could not be read")
    shown = []
    for row in rows[-forum_store.MAX_PAGE:]:
        if row.get("role") == "tool":
            shown.append({"role": "tool", "name": str(row.get("name") or "tool"),
                          "context": str(row.get("context") or "")[:200]})
        elif row.get("role") in ("user", "assistant") and str(row.get("text") or "").strip():
            text = str(row["text"])
            shown.append({
                "role": row["role"],
                "text": text if len(text) <= forum_store.MAX_BODY_CHARS else text[: forum_store.MAX_BODY_CHARS - 1] + "…",
                **({"timestamp": row["timestamp"]} if row.get("timestamp") else {})})
    return _ok(rid, {"session_id": message["session_id"], "profile": profile, "messages": shown})


def register(server) -> None:
    _registry.install(server)
