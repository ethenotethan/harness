"""Profile-scoped Portal commitment RPCs; all dependencies import in rebound bodies."""
from .method_ctx import HandlerRegistry

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped


@method("commitments.list")
@_profile_scoped
def commitment_list(rid, params):
    from tui_gateway.commitments import CommitmentStore
    store = CommitmentStore(get_hermes_home())
    store.sweep()
    return _ok(rid, {"supported": True, "commitments": store.list(), "reminders": store.reminders(),
                     "progress_updates": store.progress_updates()})


@method("commitments.publish_progress")
@_profile_scoped
def commitment_publish_progress(rid, params):
    from hermes_state import SessionDB
    from tui_gateway.commitments import CommitmentStore

    home = get_hermes_home()
    source = params.get("source_session_id")
    # Only the durable native chat key is accepted. A live sid could change the
    # request's profile scope or resolve to a different source after a retry.
    if not isinstance(source, str) or not source.strip() or len(source) > 256:
        return _err(rid, 4001, "source_session_id must be nonblank and at most 256 characters")
    with SessionDB(db_path=home / "state.db") as db:
        row = db.get_session(source)
    if row is None or row["source"] not in {"desktop", "gui"} or row["chat_type"] not in {None, "dm"}:
        return _err(rid, 4001, "private native source session not found")
    try:
        occurrence = CommitmentStore(home).publish_progress(
            params.get("commitment_id"), source, params.get("update_id"), params.get("text"))
    except ValueError as exc:
        return _err(rid, 4001, str(exc))
    return _ok(rid, {"progress_update": occurrence})


@method("commitments.capture")
@_profile_scoped
def commitment_capture(rid, params):
    from tui_gateway.commitments import CommitmentStore
    from tui_gateway.commitment_source import durable_source
    try:
        source = durable_source(params.get("session_id", ""))
        item = CommitmentStore(get_hermes_home()).capture(source, params.get("text"))
        return _ok(rid, {"commitment": item})
    except ValueError as exc:
        return _err(rid, 4001, str(exc))


@method("commitments.update")
@_profile_scoped
def commitment_update(rid, params):
    from tui_gateway.commitments import CommitmentStore
    try:
        item = CommitmentStore(get_hermes_home()).update(params.get("commitment_id"), params.get("revision"), params.get("changes"))
        return _ok(rid, {"commitment": item})
    except ValueError as exc:
        return _err(rid, 4001, str(exc))


@method("commitments.history")
@_profile_scoped
def commitment_history(rid, params):
    from tui_gateway.commitments import CommitmentStore
    try:
        return _ok(rid, {"history": CommitmentStore(get_hermes_home()).history(params.get("commitment_id"))})
    except ValueError as exc:
        return _err(rid, 4001, str(exc))


def register(server):
    _registry.install(server)
