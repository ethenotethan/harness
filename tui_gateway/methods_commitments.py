"""Profile-scoped Portal commitment RPCs; all dependencies import in rebound bodies."""
from .method_ctx import HandlerRegistry

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped


@method("commitments.list")
@_profile_scoped
def commitment_list(rid, params):
    from tui_gateway.commitments import CommitmentStore
    if (source := params.get("source_session_id")) is not None:
        from contextlib import closing
        import sqlite3
        from hermes_state_holders import read_only_db_uri

        home = getattr(current_transport(), "commitment_owner_home", None)
        if home is None:
            return _err(rid, 4403, "scheduled review Activity requires an authenticated Portal owner")
        if not isinstance(source, str) or not source.strip() or len(source) > 256:
            return _err(rid, 4001, "source_session_id must be nonblank and at most 256 characters")
        try:
            source.encode("utf-8")
        except UnicodeEncodeError:
            return _err(rid, 4001, "source_session_id must be valid Unicode")
        path = home / "state.db"
        row = None
        try:
            with closing(sqlite3.connect(read_only_db_uri(path), uri=True, timeout=2)) as db:
                # Fail closed if an old schema cannot establish private-root identity.
                columns = {column[1] for column in db.execute('PRAGMA table_info(sessions)')}
                if {"id", "source", "chat_type", "parent_session_id"} <= columns:
                    row = db.execute(
                        'SELECT source, chat_type, parent_session_id FROM sessions WHERE id = ?', (source,),
                    ).fetchone()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CANTOPEN or path.exists():
                raise
        if (row is None or row[0] not in {"desktop", "gui"}
                or row[1] not in {None, "dm"} or row[2] is not None):
            return _err(rid, 4001, "private native source session not found")
        return _ok(rid, {"supported": True, **CommitmentStore.origin_snapshot(home, source)})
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


def _follow_rpc(enabled, *, push=False):
    def handle(rid, params):
        from hermes_state import SessionDB
        from pydantic import ValidationError
        from tui_gateway.commitments import CommitmentStore, FollowRevisionConflict
        from tui_gateway.contracts.harness import CommitmentFollowChangeParams, CommitmentFollowParams
        from tui_gateway.contracts.harness import CommitmentPushMuteParams

        # Use the profile authenticated at upgrade, never a profile or live session from params.
        home = getattr(current_transport(), "commitment_owner_home", None)
        if home is None:
            return _err(rid, 4403, "follow consent requires an authenticated Portal owner")
        model = (CommitmentFollowParams if enabled is None else
                 CommitmentPushMuteParams if push else CommitmentFollowChangeParams)
        try:
            request = model.model_validate(params)
        except ValidationError:
            return _err(rid, 4001, "invalid follow parameters")
        source, cid = request.source_session_id, request.commitment_id
        if not source.strip() or not cid.strip():
            return _err(rid, 4001, "commitment_id and source_session_id must be nonblank")
        with SessionDB(db_path=home / "state.db") as db:
            row = db.get_session(source)
        if (row is None or row["source"] not in {"desktop", "gui"}
                or row["chat_type"] not in {None, "dm"} or row["parent_session_id"] is not None):
            return _err(rid, 4001, "private native source session not found")
        store = CommitmentStore(home)
        try:
            if push:
                muted = store.push_mute(cid, source, muted=None if enabled is None else request.muted)
                return _ok(rid, {"muted": muted})
            if enabled is None:
                decision = store.get_follow(cid, source)
            else:
                decision = store.set_follow(cid, source, enabled=enabled, expected_revision=params["expected_revision"])
        except FollowRevisionConflict as exc:
            return _err(rid, 4090, str(exc))
        except ValueError as exc:
            return _err(rid, 4001, str(exc))
        return _ok(rid, {"follow": decision})

    return handle


method("commitments.follow.get")(_follow_rpc(None))
method("commitments.follow.opt_in")(_follow_rpc(True))
method("commitments.follow.revoke")(_follow_rpc(False))
method("commitments.push.get_mute")(_follow_rpc(None, push=True))
method("commitments.push.set_mute")(_follow_rpc(True, push=True))


def _association_rpc(associate):
    def handle(rid, params):
        from hermes_state import SessionDB
        from pydantic import ValidationError
        from tui_gateway.commitment_github import EvidenceUnavailable
        from tui_gateway.commitments import AssociationConflict, CommitmentStore
        from tui_gateway.contracts.harness import CommitmentAssociateParams, CommitmentReconcileParams

        home = getattr(current_transport(), "commitment_owner_home", None)
        if home is None:
            return _err(rid, 4403, "commitment association and reconciliation require an authenticated Portal owner")
        model = CommitmentAssociateParams if associate else CommitmentReconcileParams
        try:
            request = model.model_validate(params)
        except ValidationError:
            return _err(rid, 4001, "invalid commitment association or reconciliation parameters")
        store = CommitmentStore(home)
        try:
            if isinstance(request, CommitmentAssociateParams):
                source = request.source_session_id
                origin = store.get(request.commitment_id)["source_session_id"]
                with SessionDB(db_path=home / "state.db") as db:
                    for durable_id in {source, origin}:
                        row = db.get_session(durable_id)
                        if (row is None or row["source"] not in {"desktop", "gui"}
                                or row["chat_type"] not in {None, "dm"} or row["parent_session_id"] is not None):
                            raise ValueError("private native source session not found")
                item = store.associate(request.commitment_id, request.revision, source,
                                       request.project_key, request.outcome_key, request.pull_requests)
            else:
                item = store.reconcile(request.commitment_id, request.revision)
        except AssociationConflict as exc:
            return _err(rid, 4090, str(exc))
        except EvidenceUnavailable as exc:
            return _err(rid, 5020, str(exc))
        except ValueError as exc:
            return _err(rid, 4001, str(exc))
        return _ok(rid, {"commitment": item})

    return handle


method("commitments.associate")(_association_rpc(True))
method("commitments.reconcile")(_association_rpc(False))


def register(server):
    _registry.install(server)
    server._LONG_HANDLERS = server._LONG_HANDLERS | {"commitments.reconcile"}
