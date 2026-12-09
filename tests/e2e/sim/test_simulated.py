"""Tier 2: the real ``hydradb`` binary against the local simulator.

The matrix is route family x simulated result, generated from ``FAMILIES`` and
``RESULTS``. Every cell runs once per output mode, all concurrently, before any
assertion; each assertion below is then a separate test per cell, so one broken
behaviour does not hide another.
"""

from __future__ import annotations

import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.e2e.harness import Run, run_cli
from tests.e2e.sim.simulator import ERRORS, FIXTURES, SLOW_SECONDS, Plan, Recorded, Simulator, server_message

API_KEY = "sk-e2e-sim-0123456789abcdef-SECRET"
DATABASE = "sim-db"


@dataclass(frozen=True)
class Family:
    argv: tuple[str, ...]
    write: bool
    has_list: bool


# One CLI command per route family the CLI calls.
FAMILIES: dict[str, Family] = {
    "ingest": Family(("ingest", "--kind", "knowledge", "--text", "sim text", "--source-id", "sim-k1"), True, False),
    "list": Family(("list", "--kind", "knowledge"), False, True),
    "inspect": Family(("inspect", "sim-k1"), False, False),
    "query": Family(("query", "zephyr", "--kind", "knowledge"), False, True),
    "status": Family(("verify", "sim-k1"), False, False),
    "relations": Family(("relations", "sim-k1"), False, True),
    "subgraph": Family(("subgraph", "sim-k1"), False, True),
    "delete": Family(("delete", "sim-k1", "--kind", "knowledge", "-y"), True, False),
    "update": Family(
        ("update", "sim-k1", "--acl", "user_email:alice@e2e.hydradb.test", "--collection", "sim-c"), True, False
    ),
    "feedback": Family(("feedback", "rid-1", "-f", "useful"), True, False),
    "databases": Family(("database", "create", "sim-db-new"), True, False),
    "collections": Family(("database", "collections"), False, False),
    "connectors": Family(("connectors", "list"), False, True),
    "graph": Family(("graph", "query", "MATCH (n) RETURN n"), False, True),
}

HTTP_ERRORS = ("400", "401", "403", "404", "429", "500", "503")
FAILURES = (*HTTP_ERRORS, "reset", "slow", "nonjson")
RESULTS = (*FAILURES, "empty_object", "empty_list")
AMBIGUOUS = ("500", "reset", "slow")
MODES = ("json", "human")
BUDGET_SECONDS = 30.0
MAX_READ_ATTEMPTS = 3
# Shorter than the simulator's SLOW_SECONDS, so a slow cell fails on the timeout.
# Only the slow cells need a short client timeout. Every other cell gets room
# for a loaded CI runner: at 1 second, an answer the simulator sent at once
# still timed out there.
# Well under the simulator's SLOW_SECONDS, and long enough that the request
# reaches the simulator on a loaded runner before the client gives up.
SLOW_TIMEOUT_SECONDS = "5"
TIMEOUT_SECONDS = "20"


# Known product bugs, by finding id in the findings file. Each turns the matching
# cells into strict expected failures: the marker must come off when the bug is fixed.
def _known(check: str, family: str, result: str, mode: str) -> str | None:
    return None


def _cells(check: str, results: tuple[str, ...], modes: tuple[str, ...] = MODES, *, where=lambda f, r: True):
    params = []
    for family, spec in FAMILIES.items():
        for result in results:
            if result == "empty_list" and not spec.has_list:
                continue
            if not where(spec, result):
                continue
            for mode in modes:
                finding = _known(check, family, result, mode)
                marks = [pytest.mark.xfail(strict=True, reason=finding)] if finding else []
                params.append(pytest.param(family, result, mode, id=f"{family}-{result}-{mode}", marks=marks))
    return params


@dataclass
class Cell:
    run: Run
    requests: list[Recorded]


@pytest.fixture(scope="module")
def sim():
    with Simulator() as s:
        yield s


@pytest.fixture(scope="module")
def matrix(sim) -> dict[tuple[str, str, str], Cell]:
    home = Path(tempfile.mkdtemp(prefix="hydradb-e2e-sim-"))
    jobs = [
        (family, result, mode)
        for family, spec in FAMILIES.items()
        for result in RESULTS
        if result != "empty_list" or spec.has_list
        for mode in MODES
    ]

    def one(job):
        family, result, mode = job
        run_id = "-".join(job)
        env = {
            "HYDRADB_API_KEY": API_KEY,
            "HYDRADB_BASE_URL": sim.base_url(run_id, Plan(result)),
            "HYDRADB_DATABASE": DATABASE,
            "HYDRADB_TIMEOUT_SECONDS": SLOW_TIMEOUT_SECONDS if result == "slow" else TIMEOUT_SECONDS,
        }
        argv = ["-o", "json", *FAMILIES[family].argv] if mode == "json" else list(FAMILIES[family].argv)
        run = run_cli(argv, home=home, env=env, timeout=120)
        return job, Cell(run, sim.requests(run_id))

    with ThreadPoolExecutor(max_workers=32) as pool:
        return dict(pool.map(one, jobs))


@pytest.mark.parametrize(("family", "result", "mode"), _cells("reported", FAILURES))
def test_failure_exits_non_zero_without_a_traceback(matrix, family, result, mode):
    run = matrix[family, result, mode].run
    assert run.code != 0, run.describe()
    assert "Traceback" not in run.output, run.describe()


@pytest.mark.parametrize(("family", "result", "mode"), _cells("message", HTTP_ERRORS, ("json",)))
def test_failure_message_carries_status_and_server_message(matrix, family, result, mode):
    run = matrix[family, result, mode].run
    error = run.error_json().get("error", "")
    assert result in error, run.describe()
    assert server_message(result).strip() in error, run.describe()


@pytest.mark.parametrize(("family", "result", "mode"), _cells("request_id", HTTP_ERRORS))
def test_api_error_carries_the_request_id(matrix, family, result, mode):
    # OSS-155: support finds a failed request by the id the API gave it. An
    # error that drops the id leaves the user nothing to quote.
    run = matrix[family, result, mode].run
    request_id = ERRORS[result]["body"]["meta"]["request_id"]
    if mode == "json":
        assert run.error_json().get("request_id") == request_id, run.describe()
    else:
        assert f"request id: {request_id}" in run.stderr, run.describe()


@pytest.mark.parametrize(("family", "result", "mode"), _cells("json_error", FAILURES, ("json",)))
def test_json_mode_failure_is_json_on_stderr_and_nothing_on_stdout(matrix, family, result, mode):
    # The docs say errors go to stderr so `-o json` stdout only ever holds a
    # result; a pipe into jq must not parse an error object as one (OSS-110).
    run = matrix[family, result, mode].run
    body = run.error_json()
    assert body.get("success") is False and body.get("error"), run.describe()
    assert run.stdout == "", run.describe()


@pytest.mark.parametrize(("family", "result", "mode"), _cells("budget", RESULTS))
def test_finishes_inside_the_time_budget(matrix, family, result, mode):
    run = matrix[family, result, mode].run
    budget = SLOW_SECONDS - 0.5 if result == "slow" else BUDGET_SECONDS
    assert run.seconds < budget, f"{run.seconds:.1f}s\n{run.describe()}"


@pytest.mark.parametrize(
    ("family", "result", "mode"), _cells("sent_once", AMBIGUOUS, where=lambda spec, result: spec.write)
)
def test_ambiguous_write_is_sent_exactly_once(matrix, family, result, mode):
    cell = matrix[family, result, mode]
    assert len(cell.requests) == 1, [f"{r.method} {r.path}" for r in cell.requests]


@pytest.mark.parametrize(
    ("family", "result", "mode"), _cells("retries", FAILURES, where=lambda spec, result: not spec.write)
)
def test_read_retries_are_bounded(matrix, family, result, mode):
    cell = matrix[family, result, mode]
    assert 1 <= len(cell.requests) <= MAX_READ_ATTEMPTS, [f"{r.method} {r.path}" for r in cell.requests]


@pytest.mark.parametrize(("family", "result", "mode"), _cells("secret", RESULTS))
def test_api_key_never_reaches_the_output(matrix, family, result, mode):
    run = matrix[family, result, mode].run
    assert API_KEY not in run.output
    assert API_KEY[-12:] not in run.output


@pytest.mark.parametrize(("family", "result", "mode"), _cells("empty", ("empty_list",), ("human",)))
def test_empty_list_says_nothing_was_found(matrix, family, result, mode):
    run = matrix[family, result, mode].run
    assert run.code == 0, run.describe()
    assert re.search(
        r"\bno\b.*\b(found|results?|sources|collections|connectors|subgraph)\b|\b0 rows\b", run.stdout, re.I | re.S
    ), run.describe()


@pytest.mark.parametrize(("family", "result", "mode"), _cells("empty_object", ("empty_object",)))
def test_empty_object_does_not_crash(matrix, family, result, mode):
    run = matrix[family, result, mode].run
    assert "Traceback" not in run.output, run.describe()
    if mode == "json":
        json.loads(run.stdout) if run.code == 0 else run.error_json()


@pytest.mark.parametrize(("family", "result", "mode"), _cells("headers", ("400",), ("json",)))
def test_every_request_is_versioned_authenticated_and_unmarked(matrix, family, result, mode):
    for req in matrix[family, result, mode].requests:
        assert req.headers.get("api-version") == "2", req.path
        assert req.headers.get("authorization") == f"Bearer {API_KEY}", req.path
        assert "x-hydradb-e2e-harness" not in req.headers, req.path
        assert req.query.get("database", [DATABASE]) == [DATABASE] or family == "databases"


# ── Output keeps what the API returned ───────────────────────────────────────


def _unwrapped(text: str) -> str:
    """Human output with Rich's line wrapping and panel borders taken out."""
    return re.sub(r"[\s│╭╮╰╯─]", "", text)


def _data(name: str):
    return FIXTURES[name]["body"]["data"]


@pytest.fixture(scope="module")
def ok(sim):
    home = Path(tempfile.mkdtemp(prefix="hydradb-e2e-sim-ok-"))
    counter = iter(range(10**6))

    def call(*argv: str, stdin: str | None = None) -> tuple[Run, list[Recorded]]:
        run_id = f"ok-{next(counter)}"
        env = {
            "HYDRADB_API_KEY": API_KEY,
            "HYDRADB_BASE_URL": sim.base_url(run_id, Plan("ok")),
            "HYDRADB_DATABASE": DATABASE,
        }
        run = run_cli(list(argv), home=home, env=env, stdin=stdin)
        return run, sim.requests(run_id)

    return call


def test_list_json_keeps_every_stored_field(ok):
    run, _ = ok("-o", "json", "list", "--kind", "knowledge")
    assert run.code == 0, run.describe()
    assert run.json()["sources"] == _data("list.ok")["sources"]


def test_list_json_keeps_connector_metadata(ok):
    run, _ = ok("-o", "json", "list", "--kind", "knowledge")
    wide = next(s for s in run.json()["sources"] if s["id"] == "rec-wide")
    recorded = next(s for s in _data("list.ok")["sources"] if s["id"] == "rec-wide")
    assert wide["additional_metadata"] == recorded["additional_metadata"]
    assert {"slack_ts", "github_issue_number"} <= wide["additional_metadata"].keys()


def test_list_human_shows_every_item(ok):
    run, _ = ok("list", "--kind", "knowledge")
    for source in _data("list.ok")["sources"]:
        assert source["id"] in run.stdout and source["title"] in run.stdout


def test_list_human_shows_connector_metadata_or_says_it_is_hidden(ok):
    run, _ = ok("list", "--kind", "knowledge")
    shown = all(key in run.stdout for key in _data("list.ok")["sources"][1]["additional_metadata"])
    assert shown or re.search(r"-o json|--output json|metadata (hidden|omitted)", run.stdout), run.stdout


def test_memory_list_json_keeps_every_stored_field(ok):
    run, _ = ok("-o", "json", "list", "--kind", "memory")
    assert run.json()["user_memories"] == _data("list.memory")["user_memories"]


def test_inspect_json_and_human_keep_the_content(ok):
    run, _ = ok("-o", "json", "inspect", "rec-k1")
    assert run.json() == _data("inspect.ok")
    human, _ = ok("inspect", "rec-k1")
    assert _unwrapped(_data("inspect.ok")["content"]) in _unwrapped(human.stdout)


def test_query_json_keeps_chunks_and_the_request_id(ok):
    run, _ = ok("-o", "json", "query", "zephyr", "--kind", "knowledge")
    body = run.json()
    assert body["chunks"] == _data("query.ok")["chunks"]
    assert body["request_id"] == FIXTURES["query.ok"]["body"]["meta"]["request_id"]


def test_title_filtered_query_keeps_the_request_id(ok):
    run, _ = ok("-o", "json", "query", "zephyr", "--kind", "knowledge", "--title", "Zephyr ownership")
    assert run.json().get("request_id") == FIXTURES["query.ok"]["body"]["meta"]["request_id"], run.stdout


@pytest.mark.parametrize(
    ("argv", "fixture"),
    [
        (("verify", "rec-k1", "rec-wide"), "status.ok"),
        (("relations", "rec-k1"), "relations.ok"),
        (("subgraph", "rec-k1"), "subgraph.ok"),
        (("database", "collections"), "collections.ok"),
        (("database", "stats"), "databases.stats"),
        (("database", "readiness"), "databases.readiness"),
        (("graph", "collections"), None),
    ],
    ids=lambda v: " ".join(v) if isinstance(v, tuple) else str(v),
)
def test_read_json_output_is_the_api_payload(ok, argv, fixture):
    run, _ = ok("-o", "json", *argv)
    assert run.code == 0, run.describe()
    if fixture:
        assert run.json() == _data(fixture)
    else:
        assert run.json()["collections"] == _data("graph.collections")["collections"]


def test_graph_query_json_returns_the_rows(ok):
    run, _ = ok("-o", "json", "graph", "query", "MATCH (n:Person) RETURN n.pid AS pid, n.name AS name")
    assert run.json() == _data("graph.ok")


# ── Writes send only keys the API accepts ────────────────────────────────────

# Multipart fields of POST /context/ingest (application/internal/api/handler/context.go).
INGEST_FIELDS = {
    "type", "database", "collection", "tenant_id", "sub_tenant_id", "upsert", "documents", "document_metadata",
    "app_knowledge", "memories", "context", "enrich", "instructions", "graph_payload", "record_type",
}  # fmt: skip
# Per-item keys of document_metadata (ingestion.knownUploadItemKeys).
UPLOAD_ITEM_KEYS = {
    "id", "source_id", "file_id", "infer", "metadata", "additional_metadata", "document_metadata", "relations",
    "evidence_kind", "evidence_subject",
}  # fmt: skip
# Per-item keys of memories (memories.MemoryItem).
MEMORY_ITEM_KEYS = {
    "text", "title", "source_id", "user_name", "infer", "is_markdown", "metadata", "additional_metadata",
    "custom_instructions", "evidence_kind", "evidence_subject", "observation_date", "user_assistant_pairs",
}  # fmt: skip
# Per-item keys of app_knowledge (ingestion.AppKnowledgeModel).
APP_KNOWLEDGE_ITEM_KEYS = {
    "id", "title", "source", "description", "url", "timestamp", "content", "tenant_metadata", "database_metadata",
    "document_metadata", "additional_metadata", "meta", "relations", "app_kind", "app_provider", "app_external_id",
    "app_fields", "app_attachments", "app_comments", "app_relations", "app_metadata", "acl", "infer",
    "evidence_kind", "evidence_subject",
}  # fmt: skip


def _ingest_requests(requests: list[Recorded]) -> list[Recorded]:
    found = [r for r in requests if r.method == "POST" and r.path == "/context/ingest"]
    assert found, "no ingest request reached the simulator"
    return found


def _check_ingest(req: Recorded) -> None:
    form = req.body
    assert set(form) <= INGEST_FIELDS, set(form) - INGEST_FIELDS
    for name, allowed in (
        ("document_metadata", UPLOAD_ITEM_KEYS),
        ("memories", MEMORY_ITEM_KEYS),
        ("app_knowledge", APP_KNOWLEDGE_ITEM_KEYS),
    ):
        if name in form:
            for item in json.loads(form[name]):
                assert set(item) <= allowed, f"{name} carries keys the API refuses: {set(item) - allowed}"


def test_memory_ingest_sends_accepted_keys_and_every_flag(ok):
    run, requests = ok(
        "ingest", "--text", "Grace prefers tabs.", "--title", "Grace tabs", "--source-id", "m1",
        "--user-name", "grace", "--markdown", "--no-infer", "--no-upsert",
    )  # fmt: skip
    assert run.code == 0, run.describe()
    (req,) = _ingest_requests(requests)
    _check_ingest(req)
    (item,) = json.loads(req.body["memories"])
    assert item == {
        "text": "Grace prefers tabs.",
        "title": "Grace tabs",
        "source_id": "m1",
        "user_name": "grace",
        "is_markdown": True,
        "infer": False,
    }
    assert req.body["type"] == "memory" and req.body["upsert"] == "false" and req.body["database"] == DATABASE


def test_knowledge_text_ingest_sends_accepted_keys(ok):
    run, requests = ok(
        "ingest", "--kind", "knowledge", "--text", "ledger text", "--title", "Ledger", "--source-id", "k1"
    )
    assert run.code == 0, run.describe()
    (req,) = _ingest_requests(requests)
    _check_ingest(req)
    (item,) = json.loads(req.body["app_knowledge"])
    # A knowledge_base item, not a bare content.text one: the server chunks a
    # kindless item as its raw JSON record, acl_* fields and all (OSS-70).
    assert item == {
        "id": "k1",
        "title": "Ledger",
        "content": {"text": "ledger text"},
        "app_kind": "knowledge_base",
        "app_fields": {"body_text": "ledger text"},
    }


@pytest.mark.parametrize("flag", ["--no-upsert", "--user-name=grace", "--markdown", "--no-infer"])
def test_knowledge_text_ingest_honours_or_refuses_every_flag(ok, flag):
    run, requests = ok("ingest", "--kind", "knowledge", "--text", "ledger text", "--source-id", "k1", flag)
    if run.code != 0:
        return
    (req,) = _ingest_requests(requests)
    form, (item,) = req.body, json.loads(req.body["app_knowledge"])
    sent = {
        "--no-upsert": form.get("upsert") == "false",
        "--user-name=grace": item.get("user_name") == "grace",
        "--markdown": item.get("is_markdown") is True,
        "--no-infer": item.get("infer") is False,
    }[flag]
    assert sent, f"{flag} was accepted and dropped: {form}"


def test_file_ingest_sends_accepted_keys(ok, tmp_path):
    files = [tmp_path / "plan.md", tmp_path / "notes.txt"]
    for f in files:
        f.write_text(f"# {f.stem}\nbody of {f.name}")
    run, requests = ok("ingest", *map(str, files))
    assert run.code == 0, run.describe()
    reqs = _ingest_requests(requests)
    # OSS-162: both files go in one multipart request, with one metadata item each.
    assert len(reqs) == 1
    req = reqs[0]
    _check_ingest(req)
    assert req.body["documents"] == [{"filename": f.name, "content": f.read_text()} for f in files]
    metas = json.loads(req.body["document_metadata"])
    assert len(metas) == len(files) and len({m["id"] for m in metas}) == len(files)
    assert req.body["type"] == "knowledge"


@pytest.mark.parametrize(
    ("argv", "method", "path", "allowed"),
    [
        # One id: the recorded answer deletes one, and a short count is a partial delete (exit 1).
        (
            ("delete", "k1", "--kind", "knowledge", "-y"),
            "DELETE",
            "/context",
            {"database", "collection", "ids", "type"},
        ),
        (
            ("feedback", "rid-1", "-f", "good", "--rating", "positive", "--ground-truth-source-id", "k1"),
            "POST",
            "/feedback",
            {"request_id", "source", "database", "collection", "feedback", "rating", "ground_truth", "metadata"},
        ),
        (("database", "create", "new-db"), "POST", "/databases", {"database"}),
        (
            ("graph", "query", "MATCH (n) RETURN n", "-p", "x=1"),
            "POST",
            "/byog/query",
            {"database", "collection", "query", "params"},
        ),
        (("graph", "database", "create", "g1"), "POST", "/byog/databases", {"database"}),
        (("graph", "database", "delete", "g1", "-y"), "DELETE", "/byog/databases", {"database"}),
    ],
    ids=lambda v: " ".join(v) if isinstance(v, tuple) else None,
)
def test_json_writes_send_only_accepted_keys(ok, argv, method, path, allowed):
    run, requests = ok(*argv)
    assert run.code == 0, run.describe()
    (req,) = [r for r in requests if r.method == method and r.path == path]
    assert set(req.body) <= allowed, set(req.body) - allowed


# ── Access control: --acl reaches the API exactly as given ───────────────────

PRINCIPALS = ["user_email:alice@e2e.hydradb.test", "group:google:eng@e2e.hydradb.test", "__public__"]
# Every command that takes --acl, by the route that carries it.
ACL_READS = [
    ("list", "--kind", "knowledge"),
    ("query", "zephyr", "--kind", "knowledge"),
    ("query", "zephyr", "--kind", "knowledge", "--title", "Zephyr ownership"),
    ("inspect", "sim-k1"),
    ("relations", "sim-k1"),
    ("subgraph", "sim-k1"),
    ("fetch", "sources"),
    ("fetch", "content", "sim-k1"),
    ("fetch", "relations", "sim-k1"),
    ("memories", "list"),
    ("recall", "full", "zephyr"),
    ("recall", "keyword", "zephyr"),
    ("recall", "preferences", "zephyr"),
]


def _acl_sent(req: Recorded) -> list[str] | None:
    """The principals as the API reads them: JSON ``acl`` on a body, repeated or comma-joined ``acl`` on a GET."""
    if req.method == "GET":
        values = req.query.get("acl")
        return [p for v in values for p in v.split(",")] if values else None
    return (req.body or {}).get("acl")


@pytest.mark.parametrize("argv", ACL_READS, ids=" ".join)
def test_read_sends_the_principals_exactly_as_given(ok, argv):
    run, requests = ok("-o", "json", *argv, *[arg for p in PRINCIPALS for arg in ("--acl", p)])
    assert run.code == 0, run.describe()
    assert requests and all(_acl_sent(r) == PRINCIPALS for r in requests), [(r.path, _acl_sent(r)) for r in requests]


@pytest.mark.parametrize("argv", ACL_READS, ids=" ".join)
def test_read_without_acl_sends_no_principals(ok, argv):
    run, requests = ok("-o", "json", *argv)
    assert run.code == 0, run.describe()
    assert requests and all(_acl_sent(r) is None for r in requests), [(r.path, _acl_sent(r)) for r in requests]


def test_ingest_sends_the_whole_acl_once(ok):
    run, requests = ok(
        "ingest", "--kind", "knowledge", "--text", "ledger text", "--source-id", "k1",
        *[arg for p in PRINCIPALS for arg in ("--acl", p)],
    )  # fmt: skip
    assert run.code == 0, run.describe()
    (req,) = _ingest_requests(requests)
    _check_ingest(req)
    (item,) = json.loads(req.body["app_knowledge"])
    assert item["acl"] == PRINCIPALS


@pytest.mark.parametrize("files", [False, True], ids=["memory", "file"])
def test_ingest_refuses_an_acl_the_api_would_drop_or_refuse(ok, tmp_path, files):
    note = tmp_path / "note.md"
    note.write_text("# note")
    target = [str(note)] if files else ["--text", "Grace prefers tabs."]
    run, requests = ok("-o", "json", "ingest", *target, "--acl", PRINCIPALS[0])
    assert run.code != 0 and not requests, run.describe()
    assert "--acl" in run.error_json()["error"] and "hydradb update" in run.error_json()["error"], run.describe()


# ── update: the whole access list, once, in the body ─────────────────────────


def _patch(requests: list[Recorded]) -> Recorded:
    found = [r for r in requests if r.method == "PATCH"]
    assert len(found) == 1, [f"{r.method} {r.path}" for r in requests]
    return found[0]


@pytest.mark.parametrize(
    ("flags", "acl"),
    [
        ([arg for p in PRINCIPALS for arg in ("--acl", p)], PRINCIPALS),
        (["--private"], []),
        (["--public"], ["__public__"]),
    ],
    ids=["acl", "private", "public"],
)
def test_update_sends_the_whole_acl_once_in_the_body(ok, flags, acl):
    run, requests = ok("update", "sim-k1", *flags, "--collection", "sim-c")
    assert run.code == 0, run.describe()
    assert len(requests) == 1, [f"{r.method} {r.path}" for r in requests]
    req = _patch(requests)
    assert req.path == "/context/sim-k1/metadata"
    assert req.body == {"database": DATABASE, "collection": "sim-c", "acl": acl}


def test_update_of_metadata_alone_sends_no_acl(ok):
    run, requests = ok("update", "sim-k1", "--additional-metadata", '{"team": "atlas"}', "--collection", "sim-c")
    assert run.code == 0, run.describe()
    assert _patch(requests).body == {
        "database": DATABASE,
        "collection": "sim-c",
        "additional_metadata": {"team": "atlas"},
    }


def test_update_finds_the_default_collection_from_the_item_row(ok):
    run, requests = ok("update", "rec-k1", "--private")
    assert run.code == 0, run.describe()
    listed, patched = requests
    assert (listed.method, listed.path) == ("POST", "/context/list")
    assert listed.body["ids"] == ["rec-k1"] and listed.body["type"] == "all" and "collection" not in listed.body
    stored = next(s["collection"] for s in _data("list.ok")["sources"] if s["id"] == "rec-k1")
    assert patched.body == {"database": DATABASE, "collection": stored, "acl": []}


def test_update_json_output_is_the_api_payload(ok):
    run, _ = ok("-o", "json", "update", "rec-k1", "--public", "--collection", "sim-c")
    assert run.code == 0, run.describe()
    assert run.json() == _data("update.ok")


def test_ingest_dash_waits_for_a_slow_pipe(sim):
    # OSS-152: `slow-command | hydradb ingest -t -` gave up after 0.1 s with
    # "No input received from stdin". The real binary, a real pipe, a writer
    # that starts after 1 s: the text must reach the API.
    import os
    import subprocess
    import time

    from tests.e2e.harness import hydradb_executable

    run_id = "slow-pipe"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HYDRADB_", "HYDRA_DB_"))}
    env.update(
        {
            "HOME": tempfile.mkdtemp(prefix="hydradb-e2e-sim-pipe-"),
            "HYDRADB_API_KEY": API_KEY,
            "HYDRADB_BASE_URL": sim.base_url(run_id, Plan("ok")),
            "HYDRADB_DATABASE": DATABASE,
            "NO_COLOR": "1",
        }
    )
    proc = subprocess.Popen(  # noqa: S603 - the argv is the CLI under test
        [hydradb_executable(), "-o", "json", "ingest", "-t", "-", "--source-id", "pipe1", "--no-infer"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    time.sleep(1.0)
    stdout, stderr = proc.communicate("slow pipe note\n", timeout=60)
    assert proc.returncode == 0, stderr
    sent = [r for r in sim.requests(run_id) if r.path == "/context/ingest"]
    assert len(sent) == 1 and "slow pipe note" in json.dumps(sent[0].body), (stdout, stderr)
