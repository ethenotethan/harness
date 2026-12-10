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
    return _ok(rid, {"supported": True, "commitments": store.list(), "reminders": store.reminders()})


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
