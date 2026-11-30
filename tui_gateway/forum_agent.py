"""
The agent as a participant in the forum.

A message that mentions ``@portal`` is answered by an ordinary session on this
gateway, the kind the owner opens from a client: it has a title, shows in the
session list and can be resumed there. The forum only needs two things from
it, the turn to start and the text it ends with, and gets both by calling the
installed ``session.*`` / ``prompt.submit`` handlers in-process.

The channel is the agent's memory across sessions. A new session is given the
channel's brief and its recent conversation, earlier answers included
(``build_prompt``), so a thread does not start from nothing.

One session answers one thread. The first mention under a top-level message
creates the session and records it (``forum_store.set_thread_session``); later
mentions in that thread continue it, so the agent remembers what it said. A
mention while the thread's turn is still running is refused rather than queued.

The agent in the forum is not the owner's agent. Every forum session runs as
the ``forum`` profile, which has its own memory, sessions, artifacts and keys,
so a member cannot have it read out what the owner keeps in theirs. A profile
has to be made to forget the owner, though: a clone copies the owner's memory
files, and an external memory provider keeps one model of the owner for every
profile on the gateway. Nor does a profile confine the terminal: on the ``local`` backend the agent's
shell is the owner's account and reads the owner's files. So a mention is
refused (``agent_problem``) until the ``forum`` profile exists and its terminal
runs somewhere else, unless the owner writes ``forum.allow_unsandboxed_agent:
true`` into that profile's config. Nothing falls back to the launch profile.
"""

import itertools
import logging
import re
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

AGENT = {"id": "portal", "name": "Portal"}
# The profile a channel's sessions run as unless the owner binds it to another.
PROFILE = "forum"
# The built-in memory a profile clone copies from its source: what the agent has noted, and
# what it knows about its user.
MEMORY_FILES = ("memories/MEMORY.md", "memories/USER.md")
MENTION = "@portal"
# Not part of an address or another handle: "a@portal.dev" and "@portalfan" are not mentions.
_MENTION_RE = re.compile(r"(?<![\w@.])@portal(?![\w-])", re.IGNORECASE)

_state_lock = threading.Lock()
_busy: set[str] = set()          # thread roots with a turn in flight
_runtime: dict[str, str] = {}    # stored session id -> its live session id in this process
_ids = itertools.count(1)


class ForumAgentError(RuntimeError):
    pass


def is_launch_profile(profile: str) -> bool:
    """True when *profile* is the gateway's own: the owner's agent, with the
    owner's memory, artifacts and keys. No channel may be bound to it."""
    from hermes_cli import profiles
    from hermes_constants import get_hermes_home

    try:
        return profiles.get_profile_dir(profile).resolve() == get_hermes_home().resolve()
    except (ValueError, OSError):
        return False


def agent_problem(profile: str = PROFILE) -> str | None:
    """Why a channel's agent may not run, in words for the channel, or None
    when it may. Read on every mention: the owner fixes it without a restart."""
    from hermes_cli import profiles

    if is_launch_profile(profile):
        return "This channel is bound to the gateway owner's own agent, which the forum never runs."
    if not profiles.profile_exists(profile):
        return (
            "This channel's agent is not set up yet. Whoever runs this gateway creates it with "
            f"`hermes profile create {profile}`. Requests from the forum never run as the owner's own agent.")
    try:
        import hermes_yaml as yaml

        config_file = profiles.get_profile_dir(profile) / "config.yaml"
        config = yaml.safe_load(config_file.read_text(encoding="utf-8")) if config_file.is_file() else {}
    except Exception:
        logger.warning("forum profile config could not be read", exc_info=True)
        return "This channel's agent's configuration could not be read, so it was not started."
    config = config if isinstance(config, dict) else {}
    terminal = config.get("terminal") if isinstance(config.get("terminal"), dict) else {}
    backend = str(terminal.get("backend") or "local").strip().lower()
    # TERMINAL_BACKEND in the profile's .env overrides its config.yaml.
    env_file = profiles.get_profile_dir(profile) / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() == "TERMINAL_BACKEND" and value.strip():
                backend = value.strip().strip("\"'").lower()
    forum = config.get("forum") if isinstance(config.get("forum"), dict) else {}
    # What the owner's agent remembers about the owner must not come along. A clone copies the
    # built-in memory files, and an external provider (Honcho and the like) keeps one user
    # model per gateway that every profile shares: either one puts the owner's memory in this
    # agent's prompt, where anyone in the channel can ask for it.
    home = profiles.get_profile_dir(profile)
    if forum.get("memory_cleared") is not True and any((home / name).is_file() for name in MEMORY_FILES):
        return (
            "This channel's agent may still hold the gateway owner's memory, copied when it was made. "
            "The owner runs the forum agent setup again, which clears it.")
    memory = config.get("memory") if isinstance(config.get("memory"), dict) else {}
    if str(memory.get("provider") or "").strip() and forum.get("allow_shared_memory") is not True:
        return (
            f"This channel's agent uses the memory provider `{memory.get('provider')}`, which shares one "
            "model of the gateway's owner across every agent on it. The owner runs the forum agent setup "
            f"again, which turns it off, or accepts that with `forum.allow_shared_memory: true` in the "
            f"`{profile}` profile's config.yaml.")
    if backend == "local" and forum.get("allow_unsandboxed_agent") is not True:
        return (
            "This channel's agent is not sandboxed: its terminal would run as the gateway owner's account and "
            f"could read the owner's files. In the `{profile}` profile's config.yaml, the owner sets "
            "`terminal.backend` to a container backend such as `docker`, or accepts the risk with "
            "`forum.allow_unsandboxed_agent: true`.")
    return None


def _folder_mounts(folders) -> list[str]:
    """Docker volume specs for the folders the owner shares with an agent, each
    mounted under /workspace by its own name, read-only unless ``write``."""
    from hermes_constants import get_hermes_home

    if not isinstance(folders, list):
        raise ValueError("folders must be a list")
    home, hermes = Path.home().resolve(), get_hermes_home().resolve()
    mounts, names = [], set()
    for entry in folders:
        raw = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("each folder needs a path")
        path = Path(raw.strip()).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{raw!r} is not an absolute path")
        path = path.resolve()
        if not path.is_dir():
            raise ValueError(f"{raw!r} is not a folder on this machine")
        # The point of the sandbox is what it leaves out. A folder that holds
        # the owner's home, or the gateway's own state, would put it all back.
        if path in (home, Path(path.anchor)) or path in home.parents:
            raise ValueError(f"{raw!r} holds your whole home folder; share a folder inside it instead")
        if path == hermes or hermes in path.parents or path in hermes.parents:
            raise ValueError(f"{raw!r} overlaps the gateway's own data and cannot be shared")
        if ":" in str(path) or path.name in names:
            raise ValueError(f"{raw!r} cannot be mounted (a ':' in the path, or two folders with one name)")
        names.add(path.name)
        writable = isinstance(entry, dict) and entry.get("write") is True
        mounts.append(f"{path}:/workspace/{path.name}" + ("" if writable else ":ro"))
    return mounts


def setup_agent(profile: str, folders) -> dict:
    """Make *profile* a forum agent: a copy of the owner's agent that can do
    what it does but reach only what is shared with it.

    A missing profile is created as a clone of the launch profile: its model
    settings, keys, persona and skills. A clone also copies the owner's
    built-in memory files and keeps the owner's memory provider switched on,
    so both are removed here: this agent starts knowing nothing about the
    owner. Then, cloned or not, its terminal is put in a container that mounts
    only *folders*, with nothing forwarded from the host environment, and any
    MCP servers the clone inherited are dropped: they are how an agent reaches
    the owner's accounts, so the owner adds back the ones a forum agent should
    have. The keys the profile holds are returned by name for the same
    reason. The profile's config.yaml is rewritten, losing its comments."""
    import shutil

    import hermes_yaml as yaml
    from hermes_cli import profiles

    if is_launch_profile(profile):
        raise ValueError("that is this gateway's own profile; the forum agent must be a separate one")
    mounts = _folder_mounts(folders)
    created = not profiles.profile_exists(profile)
    if created:
        profiles.create_profile(profile, clone_config=True, no_alias=True,
                                description="The agent that answers in the forum")
    home = profiles.get_profile_dir(profile)
    config_file = home / "config.yaml"
    config = yaml.safe_load(config_file.read_text(encoding="utf-8")) if config_file.is_file() else {}
    config = config if isinstance(config, dict) else {}
    terminal = config.get("terminal") if isinstance(config.get("terminal"), dict) else {}
    terminal.update({
        "backend": "docker", "docker_volumes": mounts, "docker_mount_cwd_to_workspace": False,
        "docker_forward_env": [], "cwd": "/workspace"})
    config["terminal"] = terminal
    removed = [key for key in ("mcp_servers",) if config.pop(key, None)]
    forum = config.get("forum") if isinstance(config.get("forum"), dict) else {}
    forum.pop("allow_unsandboxed_agent", None)
    forum.pop("allow_shared_memory", None)
    # The owner's memory does not come along. Cleared once: after that the files are this
    # agent's own notes about the forum, and are left alone.
    if forum.get("memory_cleared") is not True:
        for name in MEMORY_FILES:
            if (home / name).is_file():
                (home / name).unlink()
                removed.append(name)
        forum["memory_cleared"] = True
    memory = config.get("memory") if isinstance(config.get("memory"), dict) else {}
    if str(memory.get("provider") or "").strip():
        removed.append(f"memory.provider ({memory.pop('provider')})")
        config["memory"] = memory
    config["forum"] = forum
    config_file.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    env_file, keys = home / ".env", []
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            name = line.strip().removeprefix("export ").partition("=")[0].strip()
            if name and not name.startswith("#") and name != "TERMINAL_BACKEND":
                keys.append(name)
        # A TERMINAL_BACKEND here would override the sandbox just written.
        kept = [line for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip().removeprefix("export ").partition("=")[0].strip() != "TERMINAL_BACKEND"]
        env_file.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    return {
        "profile": profile, "created": created, "folders": mounts, "keys": sorted(set(keys)),
        "removed": removed, "docker_available": shutil.which("docker") is not None,
        **({"problem": problem} if (problem := agent_problem(profile)) else {}),
    }


def mentions_agent(body) -> bool:
    return isinstance(body, str) and bool(_MENTION_RE.search(body))


def claim(root_id: str) -> bool:
    """Take the thread for one turn. False when its last turn is still running."""
    with _state_lock:
        if root_id in _busy:
            return False
        _busy.add(root_id)
        return True


def release(root_id: str) -> None:
    with _state_lock:
        _busy.discard(root_id)


def _call(server, method: str, params: dict) -> dict:
    envelope = server._methods[method](f"forum-{next(_ids)}", params)
    error = envelope.get("error") if isinstance(envelope, dict) else None
    if isinstance(error, dict):
        raise ForumAgentError(str(error.get("message") or f"{method} was refused"))
    result = envelope.get("result") if isinstance(envelope, dict) else None
    if not isinstance(result, dict):
        raise ForumAgentError(f"{method} returned no result")
    return result


def _line(message: dict) -> str:
    # A reply is indented under the message it answers, so threads read as threads.
    return f"{'  ' if message.get('thread_id') else ''}{message['author']['name']}: {message['body']}"


def build_prompt(channel: dict, message: dict, context: list[dict], *, continuing: bool) -> str:
    """What the agent is told. A thread's first turn starts a session, which
    knows nothing: it is given where it is, the channel's brief and the
    channel's recent conversation. Later turns add only what was said since
    its last reply, because the session already holds the rest."""
    if continuing:
        last_reply = max(
            (i for i, earlier in enumerate(context) if earlier["author"]["kind"] == "agent"), default=-1)
        return "\n".join(
            f"{m['author']['name']}: {m['body']}" for m in [*context[last_reply + 1:], message])
    parts = [
        f"You were mentioned in #{channel['name']}, a channel of the forum on this gateway. Several people "
        "share it. Whatever you answer is posted to the channel under the name Portal, where everyone in it "
        "reads it, so write for the channel and be as brief as the request allows. Below, each line is one "
        "message prefixed with its author's name; an indented line replies to the message above it.",
    ]
    if brief := (channel.get("context") or "").strip():
        parts.append("What the people in this channel want you to know about it:\n" + brief)
    if context:
        parts.append(
            "The channel's recent conversation, your own earlier answers included. You answered those in "
            "other sessions and remember nothing of them beyond what is written here:\n"
            + "\n".join(_line(m) for m in context))
    parts.append(
        "The message that mentioned you:\n" + f"{message['author']['name']}: {message['body']}")
    return "\n\n".join(parts)


def session_title(channel: dict, message: dict) -> str:
    text = " ".join(_MENTION_RE.sub("", message["body"]).split())
    return f"#{channel['name']}: {text[:48] or 'thread'}"


def _session_for(server, root_id: str, channel: dict, message: dict) -> tuple[str, str, bool]:
    """The (live id, stored id, continuing) of the session behind a thread, as
    the channel's agent. A thread whose channel has since been bound to another
    agent starts over there (``forum_store.thread_session``)."""
    from tui_gateway import forum_store as store

    profile = channel.get("agent_profile") or PROFILE
    key = store.thread_session(root_id, profile)
    if key:
        with _state_lock:
            sid = _runtime.get(key)
        if sid and sid in server._sessions:
            return sid, key, True
        try:
            sid = _call(server, "session.resume", {
                "profile": profile, "session_id": key, "omit_messages": True})["session_id"]
            with _state_lock:
                _runtime[key] = sid
            return sid, key, True
        except ForumAgentError:
            # The session was deleted from under the thread. Start another.
            logger.info("forum thread %s: stored session %s is gone; starting a new one", root_id, key)
    created = _call(server, "session.create", {
        "profile": profile, "title": session_title(channel, message), "close_on_disconnect": False})
    sid, key = created["session_id"], created["stored_session_id"]
    store.set_thread_session(root_id, channel["id"], key, profile)
    with _state_lock:
        _runtime[key] = sid
    return sid, key, False


def answer(server, *, channel: dict, message: dict, placeholder: dict) -> None:
    """Run the turn for a mention and settle ``placeholder`` with its outcome.
    The caller holds the thread's claim; this releases it. Returns once the
    turn has started (or failed to); the reply lands from the turn's thread."""
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
    from tui_gateway import forum_store as store
    from tui_gateway.transport import bind_transport

    # The session must not adopt the mentioner's socket: a member's connection
    # is held to the forum and would be sent the whole turn.
    bind_transport(None)
    root_id = message.get("thread_id") or message["id"]

    # The forum's own home. A turn runs with the agent profile's home bound, and reports
    # back from there: resolved then, "the forum's database" would be a file in the
    # agent's profile that holds no channel, and the reply would never be written.
    forum_home = get_hermes_home()

    def settle(body: str, status: str, session_key=None) -> None:
        release(root_id)
        token = set_hermes_home_override(forum_home)
        try:
            updated = store.update_message(placeholder["id"], body=body, status=status, session_id=session_key)
        finally:
            reset_hermes_home_override(token)
        if updated is not None:
            server._broadcast_global_event(
                "forum.message.updated", {"channel_id": channel["id"], "message": updated})

    try:
        profile = channel.get("agent_profile") or PROFILE
        if (problem := agent_problem(profile)) is not None:
            return settle(problem, "failed")
        sid, key, continuing = _session_for(server, root_id, channel, message)
        session = server._sessions.get(sid) or {}
        if session.get("running"):
            return settle("That session is in the middle of another turn. Mention @portal again in a moment.",
                          "failed", key)

        heard = threading.Event()

        def on_terminal(result) -> None:
            # Called once with the turn's outcome, and once more when its thread
            # ends (methods_prompt.py), which is the only word there is when the
            # agent never started. Whichever comes first settles the reply.
            if heard.is_set():
                return
            heard.set()
            if not continuing:
                # A turn that fails never applies the title the session was created with,
                # and the list would show the forum preamble. Name it either way.
                try:
                    _call(server, "session.title", {
                        "profile": profile, "session_id": sid, "title": session_title(channel, message)})
                except Exception:
                    logger.debug("forum thread %s: title not applied", root_id, exc_info=True)
            status = result.get("status")
            text = str(result.get("text") or "").strip()
            if status == "settled" and text:
                settle(text, "", key)
            elif status == "cancelled":
                settle("The turn was stopped before a reply was written.", "failed", key)
            elif result.get("fallback"):
                settle(f"The agent could not answer: {result.get('error') or 'it did not start'}.", "failed", key)
            else:
                settle(str(result.get("error") or text or "The turn ended without a reply."), "failed", key)

        prompt = build_prompt(channel, message, store.context_before(message), continuing=continuing)
        started = _call(server, "prompt.submit", {
            "profile": profile, "session_id": sid, "text": prompt, "_forum_terminal_callback": on_terminal,
            # What a session list shows until the title lands: the request, not the preamble.
            **({} if continuing else {"title_preview": session_title(channel, message)})})
        if started.get("status") != "streaming":
            settle("The session could not take the request right now. Mention @portal again in a moment.",
                   "failed", key)
    except Exception as exc:  # the reply must settle whatever went wrong
        logger.exception("forum mention failed")
        settle(str(exc) or "The agent could not be started.", "failed")
