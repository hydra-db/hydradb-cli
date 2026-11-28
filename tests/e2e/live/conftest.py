"""Tier 1 plumbing: the live gate, the seeded world, and the results file."""

from __future__ import annotations

import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.harness import CONNECTOR_METADATA, HarnessApi, LiveConfig, LiveConfigError, Run, e2e_name, run_cli

LIVE_DIR = Path(__file__).parent
TERMINAL = {"completed", "errored", "failed"}
SEED_BUDGET_SECONDS = 600
POLL_SECONDS = 5


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "scenario(id, covers, finding): a live e2e scenario")
    config.stash[_RESULTS] = []
    config.stash[_STARTED] = (time.monotonic(), datetime.now(timezone.utc))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    live = os.environ.get("HYDRADB_E2E") == "1"
    for item in items:
        if LIVE_DIR not in Path(item.fspath).parents:
            continue
        if not live:
            item.add_marker(pytest.mark.skip(reason="live tier: set HYDRADB_E2E=1 (or run `make e2e`)"))
        mark = item.get_closest_marker("scenario")
        if mark and mark.kwargs.get("finding"):
            item.add_marker(pytest.mark.xfail(strict=True, reason=mark.kwargs["finding"]))


# ── The seeded world ─────────────────────────────────────────────────────────

T_K1 = "The zephyr ledger is owned by the Atlas team and reconciles every night at 02:00 UTC."
T_K2 = "The kestrel cache evicts entries after fifteen minutes of inactivity."
T_M1 = "Grace prefers tabs over spaces in every repository she maintains."
T_M2 = "Linus reviews pull requests only on Tuesdays and Thursdays."
T_WIDE = "The failover drill for the ledger service runs every Tuesday at 09:00."
FILE_F1 = "# Falcon migration plan\n\nThe falcon migration moves billing to the new ledger in March.\n"
FILE_F2 = "# Heron runbook\n\nRestart the heron worker before paging the on-call engineer.\n"
GRAPH_PEOPLE = [
    {"id": 1, "pid": "p1", "name": "Ada", "age": 36},
    {"id": 2, "pid": "p2", "name": "Grace", "age": 45},
]

ALICE = "user_email:alice@e2e.hydradb.test"
BOB = "user_email:bob@e2e.hydradb.test"


@dataclass(frozen=True)
class AclItem:
    """An item seeded for the access-control scenarios.

    ``marker`` and ``title`` appear only in the stored item, never in a query, so finding
    either in a reader's output means the item leaked. ``acl`` is what the harness sets
    after indexing; ``None`` leaves the item unrestricted.
    """

    id: str
    kind: str
    title: str
    text: str
    marker: str
    query: str
    acl: list[str] | None


ACL_ITEMS: dict[str, AclItem] = {
    item.id.removeprefix("e2e-acl-").replace("-", "_"): item
    for item in (
        AclItem("e2e-acl-open", "knowledge", "Acl open note", "The cobalt lighthouse keeper logs the tide at dawn. Tally wombat-1185.", "wombat-1185", "cobalt lighthouse keeper tide", None),
        AclItem("e2e-acl-alice", "knowledge", "Acl restricted note", "The saffron observatory telescope is calibrated weekly. Locker quokka-7731.", "quokka-7731", "saffron observatory telescope", [ALICE]),
        AclItem("e2e-acl-private", "knowledge", "Acl private note", "The umber vault combination changes every solstice. Seal ibex-4409.", "ibex-4409", "umber vault combination solstice", []),
        AclItem("e2e-acl-public", "knowledge", "Acl public note", "The indigo greenhouse grows orchids in winter. Label gecko-2218.", "gecko-2218", "indigo greenhouse orchids winter", ["__public__"]),
        AclItem("e2e-acl-flip", "knowledge", "Acl flipping note", "The jade aqueduct is flushed every spring. Gauge marmot-5520.", "marmot-5520", "jade aqueduct flushed spring", [ALICE]),
        AclItem("e2e-acl-mem-open", "memory", "Acl open memory", "Bob parks his scooter by the teal fountain. Ticket lemur-3307.", "lemur-3307", "scooter teal fountain", None),
        AclItem("e2e-acl-mem-alice", "memory", "Acl restricted memory", "Alice keeps her bicycle in the vermilion shed. Tag otter-6642.", "otter-6642", "bicycle vermilion shed", [ALICE]),
    )
}  # fmt: skip
# Seeded with `ingest --acl`, which the CLI does not have (F-cli-acl-1). Never ingested until it does.
ACL_CLI_WRITE = AclItem("e2e-acl-cli", "knowledge", "Acl cli note", "The ochre kiln fires at noon. Stamp tapir-9014.", "tapir-9014", "ochre kiln fires noon", [ALICE])  # fmt: skip
# Seeded unrestricted; `acl.write.update` sets its ACL with `hydradb update`.
ACL_UPDATE_WRITE = AclItem("e2e-acl-update", "knowledge", "Acl update note", "The russet windmill turns at dusk. Token civet-6083.", "civet-6083", "russet windmill turns dusk", None)  # fmt: skip
ACL_SETTLE_SECONDS = 120


@dataclass
class World:
    cfg: LiveConfig = field(repr=False)
    database: str
    graph_database: str
    lifecycle_databases: dict[str, str]
    home: Path
    seeds: dict[str, Run] = field(default_factory=dict, repr=False)
    ids: dict[str, str] = field(default_factory=dict)
    statuses: dict[str, str] = field(default_factory=dict)
    graph_seeds: list[Run] = field(default_factory=list, repr=False)

    def cli(self, *args: str, database: str | None = "default", env: dict[str, str] | None = None, **kw: Any) -> Run:
        db = self.database if database == "default" else database
        return run_cli(list(args), home=self.home, env={**self.cfg.cli_env(db), **(env or {})}, **kw)

    def cli_json(self, *args: str, **kw: Any) -> Run:
        return self.cli("-o", "json", *args, **kw)


def _seed_commands(home: Path) -> dict[str, list[str]]:
    f1, f2 = home / "falcon-plan.md", home / "heron-runbook.md"
    f1.write_text(FILE_F1)
    f2.write_text(FILE_F2)
    j = ["-o", "json"]
    return {
        "k1": [*j, "ingest", "--kind", "knowledge", "--text", T_K1, "--title", "Zephyr ownership", "--source-id", "e2e-k1"],
        "m1": [*j, "ingest", "--text", T_M1, "--title", "Grace tabs", "--source-id", "e2e-m1", "--user-name", "grace"],
        "f1": [*j, "ingest", str(f1)],
        "k2": ["knowledge", "upload-text", "--text", T_K2, "--title", "Kestrel cache", "--source-id", "e2e-k2"],
        "m2": [*j, "memories", "add", "--text", T_M2, "--source-id", "e2e-m2"],
        "f2": [*j, "knowledge", "upload", str(f2)],
        "kdel": [*j, "ingest", "--kind", "knowledge", "--text", "Delete me: osprey.", "--source-id", "e2e-kdel"],
        "kdel2": [*j, "ingest", "--kind", "knowledge", "--text", "Delete me too: plover.", "--source-id", "e2e-kdel2"],
        "mdel": [*j, "ingest", "--text", "Forget that Ada likes rooibos tea.", "--source-id", "e2e-mdel"],
        "kc": [
            *j, "ingest", "--kind", "knowledge", "--text", "Lives in a side collection.",
            "--source-id", "e2e-kc", "--collection", "e2e-extra",
        ],
        **{
            f"acl.{key}": [
                *j, "ingest", "--kind", item.kind, "--text", item.text, "--title", item.title, "--source-id", item.id,
                *(["--no-infer"] if item.kind == "memory" else []),
            ]
            for key, item in ACL_ITEMS.items()
        },
        "acl.update": [
            *j, "ingest", "--kind", "knowledge", "--text", ACL_UPDATE_WRITE.text, "--title", ACL_UPDATE_WRITE.title,
            "--source-id", ACL_UPDATE_WRITE.id,
        ],
        "acl.cli": [
            *j, "ingest", "--kind", "knowledge", "--text", ACL_CLI_WRITE.text, "--title", ACL_CLI_WRITE.title,
            "--source-id", ACL_CLI_WRITE.id, *[arg for p in ACL_CLI_WRITE.acl for arg in ("--acl", p)],
        ],
    }  # fmt: skip


def _await_ready(world: World, database: str) -> None:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        run = world.cli_json("database", "readiness", database, database=None)
        if run.code == 0 and run.json().get("infra", {}).get("ready_for_ingestion") is True:
            return
        time.sleep(3)
    raise AssertionError(f"database {database} never became ready")


def _seed(world: World) -> None:
    api = HarnessApi(world.cfg.base_url, world.cfg.api_key)
    commands = _seed_commands(world.home)
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {name: pool.submit(world.cli, *argv) for name, argv in commands.items()}
        wide = pool.submit(
            api.ingest_app_knowledge,
            world.database,
            {
                "id": "e2e-wide",
                "title": "Failover drill thread",
                "content": {"text": T_WIDE},
                "additional_metadata": CONNECTOR_METADATA,
            },
        )
        graph = pool.submit(_seed_graph, world)
        world.seeds.update({name: f.result() for name, f in futures.items()})
        wide_resp = wide.result()
        assert wide_resp.status_code < 300, wide_resp.text
        graph.result()

    world.ids = {"k1": "e2e-k1", "m1": "e2e-m1", "k2": "e2e-k2", "m2": "e2e-m2", "wide": "e2e-wide"}
    world.ids.update({n: f"e2e-{n}" for n in ("kdel", "kdel2", "mdel")})
    world.ids.update({f"acl.{key}": item.id for key, item in ACL_ITEMS.items()})
    world.ids["acl.update"] = ACL_UPDATE_WRITE.id
    if world.seeds["acl.cli"].code == 0:
        world.ids["acl.cli"] = ACL_CLI_WRITE.id
    for name in ("f1", "f2"):
        run = world.seeds[name]
        if run.code == 0:
            world.ids[name] = run.json()["results"][0]["id"]

    pending = {name: sid for name, sid in world.ids.items()}
    deadline = time.monotonic() + SEED_BUDGET_SECONDS
    while pending and time.monotonic() < deadline:
        run = world.cli_json("verify", *pending.values())
        if run.code == 0:
            for item in run.json().get("statuses", []):
                state = item.get("indexing_status", "")
                for name, sid in list(pending.items()):
                    if sid == item.get("id") and state in TERMINAL:
                        world.statuses[name] = state
                        del pending[name]
        if pending:
            time.sleep(POLL_SECONDS)
    for name in pending:
        world.statuses[name] = "timeout"

    side = world.cli_json("verify", "e2e-kc", "--collection", "e2e-extra")
    deadline = time.monotonic() + SEED_BUDGET_SECONDS
    while side.code == 0 and side.json()["statuses"][0].get("indexing_status") not in TERMINAL:
        if time.monotonic() > deadline:
            break
        time.sleep(POLL_SECONDS)
        side = world.cli_json("verify", "e2e-kc", "--collection", "e2e-extra")

    _restrict(world, api)


def _restrict(world: World, api: HarnessApi) -> None:
    """Set each ACL item's own ACL, then wait until the API answers with it and has built relations.

    The ACL goes through the harness because the CLI cannot set one (F-cli-acl-1). The wait
    reads the API directly, so a CLI that drops ``--acl`` fails the scenarios, not the seed.
    """
    collections: dict[str, str] = {}
    for kind in ("knowledge", "memory"):
        body = world.cli_json("list", "--kind", kind, "--page-size", "100").json()
        for s in body.get("sources") or body.get("user_memories") or []:
            collections[s.get("id") or s.get("memory_id")] = s["collection"]
    for item in ACL_ITEMS.values():
        if item.acl is not None:
            resp = api.set_acl(world.database, collections[item.id], item.id, item.acl)
            assert resp.status_code == 200 and resp.json()["data"]["acl_updated"] is True, resp.text
    hidden = {item.id for item in ACL_ITEMS.values() if item.acl is not None and "__public__" not in item.acl}
    # Staging builds relations for these short texts only when their ACL is set, so only those are awaited.
    knowledge = [item.id for item in ACL_ITEMS.values() if item.kind == "knowledge" and item.acl is not None]
    deadline = time.monotonic() + ACL_SETTLE_SECONDS
    while time.monotonic() < deadline:
        seen = api.visible_ids(world.database, "knowledge", [BOB]) | api.visible_ids(world.database, "memory", [BOB])
        related = all(_has_relations(world.cli_json("relations", sid)) for sid in knowledge)
        if not seen & hidden and related:
            return
        time.sleep(POLL_SECONDS)


def _has_relations(run: Run) -> bool:
    if run.code != 0:
        return False
    body = run.json()
    return bool(body.get("relations") or body.get("auxiliary_relations"))


def _seed_graph(world: World) -> None:
    g = world.graph_database
    runs = [world.cli_json("graph", "database", "create", g, database=None)]
    for person in GRAPH_PEOPLE:
        runs.append(
            world.cli_json(
                "graph", "query", "CREATE (n:Person {id: $id, pid: $pid, name: $name, age: $age})",
                *[arg for k, v in person.items() for arg in ("-p", f"{k}={json.dumps(v)}")],
                "-d", g, "-c", "people", database=None,
            )
        )  # fmt: skip
    runs.append(world.cli_json("graph", "query", "CREATE (n:Scratch {id: 9})", "-d", g, "-c", "scratch", database=None))
    world.graph_seeds = runs


@pytest.fixture(scope="session")
def live_cfg() -> LiveConfig:
    try:
        return LiveConfig.from_env()
    except LiveConfigError as e:
        pytest.fail(str(e), pytrace=False)


@pytest.fixture(scope="session")
def world(live_cfg: LiveConfig, request: pytest.FixtureRequest) -> World:
    home = Path(tempfile.mkdtemp(prefix="hydradb-e2e-live-"))
    owns_database = live_cfg.database is None
    database = live_cfg.database or e2e_name()
    w = World(
        cfg=live_cfg,
        database=database,
        graph_database=e2e_name(),
        lifecycle_databases={"canonical": e2e_name(), "alias": e2e_name()},
        home=home,
    )
    request.config.stash[_DATABASE] = database
    created: list[str] = []

    def cleanup() -> None:
        w.cli_json("graph", "database", "delete", w.graph_database, "-y", database=None)
        for name in created:
            w.cli_json("database", "delete", name, "-y", database=None)
        remaining = w.cli_json("database", "list", database=None)
        leaked = [n for n in created if remaining.code != 0 or n in remaining.json().get("databases", [])]
        if w.cli_json("graph", "collections", "-d", w.graph_database, database=None).code == 0:
            leaked.append(w.graph_database)
        assert not leaked, f"e2e databases left behind: {leaked}"

    request.addfinalizer(cleanup)
    if owns_database:
        run = w.cli_json("database", "create", database, database=None)
        assert run.code == 0, run.describe()
        created.append(database)
    w.seeds["lifecycle.canonical"] = w.cli_json("database", "create", w.lifecycle_databases["canonical"], database=None)
    w.seeds["lifecycle.alias"] = w.cli("tenant", "create", w.lifecycle_databases["alias"], database=None)
    created.extend(w.lifecycle_databases.values())
    _await_ready(w, database)
    _seed(w)
    return w


# ── Results file ─────────────────────────────────────────────────────────────

_RESULTS = pytest.StashKey[list]()
_STARTED = pytest.StashKey[tuple]()
_DATABASE = pytest.StashKey[str]()


def _redact_report(report: pytest.TestReport) -> None:
    """Keep the API key out of failure output, whatever a repr or a captured stream holds."""
    key = os.environ.get("HYDRADB_E2E_API_KEY")
    if not key:
        return
    if report.longrepr is not None and key in str(report.longrepr):
        report.longrepr = str(report.longrepr).replace(key, "REDACTED")
    report.sections = [(title, text.replace(key, "REDACTED")) for title, text in report.sections]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    report = outcome.get_result()
    _redact_report(report)
    mark = item.get_closest_marker("scenario")
    if mark is None or LIVE_DIR not in Path(item.fspath).parents:
        return
    if report.when == "call" or (report.when == "setup" and not report.passed):
        finding = mark.kwargs.get("finding")
        if hasattr(report, "wasxfail") and report.skipped:
            status, detail = "known_issue", finding
        elif report.passed:
            status, detail = "pass", None
        elif report.skipped:
            status, detail = "skip", str(report.longrepr[-1]) if isinstance(report.longrepr, tuple) else "skipped"
        else:
            crash = getattr(report.longrepr, "reprcrash", None)
            message = crash.message if crash else report.longreprtext or "failed"
            status, detail = "fail", " ".join(message.split())[:300]
        entry = {"id": mark.args[0], "status": status, "duration_ms": int(report.duration * 1000)}
        if detail:
            entry["detail"] = detail
        item.config.stash[_RESULTS].append(entry)


def pytest_sessionfinish(session: pytest.Session) -> None:
    results = session.config.stash.get(_RESULTS, [])
    if not results or os.environ.get("HYDRADB_E2E") != "1":
        return
    started_mono, started_at = session.config.stash[_STARTED]
    from hydradb_cli import __version__

    doc = {
        "surface": "cli",
        "version": __version__,
        "base_url": os.environ.get("HYDRADB_E2E_BASE_URL", ""),
        "database": session.config.stash.get(_DATABASE, ""),
        "started_at": started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_ms": int((time.monotonic() - started_mono) * 1000),
        "scenarios": results,
    }
    if path := os.environ.get("HYDRADB_E2E_RESULTS"):
        Path(path).write_text(json.dumps(doc, indent=2) + "\n")
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
    lines = [f"hydradb CLI live e2e: {summary} in {doc['duration_ms'] / 1000:.0f}s"]
    lines += [f"  {r['status']:<11} {r['id']}" + (f"  ({r['detail']})" if r.get("detail") else "") for r in results]
    print("\n" + "\n".join(lines))
    if step := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(step, "a") as fh:
            fh.write(f"### hydradb CLI live e2e\n\n{summary} in {doc['duration_ms'] / 1000:.0f}s\n\n")
            for r in results:
                fh.write(f"- `{r['id']}`: {r['status']}" + (f" ({r['detail']})" if r.get("detail") else "") + "\n")
