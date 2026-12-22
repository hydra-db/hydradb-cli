"""Tier 1: the real ``hydradb`` binary against a real HydraDB API.

Skipped unless ``HYDRADB_E2E=1``. The ``world`` fixture seeds everything once and waits
for indexing once; every scenario after that only reads what was seeded, or writes to
something seeded for it alone.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.e2e.harness import CONNECTOR_METADATA, Run, e2e_name, run_cli
from tests.e2e.live.conftest import GRAPH_PEOPLE, T_K1, T_K2, T_M1, T_M2, World
from tests.e2e.live.scenario import scenario

pytestmark = pytest.mark.live

MISSING_ID = "e2e-missing-id-0000"
MISSING_CONNECTOR = "conn_e2e_missing_0000000000"


def _ok(run: Run) -> Run:
    assert run.code == 0, run.describe()
    assert "Traceback" not in run.output, run.describe()
    return run


def _refused(run: Run, *needles: str) -> Run:
    assert run.code != 0, run.describe()
    assert "Traceback" not in run.output, run.describe()
    for needle in needles:
        assert needle.lower() in run.output.lower(), run.describe()
    return run


def _warns(run: Run, old: str) -> None:
    assert f"'{old}' is deprecated" in run.stderr, run.describe()


def _flat(text: str) -> str:
    """Human output with Rich's wrapping and box borders removed."""
    return re.sub(r"[\s│┃╭╮╰╯─━]", "", text)


def _stored_text(inspect_body: dict) -> str:
    """Knowledge text comes back inside the stored JSON document; memory text comes back as is."""
    content = inspect_body["content"]
    try:
        return json.loads(content)["content"]["text"]
    except (ValueError, KeyError, TypeError):
        return content


def _chunk_ids(body: dict) -> set[str]:
    return {c.get("source_id") or c.get("id") for c in body.get("chunks") or []}


def _sources(run: Run) -> dict[str, dict]:
    body = run.json()
    return {(s.get("id") or s.get("memory_id")): s for s in body.get("sources") or body.get("user_memories") or []}


# ── ingest ───────────────────────────────────────────────────────────────────


@scenario("ingest.knowledge.text", "ingest")
def test_ingest_knowledge_text(world: World):
    body = _ok(world.seeds["k1"]).json()
    assert [r["id"] for r in body["results"]] == ["e2e-k1"]
    assert body["success_count"] == 1 and body["failed_count"] == 0
    assert world.statuses["k1"] == "completed"


@scenario("ingest.memory.text", "ingest")
def test_ingest_memory_text(world: World):
    body = _ok(world.seeds["m1"]).json()
    assert [r["id"] for r in body["results"]] == ["e2e-m1"]
    assert body["results"][0]["title"] == "Grace tabs"
    assert world.statuses["m1"] == "completed"


@scenario("ingest.knowledge.file", "ingest")
def test_ingest_knowledge_file(world: World):
    body = _ok(world.seeds["f1"]).json()
    assert body["success_count"] == 1 and body["results"][0]["filename"] == "falcon-plan.md"
    assert world.statuses["f1"] == "completed"


@scenario("ingest.alias.knowledge_upload_text", "knowledge upload-text")
def test_ingest_alias_knowledge_upload_text(world: World):
    run = _ok(world.seeds["k2"])
    _warns(run, "knowledge upload-text")
    assert "Source ID: e2e-k2" in run.stdout
    assert world.statuses["k2"] == "completed"


@scenario("ingest.alias.memories_add", "memories add")
def test_ingest_alias_memories_add(world: World):
    run = _ok(world.seeds["m2"])
    _warns(run, "memories add")
    assert [r["id"] for r in run.json()["results"]] == ["e2e-m2"]
    assert world.statuses["m2"] == "completed"


@scenario("ingest.alias.knowledge_upload", "knowledge upload")
def test_ingest_alias_knowledge_upload(world: World):
    run = _ok(world.seeds["f2"])
    _warns(run, "knowledge upload")
    assert run.json()["results"][0]["filename"] == "heron-runbook.md"
    assert world.statuses["f2"] == "completed"


# ── status ───────────────────────────────────────────────────────────────────


@scenario("status.terminal", "verify")
def test_status_terminal(world: World):
    ids = [world.ids[n] for n in ("k1", "m1", "f1", "wide")]
    body = _ok(world.cli_json("verify", *ids)).json()
    assert {s["id"]: s["indexing_status"] for s in body["statuses"]} == dict.fromkeys(ids, "completed")
    human = _ok(world.cli("verify", *ids))
    for sid in ids:
        assert re.search(rf"{re.escape(sid)}\s.*indexed", human.stdout), human.stdout


@scenario("status.alias.knowledge_verify", "knowledge verify")
def test_status_alias_knowledge_verify(world: World):
    run = _ok(world.cli_json("knowledge", "verify", "e2e-k2"))
    _warns(run, "knowledge verify")
    assert run.json()["statuses"][0]["indexing_status"] == "completed"


# ── list ─────────────────────────────────────────────────────────────────────


@scenario("list.knowledge", "list")
def test_list_knowledge(world: World):
    sources = _sources(_ok(world.cli_json("list", "--kind", "knowledge", "--page-size", "100")))
    assert sources["e2e-k1"]["title"] == "Zephyr ownership"
    assert sources["e2e-k2"]["title"] == "Kestrel cache"
    assert sources[world.ids["f1"]]["title"] == "falcon-plan.md"
    human = _ok(world.cli("list", "--kind", "knowledge", "--page-size", "100"))
    for sid, title in (("e2e-k1", "Zephyr ownership"), ("e2e-k2", "Kestrel cache")):
        assert re.search(rf"{re.escape(sid)}\s+│\s+{re.escape(title)}", human.stdout), human.stdout


@scenario("list.memory", "list")
def test_list_memory(world: World):
    sources = _sources(_ok(world.cli_json("list", "--kind", "memory")))
    assert sources["e2e-m1"]["title"] == "Grace tabs"
    assert "e2e-m2" in sources
    human = _ok(world.cli("list", "--kind", "memory"))
    assert "e2e-m1" in human.stdout and "Grace tabs" in human.stdout


@scenario("list.additional_metadata.round_trip", "list")
def test_list_additional_metadata_round_trip(world: World):
    sources = _sources(_ok(world.cli_json("list", "--kind", "knowledge", "--page-size", "100")))
    assert sources["e2e-wide"]["additional_metadata"] == CONNECTOR_METADATA


@scenario("list.additional_metadata.human", "list")
def test_list_additional_metadata_human(world: World):
    human = _ok(world.cli("list", "--kind", "knowledge", "--page-size", "100"))
    shown = all(key in human.stdout for key in CONNECTOR_METADATA)
    assert shown or re.search(r"-o json|--output json|metadata (hidden|omitted)", human.stdout), human.stdout


@scenario("list.alias.fetch_sources", "fetch sources")
def test_list_alias_fetch_sources(world: World):
    run = _ok(world.cli_json("fetch", "sources", "--kind", "sources"))
    _warns(run, "fetch sources")
    assert "e2e-k1" in _sources(run)


@scenario("list.alias.memories_list", "memories list")
def test_list_alias_memories_list(world: World):
    run = _ok(world.cli_json("memories", "list"))
    _warns(run, "memories list")
    assert "e2e-m1" in _sources(run)


# ── inspect ──────────────────────────────────────────────────────────────────


@scenario("inspect.content", "inspect")
def test_inspect_content(world: World):
    knowledge = _ok(world.cli_json("inspect", "e2e-k1")).json()
    assert knowledge["id"] == "e2e-k1" and _stored_text(knowledge) == T_K1
    memory = _ok(world.cli_json("inspect", "e2e-m1")).json()
    assert memory["content"] == T_M1
    human = _ok(world.cli("inspect", "e2e-m1"))
    assert T_M1 in human.stdout


@scenario("inspect.additional_metadata", "inspect")
def test_inspect_additional_metadata(world: World):
    body = _ok(world.cli_json("inspect", "e2e-wide")).json()
    assert json.loads(body["content"])["document_metadata"] == CONNECTOR_METADATA
    human = _flat(_ok(world.cli("inspect", "e2e-wide")).stdout)
    for key, value in CONNECTOR_METADATA.items():
        assert key in human and _flat(json.dumps(value)) in human, key


@scenario("inspect.file.url", "inspect")
def test_inspect_file_url(world: World):
    body = _ok(world.cli_json("inspect", world.ids["f1"], "--mode", "both")).json()
    assert body["presigned_url"].startswith("https://")
    assert "falcon migration" in (body.get("content") or "")


@scenario("inspect.alias.fetch_content", "fetch content")
def test_inspect_alias_fetch_content(world: World):
    run = _ok(world.cli_json("fetch", "content", "e2e-k2"))
    _warns(run, "fetch content")
    assert _stored_text(run.json()) == T_K2


@scenario("inspect.missing", "inspect")
def test_inspect_missing(world: World):
    run = _refused(world.cli_json("inspect", MISSING_ID), MISSING_ID)
    assert run.error_json()["success"] is False


# ── query and feedback ───────────────────────────────────────────────────────


@scenario("query.knowledge", "query")
def test_query_knowledge(world: World):
    body = _ok(world.cli_json("query", "Who owns the zephyr ledger?", "--kind", "knowledge")).json()
    assert "e2e-k1" in _chunk_ids(body)
    assert re.fullmatch(r"[0-9a-f-]{36}", body["request_id"])
    human = _ok(world.cli("query", "Who owns the zephyr ledger?", "--kind", "knowledge"))
    assert re.search(r"Found \d+ result", human.stdout) and "request_id:" in human.stdout


@scenario("query.memory", "query")
def test_query_memory(world: World):
    body = _ok(world.cli_json("query", "Does Grace prefer tabs or spaces?", "--kind", "memory")).json()
    assert body.get("request_id")
    assert body.get("chunks"), body


@scenario("query.operator", "query")
def test_query_operator(world: World):
    body = _ok(world.cli_json("query", "kestrel cache", "--kind", "knowledge", "--operator", "and")).json()
    assert "e2e-k2" in _chunk_ids(body)


@scenario("query.title.results", "query")
def test_query_title_results(world: World):
    body = _ok(world.cli_json("query", "ledger", "--kind", "knowledge", "--title", "Zephyr ownership")).json()
    assert _chunk_ids(body) == {"e2e-k1"}


@scenario("query.title.request_id", "query")
def test_query_title_request_id(world: World):
    body = _ok(world.cli_json("query", "ledger", "--kind", "knowledge", "--title", "Zephyr ownership")).json()
    assert body.get("request_id"), body.keys()


@scenario("query.alias.recall_full", "recall full")
def test_query_alias_recall_full(world: World):
    run = _ok(world.cli_json("recall", "full", "Who owns the zephyr ledger?"))
    _warns(run, "recall full")
    assert "e2e-k1" in _chunk_ids(run.json())


@scenario("query.alias.recall_preferences", "recall preferences")
def test_query_alias_recall_preferences(world: World):
    run = _ok(world.cli_json("recall", "preferences", "When does Linus review pull requests?"))
    _warns(run, "recall preferences")
    assert run.json().get("chunks")


@scenario("query.alias.recall_keyword", "recall keyword")
def test_query_alias_recall_keyword(world: World):
    run = _ok(world.cli_json("recall", "keyword", "kestrel", "--operator", "or", "--search-mode", "sources"))
    _warns(run, "recall keyword")
    assert "e2e-k2" in _chunk_ids(run.json())


@scenario("feedback.submit", "feedback")
def test_feedback_submit(world: World):
    request_id = _ok(world.cli_json("query", "zephyr ledger owner", "--kind", "knowledge")).json()["request_id"]
    body = _ok(
        world.cli_json(
            "feedback", request_id, "-f", "e2e: found the owner", "--rating", "positive",
            "--ground-truth-source-id", "e2e-k1",
        )
    ).json()  # fmt: skip
    assert body["recorded"] is True and body["request_id"] == request_id
    human = _ok(world.cli("feedback", request_id, "-f", "e2e: second opinion", "--source", "agent"))
    assert f"Feedback recorded for request {request_id}" in human.stdout


# ── graph of an item ─────────────────────────────────────────────────────────


@scenario("relations.item", "relations")
def test_relations_item(world: World):
    body = _ok(world.cli_json("relations", "e2e-k1")).json()
    assert isinstance(body.get("relations"), list)
    _ok(world.cli("relations", "e2e-k1"))


@scenario("relations.alias.fetch_relations", "fetch relations")
def test_relations_alias_fetch_relations(world: World):
    run = _ok(world.cli_json("fetch", "relations", "e2e-k1", "--is-knowledge"))
    _warns(run, "fetch relations")
    assert isinstance(run.json().get("relations"), list)


@scenario("subgraph.item", "subgraph")
def test_subgraph_item(world: World):
    body = _ok(world.cli_json("subgraph", "e2e-k1", "--depth", "2")).json()
    assert body["seed_source_id"] == "e2e-k1"
    assert {(m["source_id"], m["depth"]) for m in body["sources"]} >= {("e2e-k1", 0)}
    human = _ok(world.cli("subgraph", "e2e-k1"))
    assert "e2e-k1" in human.stdout


@scenario("subgraph.missing", "subgraph")
def test_subgraph_missing(world: World):
    body = _ok(world.cli_json("subgraph", MISSING_ID)).json()
    assert body["sources"] == []
    assert "no subgraph" in _ok(world.cli("subgraph", MISSING_ID)).stdout


# ── delete ───────────────────────────────────────────────────────────────────


def _gone(world: World, sid: str, kind: str) -> bool:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if sid not in _sources(_ok(world.cli_json("list", "--kind", kind, "--page-size", "100"))):
            return True
        time.sleep(3)
    return False


@scenario("delete.item", "delete")
def test_delete_item(world: World):
    _ok(world.cli_json("delete", "e2e-kdel", "-y"))
    assert _gone(world, "e2e-kdel", "knowledge")


@scenario("delete.alias.knowledge_delete", "knowledge delete")
def test_delete_alias_knowledge_delete(world: World):
    run = _ok(world.cli("knowledge", "delete", "e2e-kdel2", "-y"))
    _warns(run, "knowledge delete")
    assert _gone(world, "e2e-kdel2", "knowledge")


@scenario("delete.alias.memories_delete", "memories delete")
def test_delete_alias_memories_delete(world: World):
    run = _ok(world.cli_json("memories", "delete", "e2e-mdel", "-y"))
    _warns(run, "memories delete")
    assert _gone(world, "e2e-mdel", "memory")


@scenario("delete.missing", "delete")
def test_delete_missing(world: World):
    run = _refused(world.cli_json("delete", MISSING_ID, "-y"), "nothing deleted")
    assert run.error_json()["success"] is False


# ── databases ────────────────────────────────────────────────────────────────


def _database_names(world: World) -> list[str]:
    return _ok(world.cli_json("database", "list", database=None)).json()["databases"]


@scenario("database.lifecycle", "database create", "database readiness", "database delete")
def test_database_lifecycle(world: World):
    name = world.lifecycle_databases["canonical"]
    created = _ok(world.seeds["lifecycle.canonical"]).json()
    assert created["database"] == name and created["status"] == "accepted"
    # A database this new may still be provisioning: readiness exits 3 then (OSS-110).
    run = world.cli_json("database", "readiness", name, database=None)
    readiness = run.json()
    assert readiness["database"] == name and "ready_for_ingestion" in readiness["infra"], run.describe()
    assert run.code == (0 if readiness["infra"]["ready_for_ingestion"] is True else 3), run.describe()
    assert name in _database_names(world)
    deleted = _ok(world.cli_json("database", "delete", name, "-y", database=None)).json()
    assert deleted["database"] == name and deleted["status"] == "deletion_scheduled"
    assert name not in _database_names(world)


@scenario("database.alias.tenant_lifecycle", "tenant create", "tenant delete")
def test_database_alias_tenant_lifecycle(world: World):
    name = world.lifecycle_databases["alias"]
    created = _ok(world.seeds["lifecycle.alias"])
    _warns(created, "tenant create")
    assert f"Database {name} created" in created.stdout
    deleted = _ok(world.cli("tenant", "delete", name, "-y", database=None))
    _warns(deleted, "tenant delete")
    assert name not in _database_names(world)


@scenario("database.list", "database list")
def test_database_list(world: World):
    assert world.database in _database_names(world)
    assert world.database in _ok(world.cli("database", "list", database=None)).stdout


@scenario("database.readiness", "database readiness")
def test_database_readiness(world: World):
    body = _ok(world.cli_json("database", "readiness")).json()
    assert body["infra"]["ready_for_ingestion"] is True
    assert "ready" in _ok(world.cli("database", "readiness")).stdout


@scenario("database.stats", "database stats")
def test_database_stats(world: World):
    body = _ok(world.cli_json("database", "stats")).json()
    assert body["database"] == world.database
    assert body["knowledge_collection"]["row_count"] >= 1 and body["memory_collection"]["row_count"] >= 1, body
    _ok(world.cli("database", "stats"))


@scenario("database.monitor", "database monitor")
def test_database_monitor(world: World):
    body = _ok(world.cli_json("database", "monitor")).json()
    assert body["database"] == world.database and body["readiness"]["infra"]["ready_for_ingestion"] is True
    assert "ready_for_ingestion" in _ok(world.cli("database", "monitor")).stdout


@scenario("database.alias.tenant_monitor", "tenant monitor")
def test_database_alias_tenant_monitor(world: World):
    run = _ok(world.cli_json("tenant", "monitor"))
    _warns(run, "tenant monitor")
    assert run.json()["database"] == world.database


@scenario("database.collections", "database collections")
def test_database_collections(world: World):
    body = _ok(world.cli_json("database", "collections")).json()
    assert "e2e-extra" in body["collections"]
    assert "e2e-extra" in _ok(world.cli("database", "collections")).stdout


@scenario("database.alias.tenant_list_sub_tenants", "tenant list-sub-tenants")
def test_database_alias_tenant_list_sub_tenants(world: World):
    run = _ok(world.cli_json("tenant", "list-sub-tenants"))
    _warns(run, "tenant list-sub-tenants")
    assert "e2e-extra" in run.json()["collections"]


@scenario("database.delete_collection", "database delete-collection")
def test_database_delete_collection(world: World):
    run = _ok(world.cli("database", "delete-collection", "e2e-extra", "-y"))
    assert "scheduled for deletion" in run.stdout
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        after = world.cli_json("inspect", "e2e-kc", "--collection", "e2e-extra")
        if after.code != 0:
            break
        time.sleep(5)
    assert after.code != 0 and after.error_json()["success"] is False, after.describe()


# ── graph (BYOG) ─────────────────────────────────────────────────────────────


@scenario("graph.query.round_trip", "graph query")
def test_graph_query_round_trip(world: World):
    for run in world.graph_seeds:
        _ok(run)
    g = world.graph_database
    cypher = "MATCH (n:Person) RETURN n.pid AS pid, n.name AS name, n.age AS age ORDER BY pid"
    rows = _ok(world.cli_json("graph", "query", cypher, "-d", g, "-c", "people", database=None)).json()
    assert rows == [{k: p[k] for k in ("pid", "name", "age")} for p in GRAPH_PEOPLE]
    human = _ok(world.cli("graph", "query", cypher, "-d", g, "-c", "people", database=None))
    assert "Ada" in human.stdout and "Grace" in human.stdout and "2 row(s)" in human.stdout


@scenario("graph.collections", "graph collections")
def test_graph_collections(world: World):
    body = _ok(world.cli_json("graph", "collections", "-d", world.graph_database, database=None)).json()
    assert {"people", "scratch"} <= set(body["collections"])


@scenario("graph.collection.delete", "graph collection delete")
def test_graph_collection_delete(world: World):
    g = world.graph_database
    body = _ok(world.cli_json("graph", "collection", "delete", "scratch", "-d", g, "-y", database=None)).json()
    assert body["dropped"] is True
    after = _ok(world.cli_json("graph", "collections", "-d", g, database=None)).json()["collections"]
    assert "scratch" not in after and "people" in after


@scenario("graph.database.lifecycle", "graph database create", "graph database delete")
def test_graph_database_lifecycle(world: World):
    name = e2e_name()
    created = _ok(world.cli_json("graph", "database", "create", name, database=None)).json()
    try:
        assert created["database"] == name and created["status"] == "ready"
    finally:
        dropped = _ok(world.cli_json("graph", "database", "delete", name, "-y", database=None)).json()
    assert dropped["database"] == name and dropped["deleted"] is True
    _refused(world.cli_json("graph", "collections", "-d", name, database=None), "not found")


@scenario("graph.load", "graph load")
def test_graph_load(world: World, tmp_path: Path):
    rows = [{"pid": 1, "name": "Lin"}, {"pid": 2, "name": "Mae"}]
    data = tmp_path / "rows.json"
    data.write_text(json.dumps(rows))
    g = world.graph_database
    loaded = _ok(
        world.cli_json("graph", "load", str(data), "-l", "Loaded", "-k", "pid", "-d", g, "-c", "loaded", database=None)
    )
    assert loaded.json()["loaded"] == 2
    cypher = "MATCH (n:Loaded) RETURN n.pid AS pid, n.name AS name ORDER BY pid"
    back = world.cli_json("graph", "query", cypher, "-d", g, "-c", "loaded", database=None)
    assert _ok(back).json() == rows


@scenario("graph.load.string_key", "graph load")
def test_graph_load_string_key(world: World, tmp_path: Path):
    """A string-keyed load goes to the API, which decides.

    The previous graph engine stores string ids and the newer one refuses them.
    A one-row upsert with a string id, sent first, says which this API runs.
    """
    g = world.graph_database
    upsert = "UNWIND $rows AS row MERGE (n {id: row.id}) SET n:EngineProbe"
    params = json.dumps({"rows": [{"id": "x"}]})
    probe = world.cli_json("graph", "query", upsert, "--params-json", params, "-d", g, "-c", "probe", database=None)
    assert "Traceback" not in probe.output, probe.describe()
    rows = [{"pid": "S1", "name": "Sol"}, {"pid": "S2", "name": "Tam"}]
    data = tmp_path / "rows.json"
    data.write_text(json.dumps(rows))

    run = world.cli_json(
        "graph", "load", str(data), "-l", "Keyed", "-k", "pid", "-d", g, "-c", "string-keys", database=None
    )
    cypher = "MATCH (n:Keyed) RETURN n.pid AS pid, n.name AS name ORDER BY pid"
    back = _ok(world.cli_json("graph", "query", cypher, "-d", g, "-c", "string-keys", database=None)).json()
    if probe.code == 0:
        assert _ok(run).json() == {"loaded": 2, "batches": 1, "label": "Keyed", "key": "pid"}
        assert back == rows
    else:
        _refused(probe, "HTTP 400", "non-negative integer")
        _refused(
            run,
            "HTTP 400",
            "field pid must be a non-negative integer",
            "This graph engine needs whole-number ids",
            "Other values at row index: 0, 1.",
        )
        assert back == []


# ── connectors (read for real; writes only against a connector that does not exist) ──


@scenario("connectors.providers", "connectors providers")
def test_connectors_providers(world: World):
    catalogue = _ok(world.cli_json("connectors", "providers")).json()
    names = {p["provider"] for p in catalogue}
    assert "slack" in names and all(p["supported"] for p in catalogue)
    detail = _ok(world.cli_json("connectors", "providers", "slack")).json()
    assert detail, detail
    assert "slack" in _ok(world.cli("connectors", "providers")).stdout


@scenario("connectors.list", "connectors list")
def test_connectors_list(world: World):
    assert isinstance(_ok(world.cli_json("connectors", "list")).json(), list)
    _ok(world.cli("connectors", "list"))


CONNECTOR_ERROR_PATHS = [
    ("get", ["connectors", "get", MISSING_CONNECTOR], None),
    ("status", ["connectors", "status", MISSING_CONNECTOR], None),
    ("discover", ["connectors", "discover", MISSING_CONNECTOR], None),
    ("resources", ["connectors", "resources", MISSING_CONNECTOR], None),
    ("sync", ["connectors", "sync", MISSING_CONNECTOR], None),
    ("delete", ["connectors", "delete", MISSING_CONNECTOR, "-y"], None),
    ("configure", ["connectors", "configure", MISSING_CONNECTOR, "-r", "C0123456789:channel"], None),
    ("resource_add", ["connectors", "resource", "add", MISSING_CONNECTOR, "C0123456789", "--type", "channel"], None),
    ("resource_remove", ["connectors", "resource", "remove", MISSING_CONNECTOR, "C0123456789", "-y"], None),
    ("rotate_credentials", ["connectors", "rotate-credentials", MISSING_CONNECTOR, "--credentials-stdin"], '{"access_token": "xoxb-e2e"}'),
    ("create", ["connectors", "create", "--provider", "e2e-missing-provider", "--credentials-stdin"], '{"access_token": "xoxb-e2e"}'),
]  # fmt: skip


@pytest.mark.parametrize(
    ("name", "argv", "stdin"),
    [
        pytest.param(name, argv, stdin, id=name, marks=scenario(f"connectors.{name}.missing", " ".join(argv[:3 if argv[1] == "resource" else 2])))
        for name, argv, stdin in CONNECTOR_ERROR_PATHS
    ],
)  # fmt: skip
def test_connector_command_against_missing_connector(world: World, name, argv, stdin):
    for mode in ("json", "human"):
        run = world.cli(*(["-o", "json"] if mode == "json" else []), *argv, stdin=stdin)
        _refused(run, "not found" if name != "create" else "e2e-missing-provider")
        assert "xoxb-e2e" not in run.output
        if mode == "json":
            assert run.error_json()["success"] is False


# ── auth, config, doctor ─────────────────────────────────────────────────────


@pytest.fixture
def fresh_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    return home


def _real_config_state() -> tuple | None:
    path = Path(os.path.expanduser("~")) / ".hydradb" / "config.json"
    if not path.exists():
        return None
    st = path.stat()
    return st.st_mtime_ns, st.st_size


@scenario("auth.login_logout", "login", "logout")
def test_auth_login_logout(world: World, fresh_home: Path):
    before = _real_config_state()
    cfg = world.cfg
    login = run_cli(
        ["-o", "json", "login", "--api-key", cfg.api_key, "--database", world.database, "--base-url", cfg.base_url],
        home=fresh_home,
    )
    body = _ok(login).json()
    assert body["success"] is True and body["database"] == world.database and "warning" not in body
    config_file = fresh_home / ".hydradb" / "config.json"
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    saved = json.loads(config_file.read_text())
    assert saved["api_key"] == cfg.api_key and saved["base_url"] == cfg.base_url
    doctor = _ok(run_cli(["-o", "json", "doctor"], home=fresh_home)).json()
    assert doctor["reachable"] is True and doctor["api_key_source"] == "file"
    assert cfg.api_key not in login.output + json.dumps(doctor)
    logout = _ok(run_cli(["-o", "json", "logout"], home=fresh_home))
    assert logout.json()["success"] is True and not config_file.exists()
    _refused(run_cli(["-o", "json", "database", "list"], home=fresh_home), "No API key configured")
    assert _real_config_state() == before


@scenario("auth.login_bad_key", "login")
def test_auth_login_bad_key(world: World, fresh_home: Path):
    bad = "sk-e2e-not-a-real-key-000000"
    run = run_cli(
        ["-o", "json", "login", "--api-key", bad, "--database", world.database, "--base-url", world.cfg.base_url],
        home=fresh_home,
    )
    _refused(run, "Invalid API key")
    assert not (fresh_home / ".hydradb" / "config.json").exists()
    assert bad not in run.output


@scenario("auth.bad_key", "list")
def test_auth_bad_key(world: World):
    bad = "sk-e2e-not-a-real-key-111111"
    for args in (["-o", "json", "list"], ["list"]):
        run = world.cli(*args, env={"HYDRADB_API_KEY": bad})
        _refused(run, "Authentication failed")
        assert bad not in run.output
    assert world.cli("-o", "json", "list", env={"HYDRADB_API_KEY": bad}).error_json()["success"] is False


@scenario("doctor", "doctor")
def test_doctor(world: World):
    body = _ok(world.cli_json("doctor")).json()
    assert body["reachable"] is True and body["tenant_id"] == world.database
    assert world.cfg.api_key not in json.dumps(body)
    human = _ok(world.cli("doctor"))
    assert re.search(r"Reachable\s+│\s+yes", human.stdout), human.stdout
    unreachable_run = world.cli_json("doctor", env={"HYDRADB_BASE_URL": "http://127.0.0.1:9"})
    assert unreachable_run.code == 1, unreachable_run.describe()
    assert unreachable_run.json()["reachable"] is False


@scenario("doctor.alias.whoami", "whoami")
def test_doctor_alias_whoami(world: World):
    run = _ok(world.cli_json("whoami"))
    _warns(run, "whoami")
    body = run.json()
    assert body["tenant_id"] == world.database and world.cfg.api_key not in run.output


@scenario("config.set_show", "config set", "config show")
def test_config_set_show(world: World, fresh_home: Path):
    _ok(run_cli(["-o", "json", "config", "set", "database", world.database], home=fresh_home))
    _ok(run_cli(["config", "set", "base_url", world.cfg.base_url], home=fresh_home))
    alias = _ok(run_cli(["config", "set", "sub_tenant_id", "e2e-col"], home=fresh_home))
    _warns(alias, "config key 'sub_tenant_id'")
    shown = _ok(run_cli(["-o", "json", "config", "show"], home=fresh_home)).json()
    assert shown["tenant_id"] == world.database and shown["sub_tenant_id"] == "e2e-col"
    assert shown["base_url"] == world.cfg.base_url
    human = _ok(run_cli(["config", "show"], home=fresh_home))
    assert world.database in human.stdout and "e2e-col" in human.stdout
    stats = _ok(
        run_cli(["-o", "json", "database", "stats"], home=fresh_home, env={"HYDRADB_API_KEY": world.cfg.api_key})
    )
    assert stats.json()
    _refused(run_cli(["config", "set", "graph_collection", "x"], home=fresh_home), "Unknown config key")


@scenario("telemetry.disable_enable", "telemetry status", "telemetry disable", "telemetry enable")
def test_telemetry_disable_enable(fresh_home: Path):
    """Local only: the choice is saved in the config dir and survives a logout."""
    no_dnt = {"DO_NOT_TRACK": ""}
    disabled = fresh_home / ".hydradb" / "telemetry-disabled"
    off = _ok(run_cli(["-o", "json", "telemetry", "disable"], home=fresh_home, env=no_dnt)).json()
    assert off["enabled"] is False and off["reason"] == "turned off with 'hydradb telemetry disable'"
    assert disabled.exists()
    _ok(run_cli(["logout"], home=fresh_home, env=no_dnt))
    assert _ok(run_cli(["-o", "json", "telemetry", "status"], home=fresh_home, env=no_dnt)).json() == off
    on = _ok(run_cli(["-o", "json", "telemetry", "enable"], home=fresh_home, env=no_dnt)).json()
    assert not disabled.exists() and on["reason"] != off["reason"]
    dnt = _ok(run_cli(["-o", "json", "telemetry", "status"], home=fresh_home, env={"DO_NOT_TRACK": "1"})).json()
    assert dnt["enabled"] is False and dnt["reason"] == "DO_NOT_TRACK=1 is set"


# ── behaviour under load ─────────────────────────────────────────────────────


@scenario("burst.inspect")
def test_burst_inspect(world: World):
    expected = {"e2e-k1": T_K1, "e2e-k2": T_K2, "e2e-m1": T_M1, "e2e-m2": T_M2}
    calls = [list(expected)[i % len(expected)] for i in range(20)]
    with ThreadPoolExecutor(max_workers=20) as pool:
        runs = list(pool.map(lambda sid: (sid, world.cli_json("inspect", sid, timeout=90)), calls))
    for sid, run in runs:
        assert "Traceback" not in run.output, run.describe()
        if run.code == 0:
            body = run.json()
            assert body["id"] == sid and _stored_text(body) == expected[sid]
        else:
            assert "Rate limited" in run.error_json()["error"], run.describe()
