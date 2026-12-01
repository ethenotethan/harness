"""
What a member may reach beyond the forum: the things the gateway's owner has shared.

A member's socket is held to an allowlist where it is served
(gateway/platforms/api_server.py). The forum is on it whole. Other surfaces
are on it method by method, and each of those is checked here against what is
shared before it is dispatched, so the handlers themselves stay as they are
and a method that is not listed cannot be reached at all.

Shared means every invited person may see and edit it. Private things answer
"not found": a member cannot tell a private artifact from one that does not
exist.

Artifacts are the first surface. A member may list, read, edit and comment on
shared artifacts and create one in a shared folder. A member may not delete
one, move it between folders, change what is shared, or declare or run its
actions and queries: those run handlers on the gateway with the owner's
authority.
"""

from typing import Optional

from tui_gateway import artifact_store

# method -> the param that names the artifact (None: the method takes none)
MEMBER_ARTIFACT_METHODS = {
    "artifact.list": None,
    "artifact.get": "id",
    "artifact.set": "id",
    "artifact.revisions": "id",
    "artifact.revision": "id",
    "artifact.comment.list": "artifact_id",
    "artifact.comment.add": "artifact_id",
    "artifact.comment.resolve": "artifact_id",
}
# Declarations a member's edit may not carry: they wire the page to gateway-side handlers.
_OWNER_ONLY_SET_PARAMS = ("actions", "queries")


def member_may_call(method) -> bool:
    return method in MEMBER_ARTIFACT_METHODS


def _refuse(code: int, message: str) -> dict:
    return {"code": code, "message": message}


def actor(member: dict) -> str:
    """How a member's writes are attributed in an artifact's history."""
    return f"member:{member.get('username') or member.get('id') or 'unknown'}"


def check_member_request(method: str, params, member: dict) -> Optional[dict]:
    """Decide a member's call to a shared surface before it is dispatched.
    Returns the error to answer with, or None to let it through. Params are
    corrected in place where the caller must not choose them (who wrote it)."""
    if method not in MEMBER_ARTIFACT_METHODS:
        return _refuse(4403, "this connection is limited to the forum and what has been shared")
    id_param = MEMBER_ARTIFACT_METHODS[method]
    if id_param is None:
        return None
    if not isinstance(params, dict):
        return _refuse(4004, "artifact not found")
    artifact = artifact_store.get_artifact(str(params.get(id_param) or ""))

    if method == "artifact.set":
        if any(params.get(key) is not None for key in _OWNER_ONLY_SET_PARAMS):
            return _refuse(4403, "only the gateway's owner can declare an artifact's actions and queries")
        folders = artifact_store.shared_folders()
        category = params.get("category")
        if artifact is None:
            # A new artifact has to land somewhere shared, or its author could not see it again.
            if not artifact_store.is_shared({"category": category if isinstance(category, str) else ""}, folders):
                return _refuse(4403, "a new artifact has to be created in a shared folder")
        else:
            if not artifact_store.is_shared(artifact, folders):
                return _refuse(4004, "artifact not found")
            if category is not None and (category or "").casefold() != (artifact.get("category") or "").casefold():
                return _refuse(4403, "only the gateway's owner can move an artifact between folders")
        params["updated_by"] = actor(member)
        return None

    if not artifact_store.is_shared(artifact):
        return _refuse(4004, "artifact not found")
    if method == "artifact.comment.add":
        params["author"] = actor(member)
    elif method == "artifact.comment.resolve":
        params["resolved_by"] = actor(member)
    return None


def filter_list(artifacts: list[dict]) -> list[dict]:
    """The artifacts a member is shown: the shared ones."""
    folders = artifact_store.shared_folders()
    return [a for a in artifacts if artifact_store.is_shared(a, folders)]


def member_may_receive_event(kind: str, payload) -> bool:
    """Whether a member's socket is sent a change to a shared surface. A
    deletion is not sent: once the artifact is gone there is no telling
    whether it was shared, and a private one must not be announced."""
    if not isinstance(payload, dict):
        return False
    if kind == "artifact.changed":
        return not payload.get("deleted") and artifact_store.is_shared(
            artifact_store.get_artifact(str(payload.get("id") or "")))
    if kind == "artifact.comment.changed":
        return artifact_store.is_shared(artifact_store.get_artifact(str(payload.get("artifact_id") or "")))
    return False
