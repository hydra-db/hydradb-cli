"""Record the simulator's fixtures from a real HydraDB API.

    HYDRADB_E2E_BASE_URL=... HYDRADB_E2E_API_KEY=... python -m tests.e2e.sim.record

Creates a throwaway database and graph database, makes one good call per route family the
CLI uses plus the error and empty cases the API can be made to produce on demand (a bad
key, a missing id, an invalid body), and writes every status, kept header and body to
``fixtures.json``. The API key and presigned URLs are redacted. Both databases are
deleted at the end, also on failure.
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from tests.e2e.harness import CONNECTOR_METADATA, HarnessApi, LiveConfig, e2e_name

FIXTURES = Path(__file__).with_name("fixtures.json")
KEPT_HEADERS = ("content-type", "retry-after")
PRESIGNED = re.compile(r"https://[^\"\s]*(X-Amz-Signature|Signature=)[^\"\s]*")


def _redact(text: str, key: str) -> str:
    return PRESIGNED.sub("https://presigned.example.invalid/redacted", text.replace(key, "REDACTED"))


def _capture(resp: httpx.Response, key: str) -> dict[str, Any]:
    text = _redact(resp.text, key)
    try:
        body: Any = json.loads(text)
        kind = "json"
    except ValueError:
        body, kind = text, "text"
    headers = {h: resp.headers[h] for h in KEPT_HEADERS if h in resp.headers}
    return {
        "request": f"{resp.request.method} {resp.request.url.path}",
        "status": resp.status_code,
        "headers": headers,
        "kind": kind,
        "body": body,
    }


def _wait(predicate, what: str, budget: float = 600, every: float = 5) -> None:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(every)
    raise TimeoutError(f"timed out waiting for {what}")


def record(cfg: LiveConfig) -> dict[str, Any]:
    api = HarnessApi(cfg.base_url, cfg.api_key)
    bad = HarnessApi(cfg.base_url, "sk-invalid-e2e-recording-key")
    db, gdb = e2e_name(), e2e_name()
    out: dict[str, Any] = {}

    def keep(name: str, resp: httpx.Response) -> httpx.Response:
        out[name] = _capture(resp, cfg.api_key)
        print(f"{name}: {resp.status_code}", file=sys.stderr)
        return resp

    keep("databases.create", api.request("POST", "/databases", json={"database": db}))
    try:
        _wait(
            lambda: (
                api.request("GET", "/databases/status", params={"database": db})
                .json()
                .get("data", {})
                .get("infra", {})
                .get("ready_for_ingestion")
                is True
            ),
            "database readiness",
        )
        keep("databases.readiness", api.request("GET", "/databases/status", params={"database": db}))
        keep("graph.create", api.request("POST", "/byog/databases", json={"database": gdb}))

        keep("error.401", bad.request("GET", "/databases/status", params={"database": db}))
        keep("error.404", api.request("GET", "/context/inspect", params={"database": db, "id": "e2e-missing-id"}))
        keep("error.400", api.request("POST", "/context/list", json={"database": db, "page_size": 1000}))
        keep(
            "error.400.unsupported_key",
            api.request(
                "POST",
                "/context/ingest",
                data={"database": db, "type": "knowledge", "document_metadata": json.dumps([{"title": "x"}])},
                files={"documents": ("note.md", b"# note\nbody", "text/markdown")},
            ),
        )

        keep("list.empty", api.request("POST", "/context/list", json={"database": db, "type": "knowledge"}))
        keep(
            "query.empty",
            api.request("POST", "/query", json={"database": db, "type": "knowledge", "query": "nothing here"}),
        )
        keep(
            "relations.empty",
            api.request("GET", "/context/relations", params={"database": db, "id": "e2e-missing-id"}),
        )
        keep("subgraph.empty", api.request("GET", "/context/e2e-missing-id/subgraph", params={"database": db}))
        keep("connectors.empty", api.request("GET", "/connectors"))
        keep(
            "graph.empty",
            api.request(
                "POST", "/byog/query", json={"database": gdb, "collection": "people", "query": "MATCH (n) RETURN n"}
            ),
        )

        text = "The zephyr ledger is owned by the Atlas team."
        keep(
            "ingest.ok",
            api.request(
                "POST",
                "/context/ingest",
                data={
                    "database": db,
                    "type": "knowledge",
                    "app_knowledge": json.dumps(
                        [{"id": "rec-k1", "title": "Zephyr ownership", "content": {"text": text}}]
                    ),
                },
            ),
        )
        api.ingest_app_knowledge(
            db,
            {
                "id": "rec-wide",
                "title": "Failover drill thread",
                "content": {"text": "The failover drill for the ledger runs every Tuesday."},
                "additional_metadata": CONNECTOR_METADATA,
            },
        )
        api.request(
            "POST",
            "/context/ingest",
            data={
                "database": db,
                "type": "memory",
                "memories": json.dumps([{"text": "Grace prefers tabs.", "source_id": "rec-m1", "title": "Grace tabs"}]),
            },
        )

        def terminal() -> bool:
            body = api.request(
                "GET", "/context/status", params={"database": db, "ids": ["rec-k1", "rec-wide", "rec-m1"]}
            ).json()
            states = [s.get("indexing_status") for s in body.get("data", {}).get("statuses", [])]
            return len(states) == 3 and all(s in ("completed", "errored", "failed") for s in states)

        _wait(terminal, "ingestion")
        keep("status.ok", api.request("GET", "/context/status", params={"database": db, "ids": ["rec-k1", "rec-wide"]}))
        listed = keep("list.ok", api.request("POST", "/context/list", json={"database": db, "type": "knowledge"}))
        keep("list.memory", api.request("POST", "/context/list", json={"database": db, "type": "memory"}))
        keep("inspect.ok", api.request("GET", "/context/inspect", params={"database": db, "id": "rec-k1"}))
        query = keep(
            "query.ok",
            api.request(
                "POST", "/query", json={"database": db, "type": "knowledge", "query": "who owns the zephyr ledger"}
            ),
        )
        keep("relations.ok", api.request("GET", "/context/relations", params={"database": db, "id": "rec-k1"}))
        keep("subgraph.ok", api.request("GET", "/context/rec-k1/subgraph", params={"database": db}))
        request_id = (query.json().get("meta") or {}).get("request_id", "")
        keep(
            "feedback.ok",
            api.request(
                "POST",
                "/feedback",
                json={"database": db, "request_id": request_id, "feedback": "found it", "source": "user"},
            ),
        )
        keep("collections.ok", api.request("GET", "/databases/collections", params={"database": db}))
        keep("databases.stats", api.request("GET", "/databases/stats", params={"database": db}))
        keep(
            "graph.write",
            api.request(
                "POST",
                "/byog/query",
                json={
                    "database": gdb,
                    "collection": "people",
                    "query": "CREATE (n:Person {id: 1, pid: $pid, name: $name})",
                    "params": {"pid": "p1", "name": "Ada"},
                },
            ),
        )
        keep(
            "graph.ok",
            api.request(
                "POST",
                "/byog/query",
                json={
                    "database": gdb,
                    "collection": "people",
                    "query": "MATCH (n:Person) RETURN n.pid AS pid, n.name AS name",
                },
            ),
        )
        keep("graph.collections", api.request("GET", "/byog/collections", params={"database": gdb}))
        collection = next(s["collection"] for s in listed.json()["data"]["sources"] if s["id"] == "rec-k1")
        keep(
            "update.ok",
            api.request(
                "PATCH",
                "/context/rec-k1/metadata",
                json={"database": db, "collection": collection, "acl": ["user_email:alice@e2e.hydradb.test"]},
            ),
        )
        keep(
            "delete.ok",
            api.request("DELETE", "/context", json={"database": db, "ids": ["rec-k1"], "type": "knowledge"}),
        )
    finally:
        keep("graph.drop", api.request("DELETE", "/byog/databases", json={"database": gdb}))
        keep("databases.delete", api.request("DELETE", "/databases", params={"database": db}))

    out = json.loads(json.dumps(out).replace(gdb, "e2e-cli-recorded-g").replace(db, "e2e-cli-recorded"))
    return {"recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "responses": out}


def main() -> None:
    cfg = LiveConfig.from_env()
    data = record(cfg)
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if cfg.api_key in text:
        raise SystemExit("refusing to write fixtures: the API key survived redaction")
    FIXTURES.write_text(text)
    print(f"wrote {FIXTURES}", file=sys.stderr)


if __name__ == "__main__":
    main()
