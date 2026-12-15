"""The billing refusals (HTTP 402 PLAN_LIMITED / DAILY_LIMIT / DAILY_READ_LIMIT).

A refused workspace stays refused until it pays (PLAN_LIMITED) or until
``resets_at`` (the daily limits), so the CLI sends the request once, prints one
plain line and exits 1, with no stack trace.
"""

import json
from unittest.mock import patch

import httpx
import pytest
from hydra_db import HydraDB as _SdkHydraDB
from typer.testing import CliRunner

import hydradb_cli.output
from hydradb_cli.config import save_config
from hydradb_cli.hydra import HydraDB, HydraDBClientError, billing_message
from hydradb_cli.main import app

runner = CliRunner()
_WIDE = {"COLUMNS": "300", "TERM": "dumb", "NO_COLOR": "1"}

UPGRADE = "https://app.hydradb.com/upgrade?ws=abc"
PLAN_LIMITED_BODY = {
    "success": False,
    "data": None,
    "error": {"code": "PLAN_LIMITED", "message": "This workspace needs a paid plan."},
    "meta": {"request_id": "rid-402", "api_version": "2"},
    "detail": {
        "success": False,
        "message": "This workspace needs a paid plan.",
        "error_code": "PLAN_LIMITED",
        "upgrade_url": UPGRADE,
        "state": "limited",
        "reason": "credit_expired",
    },
}
DAILY_BODY = {
    "success": False,
    "data": None,
    "error": {"code": "DAILY_READ_LIMIT", "message": "This read-only workspace has used today's reads."},
    "meta": {"request_id": "rid-daily", "api_version": "2"},
    "detail": {
        "success": False,
        "message": "This read-only workspace has used today's reads.",
        "error_code": "DAILY_READ_LIMIT",
        "upgrade_url": UPGRADE,
        "state": "limited",
        "counter": "reads",
        "limit": 100,
        "used": 100,
        "resets_at": "2026-12-16T00:00:00Z",
    },
}
PLAN_MESSAGE = f"Your HydraDB workspace is read-only until you add a plan: {UPGRADE}"
DAILY_MESSAGE = "Daily reads limit reached (100/100); resets at 2026-12-16T00:00:00Z"


@pytest.fixture(autouse=True)
def clean_config(tmp_path, monkeypatch):
    config_dir = tmp_path / ".hydradb"
    monkeypatch.setattr("hydradb_cli.config.CONFIG_DIR", config_dir)
    monkeypatch.setattr("hydradb_cli.config.CONFIG_FILE", config_dir / "config.json")
    for var in ("HYDRADB_API_KEY", "HYDRADB_BASE_URL", "HYDRADB_DATABASE", "HYDRADB_COLLECTION"):
        monkeypatch.delenv(var, raising=False)
    hydradb_cli.output._warned_deprecations.clear()
    save_config(api_key="test-key-abcdef1234567890", tenant_id="t1")


def _sdk_wrapper(body: dict, calls: list) -> HydraDB:
    """A real wrapper whose SDK answers every request with a 402 carrying ``body``."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(402, json=body)

    w = HydraDB(token="x", base_url="http://test.local", database="t1")
    w._sdk = _SdkHydraDB(
        token="x", base_url="http://test.local", httpx_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    return w


class TestErrorCarriesTheRefusal:
    def test_sdk_402_is_sent_once_and_keeps_code_and_upgrade_url(self):
        calls: list = []
        w = _sdk_wrapper(PLAN_LIMITED_BODY, calls)
        with pytest.raises(HydraDBClientError) as exc:
            w.databases.list()
        assert len(calls) == 1
        assert exc.value.status_code == 402
        assert exc.value.error_code == "PLAN_LIMITED"
        assert exc.value.error_fields["upgrade_url"] == UPGRADE
        assert billing_message(exc.value) == PLAN_MESSAGE

    def test_raw_402_keeps_the_daily_fields(self, monkeypatch):
        calls: list = []

        def post(url, **kw):
            calls.append(url)
            return httpx.Response(402, json=DAILY_BODY, request=httpx.Request("POST", url))

        monkeypatch.setattr(httpx, "post", post)
        w = HydraDB(token="x", base_url="http://test.local", database="t1")
        with pytest.raises(HydraDBClientError) as exc:
            w._raw_post("/query", json_body={})
        assert len(calls) == 1
        assert exc.value.error_code == "DAILY_READ_LIMIT"
        assert billing_message(exc.value) == DAILY_MESSAGE

    def test_code_falls_back_to_detail_error_code_and_default_url(self):
        e = HydraDBClientError.from_body(402, {"detail": {"error_code": "PLAN_LIMITED"}}, None, "refused")
        assert (
            billing_message(e)
            == "Your HydraDB workspace is read-only until you add a plan: https://app.hydradb.com/upgrade"
        )

    def test_other_errors_have_no_billing_message(self):
        assert billing_message(HydraDBClientError(429, "slow down")) is None
        free = HydraDBClientError.from_body(
            402, {"error": {"code": "FREE_PLAN_DEPRECATED"}, "detail": {"upgrade_url": UPGRADE}}, None, "Free plan"
        )
        assert billing_message(free) is None  # the server's own message is kept


class TestCommandShowsOneLine:
    def test_plan_limited_exits_1_with_the_message_and_no_traceback(self):
        calls: list = []
        w = _sdk_wrapper(PLAN_LIMITED_BODY, calls)
        with patch("hydradb_cli.commands._impl.get_wrapper", return_value=w):
            result = runner.invoke(app, ["database", "list"], env=_WIDE)
        assert result.exit_code == 1
        assert PLAN_MESSAGE in " ".join(result.output.split())
        assert "HTTP 402" not in result.output
        assert "Traceback" not in result.output
        assert not isinstance(result.exception, HydraDBClientError)
        assert len(calls) == 1

    def test_daily_limit_json_mode(self):
        calls: list = []
        w = _sdk_wrapper(DAILY_BODY, calls)
        with patch("hydradb_cli.commands._impl.get_wrapper", return_value=w):
            result = runner.invoke(app, ["-o", "json", "database", "list"])
        assert result.exit_code == 1
        err = json.loads(result.stderr)
        assert err["error"] == DAILY_MESSAGE
        assert err["request_id"] == "rid-daily"
        assert len(calls) == 1


class TestUploadStopsOnA402:
    def test_a_402_batch_is_not_resent_one_file_at_a_time(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        names = [f"n{i}.txt" for i in range(4)]
        for name in names:
            (tmp_path / name).write_text(f"note {name}")
        refused = HydraDBClientError.from_body(402, PLAN_LIMITED_BODY, "rid-402", "This workspace needs a paid plan.")

        class _W:
            def __init__(self):
                self.ingest_calls = 0
                self.context = self

            def list(self, **kw):
                return {"sources": []}

            def ingest(self, **kw):
                self.ingest_calls += 1
                raise refused

        w = _W()
        with patch("hydradb_cli.commands._impl.get_wrapper", return_value=w):
            result = runner.invoke(app, ["ingest", *names], env=_WIDE)
        assert result.exit_code == 1
        assert w.ingest_calls == 1
        assert PLAN_MESSAGE in " ".join(result.output.split())
