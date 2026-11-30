"""
People who may use the forum on this gateway.

A gateway has one owner, who holds ``API_SERVER_KEY``. The forum lets the
owner invite others to the same gateway: each invitation mints a token that
person pastes where a client asks for the API key. The token is shown once and
only its SHA-256 is kept:

  ~/.hermes/forum/members.json   {"owner_name": ..., "members": [...]}

What a token allows depends on its role:

  member   the forum and nothing else. The connection may call ``forum.*``
           and ``gateway.capabilities``, and receives ``forum.*`` events only
           (see ``member_may_call`` / ``member_may_receive``; enforced where
           the socket is served, in gateway/platforms/api_server.py).
  admin    everything the owner's key allows, under the person's own name.

The owner's key is not a member record. A connection that authenticated with
it is the owner, id ``owner``.
"""

import getpass
import hashlib
import hmac
import secrets
import threading
import uuid
from pathlib import Path
from typing import Optional

from hermes_constants import get_hermes_home
from tui_gateway.artifact_store import _now_iso, _read_json, _write_json

OWNER_ID = "owner"
ROLES = ("member", "admin")
TOKEN_PREFIX = "hfm_"
MAX_MEMBERS = 200
MAX_NAME_CHARS = 40

_lock = threading.Lock()


def _forum_dir() -> Path:
    return get_hermes_home() / "forum"


def _members_file() -> Path:
    return _forum_dir() / "members.json"


def _load() -> dict:
    data = _read_json(_members_file(), {})
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("members"), list):
        data["members"] = []
    return data


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def clean_name(value) -> str:
    """A display name: one line, no control characters, never blank."""
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    name = " ".join(value.split())
    if not name:
        raise ValueError("name is required")
    if len(name) > MAX_NAME_CHARS:
        raise ValueError(f"name exceeds {MAX_NAME_CHARS} chars")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("name must not contain control characters")
    return name


def _public(record: dict) -> dict:
    """A member as others see them: never the token digest."""
    return {
        "id": record["id"],
        "name": record["name"],
        "role": record["role"],
        "created_at": record.get("created_at", ""),
        **({"revoked_at": record["revoked_at"]} if record.get("revoked_at") else {}),
    }


def owner() -> dict:
    name = _load().get("owner_name")
    if not isinstance(name, str) or not name.strip():
        try:
            name = getpass.getuser()
        except Exception:
            name = "owner"
    return {"id": OWNER_ID, "name": name, "role": "owner", "created_at": ""}


def caller(transport) -> dict:
    """Who is on the other end of *transport*. The member the socket was
    authenticated as, or the owner: every other way in holds the owner's key
    (or is the gateway itself)."""
    member = getattr(transport, "forum_member", None)
    return member if isinstance(member, dict) else owner()


def is_manager(person: dict) -> bool:
    return person.get("role") in ("owner", "admin")


def list_members(include_revoked: bool = False) -> list[dict]:
    """The owner first, then members in the order they were invited."""
    members = [
        _public(record) for record in _load()["members"]
        if include_revoked or not record.get("revoked_at")
    ]
    return [owner(), *members]


def invite(name, role: str = "member") -> tuple[dict, str]:
    """Add a member and return them with their token. The token is not
    recoverable afterwards."""
    name = clean_name(name)
    if role not in ROLES:
        raise ValueError(f"role must be one of {list(ROLES)}")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    with _lock:
        data = _load()
        active = [m for m in data["members"] if not m.get("revoked_at")]
        if len(active) >= MAX_MEMBERS:
            raise ValueError(f"member limit reached ({MAX_MEMBERS})")
        taken = {m["name"].casefold() for m in active} | {owner()["name"].casefold()}
        if name.casefold() in taken:
            raise ValueError(f"the name {name!r} is already in use")
        record = {
            "id": f"u-{uuid.uuid4().hex[:10]}",
            "name": name,
            "role": role,
            "token_sha256": _digest(token),
            "created_at": _now_iso(),
        }
        data["members"].append(record)
        _write_json(_members_file(), data)
    return _public(record), token


def rename(member_id: str, name) -> Optional[dict]:
    name = clean_name(name)
    with _lock:
        data = _load()
        if member_id == OWNER_ID:
            data["owner_name"] = name
            _write_json(_members_file(), data)
            return owner()
        for record in data["members"]:
            if record["id"] == member_id and not record.get("revoked_at"):
                record["name"] = name
                _write_json(_members_file(), data)
                return _public(record)
    return None


def revoke(member_id: str) -> bool:
    """Stop a member's token working. The record stays, so the messages they
    wrote keep an author."""
    with _lock:
        data = _load()
        for record in data["members"]:
            if record["id"] == member_id and not record.get("revoked_at"):
                record["revoked_at"] = _now_iso()
                record["token_sha256"] = ""
                _write_json(_members_file(), data)
                return True
    return False


def authenticate(token) -> Optional[dict]:
    """The member *token* belongs to, or None. Every stored digest is
    compared, so the time taken does not say which member came close."""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) > 256:
        return None
    digest = _digest(token)
    found = None
    for record in _load()["members"]:
        stored = record.get("token_sha256") or ""
        if stored and hmac.compare_digest(stored, digest) and not record.get("revoked_at"):
            found = record
    return _public(found) if found else None


def is_active(member_id: str) -> bool:
    return any(m["id"] == member_id and not m.get("revoked_at") for m in _load()["members"])


def is_restricted(member) -> bool:
    """True for a connection held to the forum: a member who is not an admin."""
    return isinstance(member, dict) and member.get("role") != "admin"


def member_may_call(method) -> bool:
    return isinstance(method, str) and (method.startswith("forum.") or method == "gateway.capabilities")


def member_may_receive(frame) -> bool:
    """Whether an outbound frame may go to a restricted member. Answers to
    their own calls pass; of events, only the forum's; and nothing the gateway
    asks of a client (an approval, a clarification), which is a frame with a
    method of its own."""
    if not isinstance(frame, dict):
        return False
    if "method" not in frame:
        return True
    if frame["method"] != "event":
        return False
    params = frame.get("params")
    kind = params.get("type") if isinstance(params, dict) else None
    return isinstance(kind, str) and (kind.startswith("forum.") or kind == "gateway.ready")
