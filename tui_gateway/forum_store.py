"""
The forum: channels of messages that everyone on this gateway shares.

A channel names the agent that answers in it: ``agent_profile``, the profile
its sessions run as, which is what decides what that agent can reach. It is the
channel's and not the asker's, because the reply is read by everyone in the
channel.

A channel carries its own context for the agent: a brief the people in it
write (``context``), and the conversation itself. Every session the agent
starts in the channel begins with both (``context_before``), so what was
settled in one thread is known in the next.

  ~/.hermes/forum/forum.db   channels, messages, and the session behind each
                             thread the agent answers in

A message is top-level or a reply. A reply carries ``thread_id``, the id of
the top-level message it answers; replies are flat, not nested. An author is a
person (``author_kind`` ``user``) or the agent (``agent``). The agent's reply
is written twice: first as a placeholder with ``status`` ``working`` when it
is mentioned, then with its text once the turn ends (``status`` empty) or the
reason it did not (``failed``).

``seq`` orders every message across all channels and never repeats, so a
client that remembers the last ``seq`` it saw per channel knows what is new.

Surface (see methods_forum.py): forum.channel.* and forum.message.* RPCs,
``forum.channel.changed`` / ``forum.message.posted`` / ``forum.message.updated``
events.
"""

import contextlib
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Optional

from hermes_constants import get_hermes_home
from tui_gateway.artifact_store import _now_iso

MAX_CHANNELS = 100
MAX_BODY_CHARS = 8000
MAX_TOPIC_CHARS = 200
MAX_CONTEXT_CHARS = 6000
# What a new session is shown of the channel it starts in: this many of the
# newest messages, each cut to this length.
CONTEXT_MESSAGES = 40
CONTEXT_MESSAGE_CHARS = 800
MAX_PAGE = 200
DEFAULT_CHANNEL = "general"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_lock = threading.Lock()
# Homes whose interrupted replies were already settled by this process.
_recovered: set[str] = set()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    topic TEXT NOT NULL DEFAULT '',
    context TEXT NOT NULL DEFAULT '',
    agent_profile TEXT NOT NULL DEFAULT 'forum',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    archived_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    channel_id TEXT NOT NULL,
    thread_id TEXT,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    author_kind TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '',
    session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS messages_by_channel ON messages (channel_id, seq);
CREATE INDEX IF NOT EXISTS messages_by_thread ON messages (thread_id, seq);
CREATE TABLE IF NOT EXISTS threads (
    root_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    session_key TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT 'forum'
);
"""


def _db_file() -> Path:
    return get_hermes_home() / "forum" / "forum.db"


def _connect() -> sqlite3.Connection:
    path = _db_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    # A forum always has #general. The name is unique, so this only ever adds it once.
    conn.execute(
        "INSERT OR IGNORE INTO channels (id, name, topic, created_by, created_at) VALUES (?, ?, '', 'system', ?)",
        (f"c-{uuid.uuid4().hex[:10]}", DEFAULT_CHANNEL, _now_iso()),
    )
    conn.commit()
    key = str(path)
    if key not in _recovered:
        # A reply still "working" when the process starts belongs to a turn
        # that died with the last one. Nothing will ever finish it.
        _recovered.add(key)
        conn.execute(
            "UPDATE messages SET status = 'failed', body = ?, updated_at = ? WHERE status = 'working'",
            ("The gateway restarted before this reply was finished. Mention @portal again to retry.", _now_iso()),
        )
        conn.commit()
    return conn


@contextlib.contextmanager
def _db():
    """One connection per operation: committed on success, always closed."""
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _channel(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "name": row["name"], "topic": row["topic"], "context": row["context"],
        "agent_profile": row["agent_profile"], "created_by": row["created_by"], "created_at": row["created_at"],
        "last_seq": row["last_seq"] or 0, "message_count": row["message_count"] or 0,
        **({"archived_at": row["archived_at"]} if row["archived_at"] else {}),
    }


def _message(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "seq": row["seq"], "channel_id": row["channel_id"],
        "author": {"id": row["author_id"], "name": row["author_name"], "kind": row["author_kind"]},
        "body": row["body"], "created_at": row["created_at"],
        **({"thread_id": row["thread_id"]} if row["thread_id"] else {}),
        **({"status": row["status"]} if row["status"] else {}),
        **({"session_id": row["session_id"]} if row["session_id"] else {}),
        **({"updated_at": row["updated_at"]} if row["updated_at"] else {}),
    }


_CHANNEL_SELECT = """
SELECT c.*, (SELECT MAX(seq) FROM messages m WHERE m.channel_id = c.id) AS last_seq,
       (SELECT COUNT(*) FROM messages m WHERE m.channel_id = c.id) AS message_count
FROM channels c
"""


def clean_channel_name(value) -> str:
    if not isinstance(value, str):
        raise ValueError("channel name must be a string")
    name = value.strip().lstrip("#").lower()
    if not _NAME_RE.match(name):
        raise ValueError("channel name must be 1-32 chars of a-z, 0-9, '-' or '_', starting with a letter or digit")
    return name


def _clean_text(value, name: str, limit: int, *, required: bool) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if any((ord(ch) < 32 or ord(ch) == 127) and ch not in "\n\t" for ch in value):
        raise ValueError(f"{name} must not contain control characters")
    text = value.strip()
    if required and not text:
        raise ValueError(f"{name} is required")
    if len(text) > limit:
        raise ValueError(f"{name} exceeds {limit} chars")
    return text


def list_channels(include_archived: bool = False) -> list[dict]:
    """Channels by name."""
    with _lock, _db() as conn:
        where = "" if include_archived else "WHERE c.archived_at IS NULL"
        rows = conn.execute(f"{_CHANNEL_SELECT} {where} ORDER BY c.name").fetchall()
    return [_channel(row) for row in rows]


def get_channel(channel_id) -> Optional[dict]:
    if not isinstance(channel_id, str) or not channel_id:
        return None
    with _lock, _db() as conn:
        row = conn.execute(f"{_CHANNEL_SELECT} WHERE c.id = ?", (channel_id,)).fetchone()
    return _channel(row) if row else None


def create_channel(name, topic="", *, created_by: str) -> dict:
    name = clean_channel_name(name)
    topic = _clean_text(topic or "", "topic", MAX_TOPIC_CHARS, required=False).replace("\n", " ")
    channel_id = f"c-{uuid.uuid4().hex[:10]}"
    with _lock, _db() as conn:
        if conn.execute("SELECT COUNT(*) FROM channels WHERE archived_at IS NULL").fetchone()[0] >= MAX_CHANNELS:
            raise ValueError(f"channel limit reached ({MAX_CHANNELS})")
        if conn.execute("SELECT 1 FROM channels WHERE name = ?", (name,)).fetchone():
            raise ValueError(f"a channel named #{name} already exists")
        conn.execute(
            "INSERT INTO channels (id, name, topic, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            (channel_id, name, topic, created_by, _now_iso()),
        )
    return get_channel(channel_id)


def update_channel(channel_id: str, *, topic=None, context=None, agent_profile=None) -> Optional[dict]:
    """Change a channel's topic, its context or the profile its agent runs as.
    ``None`` leaves a field as it is; an empty topic or context clears it."""
    fields, values = [], []
    if agent_profile is not None:
        fields.append("agent_profile = ?")
        values.append(agent_profile)
    if topic is not None:
        fields.append("topic = ?")
        values.append(_clean_text(topic, "topic", MAX_TOPIC_CHARS, required=False).replace("\n", " "))
    if context is not None:
        fields.append("context = ?")
        values.append(_clean_text(context, "context", MAX_CONTEXT_CHARS, required=False))
    if not fields:
        return get_channel(channel_id)
    with _lock, _db() as conn:
        done = conn.execute(
            f"UPDATE channels SET {', '.join(fields)} WHERE id = ? AND archived_at IS NULL",
            (*values, channel_id),
        ).rowcount
    return get_channel(channel_id) if done else None


def archive_channel(channel_id: str) -> Optional[dict]:
    """Hide a channel and refuse new messages in it. Its history is kept."""
    with _lock, _db() as conn:
        done = conn.execute(
            "UPDATE channels SET archived_at = ? WHERE id = ? AND archived_at IS NULL",
            (_now_iso(), channel_id),
        ).rowcount
    return get_channel(channel_id) if done else None


def get_message(message_id) -> Optional[dict]:
    if not isinstance(message_id, str) or not message_id:
        return None
    with _lock, _db() as conn:
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    return _message(row) if row else None


def post_message(
    channel_id: str, body, *, author: dict, thread_id: Optional[str] = None,
    kind: str = "user", status: str = "",
) -> dict:
    """Append a message. ``thread_id`` must name a top-level message of the
    same channel: a reply to a reply joins that reply's thread."""
    body = _clean_text(body, "body", MAX_BODY_CHARS, required=not status)
    message_id = f"m-{uuid.uuid4().hex[:12]}"
    with _lock, _db() as conn:
        channel = conn.execute("SELECT archived_at FROM channels WHERE id = ?", (channel_id,)).fetchone()
        if channel is None:
            raise LookupError(f"channel not found: {channel_id!r}")
        if channel["archived_at"]:
            raise ValueError("this channel is archived")
        if thread_id:
            parent = conn.execute(
                "SELECT channel_id, thread_id FROM messages WHERE id = ?", (thread_id,)).fetchone()
            if parent is None or parent["channel_id"] != channel_id:
                raise LookupError(f"message not found in this channel: {thread_id!r}")
            thread_id = parent["thread_id"] or thread_id
        conn.execute(
            "INSERT INTO messages (id, channel_id, thread_id, author_id, author_name, author_kind, body, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, channel_id, thread_id or None, author["id"], author["name"], kind, body, status, _now_iso()),
        )
    return get_message(message_id)


def update_message(message_id: str, *, body: str, status: str, session_id: Optional[str] = None) -> Optional[dict]:
    """Settle the agent's placeholder: its text, how the turn ended, and the
    session that produced it."""
    text = body if len(body) <= MAX_BODY_CHARS else body[: MAX_BODY_CHARS - 1] + "…"
    with _lock, _db() as conn:
        done = conn.execute(
            "UPDATE messages SET body = ?, status = ?, session_id = COALESCE(?, session_id), updated_at = ? WHERE id = ?",
            (text, status, session_id, _now_iso(), message_id),
        ).rowcount
    return get_message(message_id) if done else None


def list_messages(channel_id: str, *, before_seq: Optional[int] = None, limit: int = 50) -> list[dict]:
    """A page of a channel, oldest first: the ``limit`` messages before
    ``before_seq``, or the newest ones."""
    limit = max(1, min(int(limit or 50), MAX_PAGE + 1))
    with _lock, _db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE channel_id = ? AND seq < ? ORDER BY seq DESC LIMIT ?",
            (channel_id, before_seq if isinstance(before_seq, int) and before_seq > 0 else 2**62, limit),
        ).fetchall()
    return [_message(row) for row in reversed(rows)]


def context_before(message: dict, limit: int = CONTEXT_MESSAGES) -> list[dict]:
    """What the agent is shown of the conversation it is pulled into.

    For a reply, the thread so far: its session already holds the rest. For a
    top-level message, the channel's newest messages across every thread, the
    agent's earlier answers among them, because that message starts a new
    session and the channel is the only memory it can be given. Replies still
    being written and ones that failed are left out; long messages are cut."""
    thread_id = message.get("thread_id")
    with _lock, _db() as conn:
        if thread_id:
            rows = conn.execute(
                "SELECT * FROM messages WHERE (id = ? OR thread_id = ?) AND seq < ? AND status = ''"
                " ORDER BY seq DESC LIMIT ?",
                (thread_id, thread_id, message["seq"], limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages WHERE channel_id = ? AND seq < ? AND status = ''"
                " ORDER BY seq DESC LIMIT ?",
                (message["channel_id"], message["seq"], limit),
            ).fetchall()
    found = [_message(row) for row in reversed(rows)]
    for earlier in found:
        if len(earlier["body"]) > CONTEXT_MESSAGE_CHARS:
            earlier["body"] = earlier["body"][: CONTEXT_MESSAGE_CHARS - 1] + "…"
    return found


def thread_session(root_id: str, profile: str) -> Optional[str]:
    """The stored session answering a thread as *profile*. None when there is
    none, or when it ran as another profile: a channel bound to a new agent
    does not carry on a session that belongs to the old one."""
    with _lock, _db() as conn:
        row = conn.execute("SELECT session_key, profile FROM threads WHERE root_id = ?", (root_id,)).fetchone()
    return row["session_key"] if row and row["profile"] == profile else None


def thread_profile(root_id: str) -> Optional[str]:
    """The profile the session behind a thread runs as, which is where its
    transcript is stored."""
    with _lock, _db() as conn:
        row = conn.execute("SELECT profile FROM threads WHERE root_id = ?", (root_id,)).fetchone()
    return row["profile"] if row else None


def set_thread_session(root_id: str, channel_id: str, session_key: str, profile: str) -> None:
    with _lock, _db() as conn:
        conn.execute(
            "INSERT INTO threads (root_id, channel_id, session_key, profile) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(root_id) DO UPDATE SET session_key = excluded.session_key, profile = excluded.profile",
            (root_id, channel_id, session_key, profile),
        )
