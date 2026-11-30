"""Living-artifact store: upsert/merge/revisions/caps against a temp
HERMES_HOME, plus the agent tool's read-before-write surface."""

import json

import pytest


@pytest.fixture()
def artifact_home(tmp_path, monkeypatch):
    # get_hermes_home() reads HERMES_HOME live — no cache to reset.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    return tmp_path


def test_set_get_roundtrip_and_revisions(artifact_home):
    from tui_gateway import artifact_store as store

    first = store.set_artifact(
        "clients", "table", "| name |\n| Acme |", title="Client List", updated_by="test"
    )
    assert first["rev"] == 1
    assert first["title"] == "Client List"

    second = store.set_artifact("clients", "table", "| name |\n| Acme |\n| Foo |")
    assert second["rev"] == 2
    assert second["title"] == "Client List"  # title survives an untitled update

    fetched = store.get_artifact("clients")
    assert fetched["content"].endswith("| Foo |")

    revisions = store.list_revisions("clients")
    assert [r["rev"] for r in revisions] == [2, 1]  # newest first
    assert all("content" not in r for r in revisions)

    old = store.get_revision("clients", 1)
    assert old["content"] == "| name |\n| Acme |"


def test_map_merge_unions_markers_by_label(artifact_home):
    from tui_gateway import artifact_store as store

    store.set_artifact(
        "bkk",
        "map",
        json.dumps({
            "title": "BKK",
            "markers": [
                {"lat": 13.72, "lon": 100.58, "label": "Ekkamai loft", "group": "shortlist"},
                {"lat": 13.73, "lon": 100.56, "label": "Thonglor 2BR", "group": "viewed"},
            ],
        }),
    )
    merged = store.set_artifact(
        "bkk",
        "map",
        json.dumps({
            "markers": [
                {"lat": 13.72, "lon": 100.58, "label": "Ekkamai loft", "group": "rejected"},
                {"lat": 13.74, "lon": 100.54, "label": "Ari studio", "group": "shortlist"},
            ],
        }),
    )
    markers = json.loads(merged["content"])["markers"]
    assert len(markers) == 3  # union, not replace
    ekkamai = next(m for m in markers if m["label"] == "Ekkamai loft")
    assert ekkamai["group"] == "rejected"  # incoming wins
    assert json.loads(merged["content"])["title"] == "BKK"  # carried over

    # replace=True skips the merge entirely.
    replaced = store.set_artifact(
        "bkk", "map", json.dumps({"markers": [{"lat": 1, "lon": 2, "label": "only"}]}),
        replace=True,
    )
    assert len(json.loads(replaced["content"])["markers"]) == 1


def test_non_map_kinds_replace_wholesale(artifact_home):
    from tui_gateway import artifact_store as store

    store.set_artifact("spend", "chart", '{"series": [1]}')
    updated = store.set_artifact("spend", "chart", '{"series": [1, 2]}')
    assert updated["content"] == '{"series": [1, 2]}'


def test_validation_and_caps(artifact_home):
    from tui_gateway import artifact_store as store

    with pytest.raises(ValueError):
        store.set_artifact("", "map", "{}")
    with pytest.raises(ValueError):
        store.set_artifact("bad id with spaces", "map", "{}")
    with pytest.raises(ValueError):
        store.set_artifact("ok", "", "{}")
    with pytest.raises(ValueError):
        store.set_artifact("big", "markdown", "x" * (store.MAX_CONTENT_BYTES + 1))

    # Revision cap: rev numbers keep increasing, list is bounded.
    for i in range(store.MAX_REVISIONS + 5):
        store.set_artifact("hot", "markdown", f"v{i}")
    revisions = store.list_revisions("hot")
    assert len(revisions) == store.MAX_REVISIONS
    assert revisions[0]["rev"] == store.MAX_REVISIONS + 5


def test_delete_removes_artifact_and_revisions(artifact_home):
    from tui_gateway import artifact_store as store

    store.set_artifact("gone", "markdown", "body")
    assert store.delete_artifact("gone") is True
    assert store.get_artifact("gone") is None
    assert store.list_revisions("gone") == []
    assert store.delete_artifact("gone") is False


def test_agent_tool_surface(artifact_home):
    import json as _json

    from tools.artifact_tool import ARTIFACT_SCHEMA, artifact_tool as _raw_tool

    def artifact_tool(**kwargs):
        # The registry contract requires tools to return STRINGS — pin the
        # type here (a raw dict is rejected as tool_result_contract at
        # dispatch, which broke every artifact call in production).
        result = _raw_tool(**kwargs)
        assert isinstance(result, str), f"tool must return str, got {type(result).__name__}"
        return _json.loads(result)

    # set → get read-before-write loop
    result = artifact_tool(
        action="set", id="clients", kind="table",
        content="| name |\n| Acme |", title="Clients", session_id="s1",
    )
    assert result["success"] is True
    assert result["artifact"]["updated_by"] == "agent:s1"
    assert "content" not in result["artifact"]  # summaries keep tool results small

    fetched = artifact_tool(action="get", id="clients")
    assert fetched["success"] is True
    assert "Acme" in fetched["artifact"]["content"]

    listing = artifact_tool(action="list")
    assert listing["success"] is True
    assert listing["artifacts"][0]["id"] == "clients"

    revs = artifact_tool(action="revisions", id="clients")
    assert revs["success"] is True and len(revs["revisions"]) == 1

    # html is an accepted kind; content is a raw HTML document (not JSON) and
    # replaces wholesale (no per-kind merge).
    html_doc = "<!doctype html><h1>Report</h1><p>Q3 up 12%</p>"
    html_set = artifact_tool(
        action="set", id="q3-report", kind="html",
        content=html_doc, title="Q3 Report", session_id="s1",
    )
    assert html_set["success"] is True
    assert html_set["artifact"]["kind"] == "html"
    html_get = artifact_tool(action="get", id="q3-report")
    assert html_get["artifact"]["content"] == html_doc

    # Bad kind is a tool error, not an exception.
    bad = artifact_tool(action="set", id="x", kind="hologram", content="{}")
    assert bad["success"] is False and "kind" in bad["error"]

    missing = artifact_tool(action="get", id="nope")
    assert missing["success"] is False

    description = ARTIFACT_SCHEMA["description"]
    assert '"type": "markdown"' in description
    assert '"type": "kanban"' in description
    assert '"column": "status"' in description


def test_agent_tool_actions_declarations(artifact_home):
    """The agent tool's `actions` param (JSON string) reaches the store —
    the declarations that make intent buttons resolvable, stored alongside
    content, never inside it."""
    import json as _json

    from tools.artifact_tool import artifact_tool as _raw_tool

    def artifact_tool(**kwargs):
        return _json.loads(_raw_tool(**kwargs))

    declarations = [{
        "type": "intent", "id": "inspect-cron", "label": "Inspect",
        "intent": "artifact.refresh", "presentation": {"role": "normal"},
    }]
    html_doc = (
        '<!doctype html><button data-hermes-binding="inspect-cron" '
        'data-hermes-entity="job-1">Inspect</button>'
    )
    result = artifact_tool(
        action="set", id="cron-panel", kind="html", content=html_doc,
        actions=_json.dumps(declarations), session_id="s1",
    )
    assert result["success"] is True

    fetched = artifact_tool(action="get", id="cron-panel")
    assert fetched["artifact"]["actions"] == declarations
    # Content stays raw HTML — declarations never leak into the body.
    assert fetched["artifact"]["content"] == html_doc

    # A write that omits actions carries the stored declarations forward.
    result = artifact_tool(
        action="set", id="cron-panel", kind="html",
        content=html_doc + "<!-- v2 -->", session_id="s1",
    )
    assert result["success"] is True
    fetched = artifact_tool(action="get", id="cron-panel")
    assert fetched["artifact"]["actions"] == declarations

    # Invalid JSON is a tool error, not a silent drop (a dropped
    # declaration would dead-button the artifact with no signal).
    bad = artifact_tool(
        action="set", id="cron-panel", kind="html", content=html_doc,
        actions="not json",
    )
    assert bad["success"] is False and "actions" in bad["error"]

    # A JSON value that isn't an array is rejected the same way.
    bad = artifact_tool(
        action="set", id="cron-panel", kind="html", content=html_doc,
        actions='{"type": "intent"}',
    )
    assert bad["success"] is False and "actions" in bad["error"]


def test_dataset_merge_unions_rows_by_key(artifact_home):
    from tui_gateway import artifact_store as store

    store.set_artifact(
        "contributors",
        "dataset",
        json.dumps({
            "key": "login",
            "columns": ["login", "name", "commits"],
            "rows": [
                {"login": "greg", "name": "Greg", "commits": 41},
                {"login": "0xclandestine", "name": "0xClandestine", "commits": 12},
            ],
        }),
        title="Darkbloom Contributors",
    )
    merged = store.set_artifact(
        "contributors",
        "dataset",
        json.dumps({
            "rows": [
                {"login": "greg", "name": "Greg", "commits": 44},
                {"login": "newperson", "name": "New Person", "commits": 1},
            ],
        }),
    )
    body = json.loads(merged["content"])
    rows = {r["login"]: r for r in body["rows"]}
    assert len(rows) == 3                       # union, not replace
    assert rows["greg"]["commits"] == 44        # incoming wins
    assert rows["0xclandestine"]["commits"] == 12  # untouched rows survive
    assert body["key"] == "login"               # key carried over
    assert body["columns"] == ["login", "name", "commits"]

    # Keyless rows are dropped, not crashed on.
    weird = store.set_artifact(
        "contributors", "dataset",
        json.dumps({"rows": [{"name": "no login"}]}),
    )
    assert len(json.loads(weird["content"])["rows"]) == 3


def test_tombstones_survive_merge(artifact_home):
    """A user-deleted entry (_deleted: true, set from the app) must not be
    resurrected by an agent re-emitting the same row/marker without the
    flag; an explicit _deleted (true/false) on the incoming entry wins."""
    from tui_gateway import artifact_store as store

    store.set_artifact(
        "confs", "dataset",
        json.dumps({
            "key": "name",
            "rows": [
                {"name": "Acme Conf", "_deleted": True},
                {"name": "Other Conf", "status": "going"},
            ],
        }),
    )
    merged = store.set_artifact(
        "confs", "dataset",
        json.dumps({"rows": [
            {"name": "Acme Conf", "status": "found again"},   # no _deleted → stays dead
            {"name": "Third Conf"},
        ]}),
    )
    rows = {r["name"]: r for r in json.loads(merged["content"])["rows"]}
    assert rows["Acme Conf"]["_deleted"] is True
    assert rows["Acme Conf"]["status"] == "found again"   # fields still merge
    assert "Third Conf" in rows

    # Explicit un-delete wins.
    revived = store.set_artifact(
        "confs", "dataset",
        json.dumps({"rows": [{"name": "Acme Conf", "_deleted": False}]}),
    )
    rows = {r["name"]: r for r in json.loads(revived["content"])["rows"]}
    assert rows["Acme Conf"]["_deleted"] is False


def test_map_marker_tombstones_survive_merge(artifact_home):
    from tui_gateway import artifact_store as store

    store.set_artifact(
        "apts", "map",
        json.dumps({"markers": [
            {"lat": 1.0, "lon": 2.0, "label": "gone", "_deleted": True},
        ]}),
    )
    merged = store.set_artifact(
        "apts", "map",
        json.dumps({"markers": [
            {"lat": 1.0, "lon": 2.0, "label": "gone", "note": "re-listed"},
            {"lat": 3.0, "lon": 4.0, "label": "new"},
        ]}),
    )
    markers = {m["label"]: m for m in json.loads(merged["content"])["markers"]}
    assert markers["gone"]["_deleted"] is True
    assert "new" in markers


def test_model_merge_entity_sets_relations_tombstones(artifact_home):
    """Ensemble models: per-set union by key with tombstone carry, untouched
    sets survive a partial update, relations dedupe by (from, to, type)."""
    from tui_gateway import artifact_store as store

    store.set_artifact(
        "bkk-life", "model",
        json.dumps({
            "entities": {
                "apartments": {"key": "name", "items": [
                    {"name": "A", "_deleted": True},
                    {"name": "B", "status": "viewed"},
                ]},
                "gyms": {"key": "name", "items": [{"name": "Felix"}]},
            },
            "relations": [{"from": "apartments/B", "to": "gyms/Felix", "type": "walkable"}],
            "views": [
                {"type": "markdown", "text": "## Current work"},
                {
                    "type": "kanban",
                    "entities": ["apartments"],
                    "column": "status",
                    "columns": ["interested", "viewed", "ruled out"],
                },
            ],
        }),
    )
    merged = store.set_artifact(
        "bkk-life", "model",
        json.dumps({
            "entities": {"apartments": {"key": "name", "items": [
                {"name": "A", "rent": 999},          # no _deleted → stays dead
                {"name": "C"},
            ]}},
            "relations": [
                {"from": "apartments/B", "to": "gyms/Felix", "type": "walkable", "note": "8 min"},
                {"from": "apartments/C", "to": "gyms/Felix", "type": "walkable"},
            ],
        }),
    )
    body = json.loads(merged["content"])
    apartments = {i["name"]: i for i in body["entities"]["apartments"]["items"]}
    assert apartments["A"]["_deleted"] is True       # tombstone carried
    assert apartments["A"]["rent"] == 999            # fields still merge
    assert "B" in apartments and "C" in apartments
    assert "gyms" in body["entities"]                # untouched set survives
    assert [view["type"] for view in body["views"]] == ["markdown", "kanban"]
    assert body["views"][1]["column"] == "status"
    rels = body["relations"]
    assert len(rels) == 2                            # triple-deduped
    assert any(r.get("note") == "8 min" for r in rels)  # incoming wins field-wise


def test_category_is_carried_forward_and_cleared(artifact_home):
    from tui_gateway import artifact_store as store

    first = store.set_artifact("notes", "markdown", "# v1", category="  Deep   Research ")
    assert first["category"] == "Deep Research"  # whitespace normalized

    second = store.set_artifact("notes", "markdown", "# v2")
    assert second["category"] == "Deep Research"  # omitted = carried forward

    cleared = store.set_artifact("notes", "markdown", "# v3", category="")
    assert "category" not in cleared

    summaries = store.list_artifacts()
    assert "category" not in summaries[0]


def test_categorize_is_metadata_only(artifact_home):
    from tui_gateway import artifact_store as store

    created = store.set_artifact("trip", "markdown", "# Lisbon")
    filed = store.set_category("trip", "Travel")
    assert filed["category"] == "Travel"
    assert filed["rev"] == created["rev"]
    assert filed["updated_at"] == created["updated_at"]
    assert [r["rev"] for r in store.list_revisions("trip")] == [1]  # no new revision
    assert store.list_artifacts()[0]["category"] == "Travel"  # list summaries carry it

    unfiled = store.set_category("trip", "")
    assert "category" not in unfiled
    assert store.set_category("missing", "Travel") is None


def test_category_adopts_existing_spelling_and_validates(artifact_home):
    from tui_gateway import artifact_store as store

    store.set_artifact("a", "markdown", "a", category="Research")
    store.set_artifact("b", "markdown", "b", category="research")
    store.set_artifact("c", "markdown", "c")
    store.set_category("c", "RESEARCH")
    assert store.list_categories() == [{"name": "Research", "count": 3}]

    # The only member of a folder may respell it.
    store.set_artifact("solo", "markdown", "s", category="travel")
    assert store.set_category("solo", "Travel")["category"] == "Travel"

    with pytest.raises(ValueError):
        store.set_category("a", "x" * 65)
    with pytest.raises(ValueError):
        store.set_category("a", "bad\x07name")
    with pytest.raises(ValueError):
        store.set_artifact("a", "markdown", "a", category=7)


def test_agent_tool_category_surface(artifact_home):
    from tools.artifact_tool import artifact_tool

    made = json.loads(artifact_tool(
        "set", id="plan", kind="markdown", content="# plan", category="Work"
    ))
    assert made["artifact"]["category"] == "Work"

    kept = json.loads(artifact_tool("set", id="plan", kind="markdown", content="# plan v2"))
    assert kept["artifact"]["category"] == "Work"

    moved = json.loads(artifact_tool("categorize", id="plan", category="Personal"))
    assert moved["success"] and moved["artifact"]["category"] == "Personal"
    assert moved["artifact"]["rev"] == kept["artifact"]["rev"]
    assert "content" not in moved["artifact"]

    listed = json.loads(artifact_tool("list"))
    assert listed["artifacts"][0]["category"] == "Personal"

    unfiled = json.loads(artifact_tool("categorize", id="plan", category=""))
    assert "category" not in unfiled["artifact"]

    missing = json.loads(artifact_tool("categorize", id="nope", category="Work"))
    assert missing["success"] is False


def test_links_between_html_artifacts_are_read_from_anchor_hrefs(artifact_home):
    from tui_gateway import artifact_store as store

    html = (
        '<a href="artifact:q3-report">Q3</a> <a href=\'artifact://team.roster#top\'>Team</a> '
        '<a HREF="artifact:q3-report?x=1">again</a> <a href="https://example.com/artifact:nope">web</a> '
        '<a href="artifact:-bad">bad id</a> <p>artifact:prose is not a link</p>'
    )
    assert store.linked_artifact_ids(html) == ["q3-report", "team.roster"]
    assert store.linked_artifact_ids("") == []


def test_agent_tool_reports_links_to_artifacts_that_do_not_exist(artifact_home):
    from tools.artifact_tool import artifact_tool

    def tool(**kwargs):
        return json.loads(artifact_tool(**kwargs))

    index = '<a href="artifact:index">home</a> <a href="artifact:page-one">One</a> <a href="artifact:page-two">Two</a>'
    assert tool(action="set", id="index", kind="html", content=index)["missing_links"] == ["page-one", "page-two"]

    assert "missing_links" not in tool(
        action="set", id="page-one", kind="html", content='<a href="artifact:index">Back</a>'
    )
    assert tool(action="set", id="index", kind="html", content=index)["missing_links"] == ["page-two"]

    # Only html is rendered as a document whose anchors the client follows.
    assert "missing_links" not in tool(
        action="set", id="notes", kind="markdown", content='<a href="artifact:nowhere">x</a>'
    )
