"""What both e2e tiers share: running the real ``hydradb`` binary, and the harness's own API calls.

Nothing here imports ``hydradb_cli``. The suite drives the installed entry point the way a
user does, so a test can only observe what a user can.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import string
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

HARNESS_HEADER = {"X-HydraDB-E2E-Harness": "1"}

# Shaped like what a Slack or GitHub connector stores: 13 keys, about 650 characters of JSON.
CONNECTOR_METADATA: dict[str, Any] = {
    "app_provider": "slack",
    "connector_id": "conn_01HZXABCDEFGHJKMNPQRSTVWXY",
    "channel_id": "C0123456789",
    "channel_name": "payments-oncall-escalations",
    "slack_ts": "1732780000.000100",
    "thread_ts": "1732779000.000200",
    "author_name": "Ada Lovelace",
    "author_email": "ada.lovelace@example.com",
    "github_repo": "hydra-db/hydradb-cli",
    "github_issue_number": 4242,
    "permalink": "https://example.slack.com/archives/C0123456789/p1732780000000100?thread_ts=1732779000.000200",
    "labels": ["oncall", "payments", "failover", "ledger", "drill"],
    "summary": "Weekly failover drill for the ledger service; escalation path runs through payments on-call first.",
}


def hydradb_executable() -> str:
    """The console script installed next to the interpreter running the tests."""
    candidate = Path(sys.executable).parent / "hydradb"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("hydradb")
    if not found:
        raise RuntimeError("the hydradb entry point is not installed; run `pip install -e .[dev]` first")
    return found


@dataclass
class Run:
    args: list[str]
    code: int
    stdout: str
    stderr: str
    seconds: float

    @property
    def output(self) -> str:
        return self.stdout + self.stderr

    def json(self) -> Any:
        return json.loads(self.stdout)

    def describe(self) -> str:
        return f"hydradb {' '.join(self.args)} -> exit {self.code}\nstdout: {self.stdout[-2000:]}\nstderr: {self.stderr[-2000:]}"


def run_cli(
    args: list[str],
    *,
    home: Path,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    timeout: float = 120,
) -> Run:
    """Run ``hydradb`` with an isolated HOME and only the HydraDB variables given in ``env``."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("HYDRADB_", "HYDRA_DB_"))}
    clean.update(
        {
            "HOME": str(home),
            "NO_COLOR": "1",
            "COLUMNS": "240",
            "TERM": "dumb",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    clean.update(env or {})
    started = time.monotonic()
    proc = subprocess.run(  # noqa: S603 - the argv is the CLI under test
        [hydradb_executable(), *args],
        input=stdin if stdin is not None else "",
        capture_output=True,
        text=True,
        env=clean,
        timeout=timeout,
        check=False,
    )
    return Run(args, proc.returncode, proc.stdout, proc.stderr, time.monotonic() - started)


def e2e_name() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    suffix = "".join(random.choices(string.ascii_lowercase, k=4))  # noqa: S311 - a name, not a secret
    return f"e2e-cli-{stamp}-{suffix}"


class LiveConfigError(Exception):
    pass


@dataclass(frozen=True)
class LiveConfig:
    base_url: str
    api_key: str = field(repr=False)
    database: str | None = None

    @classmethod
    def from_env(cls) -> LiveConfig:
        missing = [name for name in ("HYDRADB_E2E_BASE_URL", "HYDRADB_E2E_API_KEY") if not os.environ.get(name)]
        if missing:
            raise LiveConfigError(f"HYDRADB_E2E=1 but {', '.join(missing)} is not set")
        return cls(
            base_url=os.environ["HYDRADB_E2E_BASE_URL"].rstrip("/"),
            api_key=os.environ["HYDRADB_E2E_API_KEY"],
            database=os.environ.get("HYDRADB_E2E_DATABASE") or None,
        )

    def cli_env(self, database: str | None = None) -> dict[str, str]:
        env = {"HYDRADB_API_KEY": self.api_key, "HYDRADB_BASE_URL": self.base_url}
        if database:
            env["HYDRADB_DATABASE"] = database
        return env


class HarnessApi:
    """Direct API calls the suite makes for itself, never on behalf of the CLI.

    Every request carries ``X-HydraDB-E2E-Harness: 1`` so the recording proxy in the
    hydradb-application harness can tell these from the surface's own traffic.
    """

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}", "API-Version": "2", **HARNESS_HEADER}

    def request(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> httpx.Response:
        merged = {**self._headers, **(headers or {})}
        return httpx.request(method, f"{self.base_url}{path}", headers=merged, timeout=60, **kwargs)

    def ingest_app_knowledge(self, database: str, item: dict[str, Any]) -> httpx.Response:
        return self.request(
            "POST",
            "/context/ingest",
            data={"database": database, "type": "knowledge", "app_knowledge": json.dumps([item])},
        )

    def set_acl(self, database: str, collection: str, source_id: str, acl: list[str]) -> httpx.Response:
        """Replace an item's whole ACL. The CLI has no command that does this (F-cli-acl-1)."""
        body = {"database": database, "collection": collection, "acl": acl}
        return self.request("PATCH", f"/context/{quote(source_id, safe='')}/metadata", json=body)

    def visible_ids(self, database: str, kind: str, acl: list[str]) -> set[str]:
        """The ids ``list`` returns to a reader with these principals, read without the CLI."""
        resp = self.request(
            "POST", "/context/list", json={"database": database, "type": kind, "acl": acl, "page_size": 100}
        )
        resp.raise_for_status()
        data = resp.json()["data"]
        data = data.get("inner", data)
        return {s.get("id") or s.get("memory_id") for s in data.get("sources") or data.get("user_memories") or []}
