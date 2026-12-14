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

An account is a member with a ``username`` and a password. Signing in
(``login``, reached over HTTP before there is a socket) checks the password
and mints a session token, which is what the client then connects with, so
everything after sign-in is the token path above. The password is kept as a
salted scrypt hash; a person may be signed in on several devices, each with
its own token, and changing the password signs all of them out. The person
who runs the gateway makes themselves an ``admin`` account and keeps the key
as the way back in.
"""

import getpass
import hashlib
import hmac
import re
import secrets
import threading
import time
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
MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_CHARS = 200
# Devices one account may be signed in on; the oldest is signed out past this.
MAX_SESSIONS = 10
# Wrong passwords before sign-in is refused for a while, and for how long.
MAX_FAILURES = 5
LOCKOUT_SECONDS = 60

_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
_failures: dict[str, tuple[int, float]] = {}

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


# Names a person may not take: they are how the agent and the system sign their messages.
RESERVED_NAMES = frozenset({"portal", "system", "owner"})


def _name_taken(data: dict, name: str, *, except_id: str = "", owner_too: bool = True) -> bool:
    """Whether *name* would let someone pass for another: it is the agent's,
    the gateway owner's, or another person's here. Compared without case, as a
    reader would.

    ``owner_too=False`` is for an admin account: whoever holds the gateway's
    key makes one in their own name, which is the name the key's holder
    already goes by."""
    wanted = name.casefold()
    if wanted in RESERVED_NAMES:
        return True
    if owner_too and except_id != OWNER_ID and wanted == owner()["name"].casefold():
        return True
    return any(
        m["name"].casefold() == wanted for m in data["members"]
        if not m.get("revoked_at") and m["id"] != except_id)


def _public(record: dict) -> dict:
    """A member as others see them: never a token digest or the password hash."""
    return {
        "id": record["id"],
        "name": record["name"],
        "role": record["role"],
        **({"username": record["username"]} if record.get("username") else {}),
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
        if _name_taken(data, name):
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
        # A new name must not be someone else's: a message carries only the name.
        if _name_taken(data, name, except_id=member_id):
            raise ValueError(f"the name {name!r} is already in use")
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
                record["sessions"] = []
                record.pop("password", None)
                _write_json(_members_file(), data)
                return True
    return False


def _digests(record: dict) -> list[str]:
    """Every token that still works for a member: the invitation's, and one
    per device the account is signed in on."""
    sessions = record.get("sessions") if isinstance(record.get("sessions"), list) else []
    return [d for d in [record.get("token_sha256") or "", *(s.get("sha256") or "" for s in sessions)] if d]


def authenticate(token) -> Optional[dict]:
    """The member *token* belongs to, or None. Every stored digest is
    compared, so the time taken does not say which member came close."""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) > 256:
        return None
    digest = _digest(token)
    found = None
    for record in _load()["members"]:
        if record.get("revoked_at"):
            continue
        for stored in _digests(record):
            if hmac.compare_digest(stored, digest):
                found = record
    return _public(found) if found else None


# ── Accounts: a username and a password ──────────────────────────────────


def clean_username(value) -> str:
    if not isinstance(value, str):
        raise ValueError("username must be a string")
    username = value.strip().lower()
    if not _USERNAME_RE.match(username):
        raise ValueError("username must be 2-32 chars of a-z, 0-9, '.', '-' or '_', starting with a letter or digit")
    return username


def _clean_password(value) -> str:
    if not isinstance(value, str):
        raise ValueError("password must be a string")
    if len(value) < MIN_PASSWORD_CHARS:
        raise ValueError(f"password must be at least {MIN_PASSWORD_CHARS} characters")
    if len(value) > MAX_PASSWORD_CHARS:
        raise ValueError(f"password exceeds {MAX_PASSWORD_CHARS} characters")
    return value


def _hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${derived.hex()}"


def _password_matches(stored, password: str) -> bool:
    try:
        scheme, salt, expected = str(stored).split("$")
        if scheme != "scrypt":
            return False
        return hmac.compare_digest(_hash_password(password, bytes.fromhex(salt)).split("$")[2], expected)
    except (ValueError, TypeError):
        return False


# Checked when the username is unknown, so a wrong name takes as long as a wrong password.
_DUMMY_HASH = _hash_password("not a password anyone has")


def create_account(username, name, password, role: str = "member") -> dict:
    """Add a person who signs in with a username and a password."""
    username, name, password = clean_username(username), clean_name(name), _clean_password(password)
    if role not in ROLES:
        raise ValueError(f"role must be one of {list(ROLES)}")
    with _lock:
        data = _load()
        active = [m for m in data["members"] if not m.get("revoked_at")]
        if len(active) >= MAX_MEMBERS:
            raise ValueError(f"member limit reached ({MAX_MEMBERS})")
        if username in RESERVED_NAMES or any(m.get("username") == username for m in active):
            raise ValueError(f"the username {username!r} is already in use")
        if _name_taken(data, name, owner_too=role != "admin"):
            raise ValueError(f"the name {name!r} is already in use")
        record = {
            "id": f"u-{uuid.uuid4().hex[:10]}", "username": username, "name": name, "role": role,
            "password": _hash_password(password), "token_sha256": "", "sessions": [],
            "created_at": _now_iso(),
        }
        data["members"].append(record)
        _write_json(_members_file(), data)
    return _public(record)


def login(username, password) -> Optional[tuple[dict, str]]:
    """Check a password and sign a device in. Returns the member and the
    token that device connects with, or None for a wrong username or password
    (the caller does not learn which)."""
    if not isinstance(username, str) or not isinstance(password, str) or len(password) > MAX_PASSWORD_CHARS:
        return None
    wanted = username.strip().lower()

    def find(data: dict) -> Optional[dict]:
        return next(
            (m for m in data["members"] if m.get("username") == wanted and not m.get("revoked_at")), None)

    # The hash is slow on purpose, so it is checked without the lock: one sign-in must not
    # hold up every other change to the member list.
    seen = find(_load())
    stored = seen.get("password") if seen else _DUMMY_HASH
    if not _password_matches(stored, password) or seen is None:
        return None
    with _lock:
        data = _load()
        record = find(data)
        # Revoked, or its password changed, while the hash was being checked.
        if record is None or record.get("password") != stored:
            return None
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        sessions = record.get("sessions") if isinstance(record.get("sessions"), list) else []
        sessions.append({"sha256": _digest(token), "created_at": _now_iso()})
        record["sessions"] = sessions[-MAX_SESSIONS:]
        _write_json(_members_file(), data)
    return _public(record), token


def logout(member_id: str, token) -> bool:
    """Sign one device out: its token stops working, the others keep theirs."""
    if not isinstance(token, str):
        return False
    digest = _digest(token)
    with _lock:
        data = _load()
        for record in data["members"]:
            if record["id"] != member_id:
                continue
            sessions = record.get("sessions") if isinstance(record.get("sessions"), list) else []
            kept = [s for s in sessions if not hmac.compare_digest(s.get("sha256") or "", digest)]
            if len(kept) != len(sessions):
                record["sessions"] = kept
                _write_json(_members_file(), data)
                return True
    return False


def password_is(member_id: str, password) -> bool:
    record = next((m for m in _load()["members"] if m["id"] == member_id and not m.get("revoked_at")), None)
    return bool(record) and isinstance(password, str) and _password_matches(record.get("password"), password)


def set_password(member_id: str, password, keep_token=None) -> Optional[dict]:
    """Change an account's password and sign it out everywhere, except on the
    device that made the change (``keep_token``)."""
    password = _clean_password(password)
    keep = _digest(keep_token) if isinstance(keep_token, str) else None
    with _lock:
        data = _load()
        for record in data["members"]:
            if record["id"] == member_id and not record.get("revoked_at") and record.get("username"):
                record["password"] = _hash_password(password)
                sessions = record.get("sessions") if isinstance(record.get("sessions"), list) else []
                record["sessions"] = [s for s in sessions if keep and s.get("sha256") == keep]
                record["token_sha256"] = ""
                _write_json(_members_file(), data)
                return _public(record)
    return None


def sign_in_blocked(key: str) -> float:
    """Seconds until *key* (a username and where it is tried from) may try
    again, or 0. Counted in memory: a restart forgives, which is acceptable
    for slowing a guesser down."""
    with _lock:
        count, since = _failures.get(key, (0, 0.0))
        remaining = since + LOCKOUT_SECONDS - time.time()
        if count >= MAX_FAILURES and remaining > 0:
            return remaining
        if remaining <= 0:
            _failures.pop(key, None)
        return 0.0


def note_sign_in(key: str, ok: bool) -> None:
    with _lock:
        if ok:
            _failures.pop(key, None)
            return
        count, since = _failures.get(key, (0, time.time()))
        if time.time() - since > LOCKOUT_SECONDS:
            count, since = 0, time.time()
        _failures[key] = (count + 1, time.time() if count + 1 >= MAX_FAILURES else since)
        if len(_failures) > 5000:  # a flood of made-up usernames must not grow this without bound
            for stale in sorted(_failures, key=lambda k: _failures[k][1])[:1000]:
                _failures.pop(stale, None)


def is_active(member_id: str) -> bool:
    return any(m["id"] == member_id and not m.get("revoked_at") for m in _load()["members"])


def is_restricted(member) -> bool:
    """True for a connection held to the forum: a member who is not an admin."""
    return isinstance(member, dict) and member.get("role") != "admin"


def member_may_call(method) -> bool:
    """The forum, the capability probe, and the shared surfaces (each call to
    those is then checked against what is shared: tui_gateway/sharing.py)."""
    from tui_gateway import sharing

    return isinstance(method, str) and (
        method.startswith("forum.") or method == "gateway.capabilities" or sharing.member_may_call(method))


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
    if not isinstance(kind, str):
        return False
    if kind.startswith("forum.") or kind == "gateway.ready":
        return True
    from tui_gateway import sharing

    return sharing.member_may_receive_event(kind, params.get("payload"))
