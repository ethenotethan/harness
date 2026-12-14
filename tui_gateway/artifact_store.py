"""
Living-artifact store: named models in the HermesNative render dialects
(map/chart/graph/stats/table/markdown) that ANY writer maintains — chat
turns, cron jobs, workflows, deterministic code — and connected clients
render live. The writer contract is the fence dialect; the store doesn't
care who produced the content.

Storage:
  ~/.hermes/artifacts/index.json          current state of every artifact
  ~/.hermes/artifacts/revisions/<id>.json revision history per artifact

Surface (see server.py):
  artifact.set / get / list / delete / revisions / revision / categorize
  RPCs, plus an `artifact.changed` gateway event on every mutation so
  clients stream updates without polling.

Comments a reader pins to an artifact live beside it, in
artifact_comments.py, and are deleted with it.

Categories: an artifact may carry one `category` — the folder a client
files it under. It is metadata, not content: filing an artifact never
appends a revision, bumps `rev`, or touches `updated_at`, so the history
stays an audit of what the artifact SAID rather than where it sat.

Merge semantics live HERE (server-side) so every writer converges the same
way: `map` artifacts union markers by label (incoming wins conflicts);
every other kind replaces content wholesale. Each mutation appends a
revision (capped) — the audit trail that makes delegating writes to agents
supervisable: who changed what, when, and one-click restore.
"""

import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from hermes_constants import get_hermes_home

MAX_ARTIFACTS = 200
MAX_CONTENT_BYTES = 512 * 1024
MAX_REVISIONS = 50
MAX_CATEGORY_CHARS = 64
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")

_lock = threading.Lock()


def _artifacts_dir() -> Path:
    return Path(get_hermes_home()) / "artifacts"


def _index_file() -> Path:
    return _artifacts_dir() / "index.json"


def _revisions_file(artifact_id: str) -> Path:
    return _artifacts_dir() / "revisions" / f"{artifact_id}.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, type(default)) else default
    except (json.JSONDecodeError, OSError):
        return default


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── Categories ───────────────────────────────────────────────────────────


def normalize_category(value) -> str:
    """The stored form of a category name: surrounding whitespace dropped,
    inner runs collapsed to one space. "" means uncategorized. Raises
    ValueError for a name no client could show as a folder label."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("category must be a string")
    name = " ".join(value.split())
    if len(name) > MAX_CATEGORY_CHARS:
        raise ValueError(f"category exceeds {MAX_CATEGORY_CHARS} chars")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("category must not contain control characters")
    return name


def _resolve_category(index: dict, value, skip_id: str = "") -> str:
    """Normalize, then adopt the spelling an existing folder already uses, so
    "research" files next to "Research" instead of beside it."""
    name = normalize_category(value)
    if not name:
        return ""
    folded = name.casefold()
    for other_id, artifact in index.items():
        if other_id == skip_id:
            continue
        existing = artifact.get("category") or ""
        if existing and existing.casefold() == folded:
            return existing
    return name


# ── Merge ────────────────────────────────────────────────────────────────


def _merge_map(existing: str, incoming: str) -> str:
    """Union markers by lowercased label; incoming wins conflicts.

    Top-level fields come from incoming when present, else carry over.
    Unparseable JSON on either side -> incoming (a malformed update must
    never brick the artifact).
    """
    try:
        old = json.loads(existing)
        new = json.loads(incoming)
        if not isinstance(old, dict) or not isinstance(new, dict):
            return incoming
    except (json.JSONDecodeError, TypeError):
        return incoming

    merged = {**old, **new}
    by_label: dict[str, dict] = {}
    order: list[str] = []
    for marker in (old.get("markers") or []) + (new.get("markers") or []):
        if not isinstance(marker, dict):
            continue
        label = str(marker.get("label", "")).strip().lower()
        if not label:
            continue
        if label not in by_label:
            order.append(label)
        by_label[label] = _carry_tombstone(by_label.get(label), marker)  # later (incoming) wins
    merged["markers"] = [by_label[label] for label in order]
    return json.dumps(merged, ensure_ascii=False, sort_keys=True)



def _carry_tombstone(existing_entry: dict | None, incoming_entry: dict) -> dict:
    """A user tombstone (``_deleted: true``) survives an agent re-emitting
    the entry WITHOUT the flag — deletes don't resurrect. An incoming entry
    that explicitly sets ``_deleted`` (true or false) wins: that is a
    deliberate write, including un-delete."""
    if (
        isinstance(existing_entry, dict)
        and existing_entry.get("_deleted") is True
        and "_deleted" not in incoming_entry
    ):
        return {**incoming_entry, "_deleted": True}
    return incoming_entry


def _merge_dataset(existing: str, incoming: str) -> str:
    """Union rows by the dataset's declared key field; incoming wins.

    Dataset shape: {"key": "name", "columns": [...], "rows": [{...}]}.
    The key field name comes from incoming, else existing, else "id".
    Rows whose key value is empty are dropped (unkeyable). Top-level
    fields (title/columns/key) come from incoming when present.
    Unparseable JSON on either side -> incoming (never brick).
    """
    try:
        old = json.loads(existing)
        new = json.loads(incoming)
        if not isinstance(old, dict) or not isinstance(new, dict):
            return incoming
    except (json.JSONDecodeError, TypeError):
        return incoming

    merged = {**old, **new}
    key_field = str(new.get("key") or old.get("key") or "id")
    merged["key"] = key_field

    by_key: dict[str, dict] = {}
    order: list[str] = []
    for row in (old.get("rows") or []) + (new.get("rows") or []):
        if not isinstance(row, dict):
            continue
        key_value = str(row.get(key_field, "")).strip().lower()
        if not key_value:
            continue
        if key_value not in by_key:
            order.append(key_value)
        by_key[key_value] = _carry_tombstone(by_key.get(key_value), row)  # later (incoming) wins
    merged["rows"] = [by_key[k] for k in order]
    return json.dumps(merged, ensure_ascii=False, sort_keys=True)



def _merge_model(existing: str, incoming: str) -> str:
    """Ensemble models: {"entities": {name: {"key", "items": [...]}},
    "relations": [{"from", "to", "type"}], "views": [...], "actions": {...}}.

    Each entity set unions items by its declared key (incoming wins
    field-wise; tombstones carried via _carry_tombstone). Sets absent from
    the incoming block carry over untouched — agents may update one set.
    Relations union by (from, to, type). Views/actions/title come from
    incoming when present (declarative config — latest wins wholesale).
    Unparseable JSON on either side -> incoming (never brick).
    """
    try:
        old = json.loads(existing)
        new = json.loads(incoming)
        if not isinstance(old, dict) or not isinstance(new, dict):
            return incoming
    except (json.JSONDecodeError, TypeError):
        return incoming

    merged = {**old, **new}

    old_sets = old.get("entities") or {}
    new_sets = new.get("entities") or {}
    if isinstance(old_sets, dict) and isinstance(new_sets, dict):
        merged_sets = dict(old_sets)
        for name, new_set in new_sets.items():
            old_set = old_sets.get(name)
            if not isinstance(old_set, dict) or not isinstance(new_set, dict):
                merged_sets[name] = new_set
                continue
            out = {**old_set, **new_set}
            key_field = str(new_set.get("key") or old_set.get("key") or "id")
            out["key"] = key_field
            by_key: dict[str, dict] = {}
            order: list[str] = []
            for item in (old_set.get("items") or []) + (new_set.get("items") or []):
                if not isinstance(item, dict):
                    continue
                key_value = str(item.get(key_field, "")).strip().lower()
                if not key_value:
                    continue
                if key_value not in by_key:
                    order.append(key_value)
                by_key[key_value] = _carry_tombstone(by_key.get(key_value), item)
            out["items"] = [by_key[k] for k in order]
            merged_sets[name] = out
        merged["entities"] = merged_sets

    by_triple: dict[str, dict] = {}
    triple_order: list[str] = []
    for rel in (old.get("relations") or []) + (new.get("relations") or []):
        if not isinstance(rel, dict):
            continue
        frm = str(rel.get("from", "")).strip().lower()
        to = str(rel.get("to", "")).strip().lower()
        if not frm or not to:
            continue
        triple = f"{frm}|{to}|{str(rel.get('type', 'related')).strip().lower()}"
        if triple not in by_triple:
            triple_order.append(triple)
        by_triple[triple] = _carry_tombstone(by_triple.get(triple), rel)
    if triple_order:
        merged["relations"] = [by_triple[t] for t in triple_order]

    return json.dumps(merged, ensure_ascii=False, sort_keys=True)


def merge_content(kind: str, existing: str, incoming: str) -> str:
    if kind == "map":
        return _merge_map(existing, incoming)
    if kind == "dataset":
        return _merge_dataset(existing, incoming)
    if kind == "model":
        return _merge_model(existing, incoming)
    return incoming


# ── Operations ───────────────────────────────────────────────────────────


def set_artifact(
    artifact_id: str,
    kind: str,
    content: str,
    title: Optional[str] = None,
    updated_by: str = "",
    replace: bool = False,
    actions: Optional[list] = None,
    queries: Optional[list] = None,
    category: Optional[str] = None,
) -> dict:
    """Upsert an artifact, merging per kind unless replace=True; appends a
    revision. Returns the stored artifact dict (the merged state).
    Raises ValueError on invalid input.

    ``actions`` is an optional list of action declarations (choice/toggle/
    delete/intent) for the artifact's native controls. Stored atomically
    with content; carried forward when a write omits it.

    ``queries`` is the read-side twin: declarations naming the registered
    query handlers the artifact's page may call (see ``artifact_queries``).
    Shape-checked here so a declaration that can never resolve is refused at
    write time rather than dead-buttoning the page; carried forward like
    ``actions``.

    ``category`` files the artifact in a folder: None carries the stored
    category forward, "" clears it.
    """
    artifact_id = (artifact_id or "").strip()
    kind = (kind or "").strip().lower()
    if not _ID_RE.match(artifact_id):
        raise ValueError(
            "artifact id must be 1-128 chars of [a-zA-Z0-9._-], starting alphanumeric"
        )
    if not kind:
        raise ValueError("artifact kind required")
    if len(content.encode("utf-8", errors="replace")) > MAX_CONTENT_BYTES:
        raise ValueError(f"content exceeds {MAX_CONTENT_BYTES} bytes")
    if queries is not None:
        from tui_gateway.artifact_queries import validate_declarations
        queries = validate_declarations(queries)

    with _lock:
        index = _read_json(_index_file(), {})
        existing = index.get(artifact_id)
        if existing is None and len(index) >= MAX_ARTIFACTS:
            raise ValueError(f"artifact cap reached ({MAX_ARTIFACTS})")

        if existing and not replace and existing.get("kind") == kind:
            content = merge_content(kind, existing.get("content", ""), content)

        # Carry existing actions forward when the caller doesn't supply new ones.
        stored_actions = actions if actions is not None else (existing or {}).get("actions")
        stored_queries = queries if queries is not None else (existing or {}).get("queries")
        if category is None:
            stored_category = (existing or {}).get("category") or ""
        else:
            stored_category = _resolve_category(index, category, skip_id=artifact_id)

        revisions = _read_json(_revisions_file(artifact_id), [])
        rev = (revisions[-1]["rev"] + 1) if revisions else 1

        stored: dict = {
            "id": artifact_id,
            "kind": kind,
            "title": (title or (existing or {}).get("title") or "").strip(),
            "content": content,
            "rev": rev,
            "updated_at": _now_iso(),
            "updated_by": updated_by or "",
        }
        if stored_actions is not None:
            stored["actions"] = stored_actions
        if stored_queries is not None:
            stored["queries"] = stored_queries
        if stored_category:
            stored["category"] = stored_category
        # Whether it is shared is the owner's standing decision about the artifact, not
        # part of a write: an edit carries it forward.
        if isinstance((existing or {}).get("share"), bool):
            stored["share"] = existing["share"]

        index[artifact_id] = stored
        _write_json(_index_file(), index)

        revisions.append(
            {
                "rev": rev,
                "content": content,
                "updated_at": stored["updated_at"],
                "updated_by": stored["updated_by"],
            }
        )
        if len(revisions) > MAX_REVISIONS:
            revisions = revisions[-MAX_REVISIONS:]
        _write_json(_revisions_file(artifact_id), revisions)
        return stored


def set_category(artifact_id: str, category: Optional[str]) -> Optional[dict]:
    """File an artifact under ``category`` ("" or None = uncategorized).

    Metadata only — no revision, no ``rev`` bump, ``updated_at`` untouched.
    Returns the stored artifact, or None when the id is unknown. Raises
    ValueError on an invalid category name.
    """
    artifact_id = (artifact_id or "").strip()
    with _lock:
        index = _read_json(_index_file(), {})
        stored = index.get(artifact_id)
        if stored is None:
            return None
        name = _resolve_category(index, category, skip_id=artifact_id)
        if (stored.get("category") or "") == name:
            return stored
        if name:
            stored["category"] = name
        else:
            stored.pop("category", None)
        _write_json(_index_file(), index)
        return stored


# ── Sharing ──────────────────────────────────────────────────────────────
# An artifact is private unless it is shared: because its folder (category) is
# a shared folder, or because it is marked shared itself. The mark on the
# artifact wins either way, so one item can be held back from a shared folder
# or shared out of a private one. Sharing is who may see and edit an artifact
# besides the gateway's owner (tui_gateway/sharing.py); it is metadata, like
# the category: no revision, ``rev`` and ``updated_at`` untouched.


def _shared_folders_file() -> Path:
    return _artifacts_dir() / "shared_folders.json"


def shared_folders() -> list[str]:
    """The folders whose artifacts are shared, by name."""
    names = _read_json(_shared_folders_file(), [])
    return sorted((n for n in names if isinstance(n, str) and n), key=str.casefold) if isinstance(names, list) else []


def set_folder_shared(category, shared: bool) -> list[str]:
    """Share a folder, or stop sharing it. Names match without case, as
    categories do. Returns the shared folders afterwards."""
    name = normalize_category(category)
    if not name:
        raise ValueError("a folder name is required")
    with _lock:
        kept = [n for n in shared_folders() if n.casefold() != name.casefold()]
        if shared:
            kept.append(name)
        _write_json(_shared_folders_file(), sorted(kept, key=str.casefold))
    return shared_folders()


def set_shared(artifact_id: str, shared: Optional[bool]) -> Optional[dict]:
    """Mark one artifact shared (True) or private (False) whatever its folder,
    or let it follow its folder again (None). Returns the stored artifact, or
    None when the id is unknown."""
    artifact_id = (artifact_id or "").strip()
    with _lock:
        index = _read_json(_index_file(), {})
        stored = index.get(artifact_id)
        if stored is None:
            return None
        if shared is None:
            stored.pop("share", None)
        else:
            stored["share"] = bool(shared)
        _write_json(_index_file(), index)
        return stored


def is_shared(artifact: Optional[dict], folders: Optional[list[str]] = None) -> bool:
    """Whether an artifact is shared: its own mark if it has one, else its folder's."""
    if not isinstance(artifact, dict):
        return False
    if isinstance(artifact.get("share"), bool):
        return artifact["share"]
    category = (artifact.get("category") or "").casefold()
    names = shared_folders() if folders is None else folders
    return bool(category) and any(n.casefold() == category for n in names)


def list_categories() -> list[dict]:
    """Every category in use with its artifact count, sorted by name."""
    with _lock:
        index = _read_json(_index_file(), {})
    counts: dict[str, int] = {}
    for artifact in index.values():
        name = artifact.get("category") or ""
        if name:
            counts[name] = counts.get(name, 0) + 1
    return [
        {"name": name, "count": counts[name]}
        for name in sorted(counts, key=str.casefold)
    ]


# `<a href="artifact:<id>">` in an `html` artifact is a link the client
# follows to another artifact. `artifact://<id>` is accepted too, since both
# spellings get written; a query or fragment after the id is ignored.
_LINK_RE = re.compile(
    r"""href\s*=\s*["']?artifact:(?://)?([a-zA-Z0-9][a-zA-Z0-9._-]{0,127})(?=["'\s>?#/]|$)""",
    re.IGNORECASE,
)


def linked_artifact_ids(content: str) -> list[str]:
    """Ids an HTML document links to, in first-seen order without repeats."""
    return list(dict.fromkeys(_LINK_RE.findall(content or "")))


def missing_links(artifact_id: str, content: str) -> list[str]:
    """Linked ids that name no stored artifact. A link to itself is not
    missing: it is a no-op in the client, not a dead end."""
    index = _read_json(_index_file(), {})
    return [
        target for target in linked_artifact_ids(content)
        if target != artifact_id and target not in index
    ]


def get_artifact(artifact_id: str) -> Optional[dict]:
    with _lock:
        return _read_json(_index_file(), {}).get((artifact_id or "").strip())


def list_artifacts(include_content: bool = False) -> list[dict]:
    """All artifacts, newest first. Content is stripped (list views) unless
    ``include_content`` — one index read for callers that must parse every
    document once, such as the dataflow-graph overlay reading ``maintainers``."""
    with _lock:
        index = _read_json(_index_file(), {})
    if include_content:
        summaries = [dict(artifact) for artifact in index.values()]
    else:
        summaries = [
            {key: value for key, value in artifact.items() if key != "content"}
            for artifact in index.values()
        ]
    summaries.sort(key=lambda a: a.get("updated_at", ""), reverse=True)
    return summaries


def list_revisions(artifact_id: str) -> list[dict]:
    """Revision metadata (no content), newest first."""
    with _lock:
        revisions = _read_json(_revisions_file((artifact_id or "").strip()), [])
    return [
        {key: value for key, value in revision.items() if key != "content"}
        for revision in reversed(revisions)
    ]


def get_revision(artifact_id: str, rev: int) -> Optional[dict]:
    with _lock:
        revisions = _read_json(_revisions_file((artifact_id or "").strip()), [])
    for revision in revisions:
        if revision.get("rev") == rev:
            return revision
    return None


def delete_artifact(artifact_id: str) -> bool:
    artifact_id = (artifact_id or "").strip()
    with _lock:
        index = _read_json(_index_file(), {})
        if artifact_id not in index:
            return False
        del index[artifact_id]
        _write_json(_index_file(), index)
        try:
            _revisions_file(artifact_id).unlink(missing_ok=True)
        except OSError:
            pass
    from tui_gateway.artifact_comments import delete_all_comments

    try:
        delete_all_comments(artifact_id)
    except (OSError, ValueError):
        pass
    return True
