"""A local stand-in for the HydraDB API that answers from recorded staging responses.

Each test run of the CLI gets its own path prefix, ``/run/<run_id>``, so one server can serve
many concurrent CLI processes: the run id selects the simulated result and keys the
request log. The CLI never notices, because ``HYDRADB_BASE_URL`` carries the prefix.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

FIXTURES = json.loads(Path(__file__).with_name("fixtures.json").read_text())["responses"]

SLOW_SECONDS = 15.0
NON_JSON_BODY = "<html><body>502 Bad Gateway</body></html>"

# (method, path pattern, fixture for a good answer, fixture for an empty answer)
ROUTES: list[tuple[str, re.Pattern[str], str, str | None]] = [
    (m, re.compile(p), ok, empty)
    for m, p, ok, empty in [
        ("POST", r"/context/ingest", "ingest.ok", None),
        ("POST", r"/context/list", "list.ok", "list.empty"),
        ("GET", r"/context/inspect", "inspect.ok", None),
        ("POST", r"/query", "query.ok", "query.empty"),
        ("GET", r"/context/status", "status.ok", None),
        ("GET", r"/context/relations", "relations.ok", "relations.empty"),
        ("GET", r"/context/[^/]+/subgraph", "subgraph.ok", "subgraph.empty"),
        ("DELETE", r"/context", "delete.ok", None),
        ("PATCH", r"/context/[^/]+/metadata", "update.ok", None),
        ("POST", r"/feedback", "feedback.ok", None),
        ("POST", r"/databases", "databases.create", None),
        ("DELETE", r"/databases", "databases.delete", None),
        ("GET", r"/databases/status", "databases.readiness", None),
        ("GET", r"/databases/stats", "databases.stats", None),
        ("GET", r"/databases/collections", "collections.ok", None),
        ("GET", r"/connectors", "connectors.empty", "connectors.empty"),
        ("POST", r"/byog/query", "graph.ok", "graph.empty"),
        ("GET", r"/byog/collections", "graph.collections", None),
        ("POST", r"/byog/databases", "graph.create", None),
        ("DELETE", r"/byog/databases", "graph.drop", None),
    ]
]


def route_for(method: str, path: str) -> tuple[str, re.Pattern[str], str, str | None] | None:
    """The route that serves ``method path`` (path without the run prefix), or None."""
    return next((r for r in ROUTES if r[0] == method and r[1].fullmatch(path)), None)


def _derived_error(status: int, code: str, message: str) -> dict[str, Any]:
    """A status the API cannot be made to return on demand, in the API's own recorded envelope."""
    fixture = copy.deepcopy(FIXTURES["error.400"])
    body = fixture["body"]
    body["detail"].update({"error_code": code, "message": message})
    body["error"].update({"code": code, "message": message})
    fixture["status"] = status
    return fixture


ERRORS: dict[str, dict[str, Any]] = {
    "400": FIXTURES["error.400"],
    "401": FIXTURES["error.401"],
    "403": _derived_error(403, "FORBIDDEN", "API key has no access to database sim-db"),
    "404": FIXTURES["error.404"],
    "429": {
        **_derived_error(429, "RATE_LIMITED", "Too many requests for this API key"),
        "headers": {"retry-after": "1"},
    },
    "500": _derived_error(500, "INTERNAL_ERROR", "simulated internal failure in the context service"),
    "503": {
        **_derived_error(503, "TENANT_INFRA_NOT_READY", "Database infrastructure is still being provisioned."),
        "headers": {"retry-after": "1"},
    },
}


def server_message(result: str) -> str | None:
    fixture = ERRORS.get(result)
    return fixture["body"]["error"]["message"] if fixture else None


@dataclass
class Recorded:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: Any


@dataclass
class Plan:
    result: str = "ok"


def _parse_body(content_type: str, raw: bytes) -> Any:
    if not raw:
        return None
    if content_type.startswith("application/json"):
        return json.loads(raw)
    if content_type.startswith("multipart/form-data"):
        message = BytesParser(policy=policy.default).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + raw)
        fields: dict[str, Any] = {}
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True) or b""
            filename = part.get_filename()
            value: Any = (
                {"filename": filename, "content": payload.decode("utf-8", "replace")} if filename else payload.decode()
            )
            fields.setdefault(name, []).append(value)
        return {k: v[0] if len(v) == 1 else v for k, v in fields.items()}
    return raw.decode("utf-8", "replace")


class Simulator:
    def __init__(self) -> None:
        self._plans: dict[str, Plan] = {}
        self._log: dict[str, list[Recorded]] = {}
        self._lock = threading.Lock()
        handler = type("Handler", (_Handler,), {"sim": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Simulator:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def base_url(self, run_id: str, plan: Plan) -> str:
        with self._lock:
            self._plans[run_id] = plan
            self._log[run_id] = []
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/run/{run_id}"

    def requests(self, run_id: str) -> list[Recorded]:
        with self._lock:
            return list(self._log.get(run_id, []))

    def _record(self, run_id: str, rec: Recorded) -> Plan:
        with self._lock:
            self._log.setdefault(run_id, []).append(rec)
            return self._plans.get(run_id, Plan())


def _per_file_ingest_answer(fixture: dict[str, Any], document_metadata: str) -> dict[str, Any]:
    """The recorded ingest answer with one result per uploaded file, as the API gives.

    The recording holds one item. A file upload carries one ``document_metadata``
    item per file, each with the id the CLI chose, so the answer repeats the
    recorded result once per file under that id.
    """
    try:
        items = json.loads(document_metadata)
    except (TypeError, ValueError):
        return fixture
    body = json.loads(json.dumps(fixture["body"]))
    data = body.get("data") or {}
    template = (data.get("results") or [{}])[0]
    data["results"] = [{**template, "id": item.get("id")} for item in items if isinstance(item, dict)]
    data["success_count"] = len(data["results"])
    return {**fixture, "body": body}


class _Handler(BaseHTTPRequestHandler):
    sim: Simulator

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle()

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle()

    def do_PUT(self) -> None:  # noqa: N802
        self._handle()

    def finish(self) -> None:
        with contextlib.suppress(OSError):
            super().finish()

    def _handle(self) -> None:
        url = urlsplit(self.path)
        match = re.match(r"/run/([^/]+)(/.*)", url.path)
        if not match:
            self._send(404, {}, "text", "no run prefix")
            return
        run_id, path = match.groups()
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        rec = Recorded(
            method=self.command,
            path=path,
            query=parse_qs(url.query),
            headers={k.lower(): v for k, v in self.headers.items()},
            body=_parse_body(self.headers.get("Content-Type", ""), raw),
        )
        plan = self.sim._record(run_id, rec)
        route = route_for(self.command, path)
        result = plan.result

        if result == "reset":
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.connection.close()
            self.close_connection = True
            return
        if result == "nonjson":
            self._send(200, {"content-type": "text/html"}, "text", NON_JSON_BODY)
            return
        if result == "empty_object":
            self._send(200, {"content-type": "application/json"}, "json", {})
            return
        if result in ERRORS:
            fixture = ERRORS[result]
            self._send(fixture["status"], fixture["headers"], fixture["kind"], fixture["body"])
            return
        if route is None:
            self._send(599, {"content-type": "text/plain"}, "text", f"simulator has no route for {self.command} {path}")
            return
        if result == "slow":
            time.sleep(SLOW_SECONDS)
        name = (route[3] if result == "empty_list" else None) or route[2]
        if name == "list.ok" and isinstance(rec.body, dict) and rec.body.get("type") == "memory":
            name = "list.memory"
        fixture = FIXTURES[name]
        if name == "ingest.ok" and isinstance(rec.body, dict) and "document_metadata" in rec.body:
            fixture = _per_file_ingest_answer(fixture, rec.body["document_metadata"])
        try:
            self._send(fixture["status"], fixture["headers"], fixture["kind"], fixture["body"])
        except (BrokenPipeError, ConnectionResetError):
            # A client that timed out on a slow answer has already hung up.
            if result != "slow":
                raise

    def _send(self, status: int, headers: dict[str, str], kind: str, body: Any) -> None:
        payload = (json.dumps(body) if kind == "json" else str(body)).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if "content-type" not in {h.lower() for h in headers}:
            self.send_header("Content-Type", "application/json" if kind == "json" else "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
