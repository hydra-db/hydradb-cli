import json

import httpx
import pytest
from hydra_db import HydraDB as SDKHydraDB
from typer.testing import CliRunner

from hydradb_cli.commands import _impl
from hydradb_cli.hydra import HydraDB, HydraDBClientError, billing_message
from hydradb_cli.main import app

MESSAGE = "This call is not part of a claimable database. Ask the owner to claim it using the original claim link."
CODES = ["PLAN_LIMITED", "DAILY_READ_LIMIT", "DAILY_LIMIT"]


def body(code, claimable=True):
    return {
        "success": False,
        "data": None,
        "error": {"code": code, "message": MESSAGE},
        "detail": {
            "error_code": code,
            "message": MESSAGE,
            "claimable": claimable,
            "counter": "thinking_queries",
            "used": 0,
            "limit": 0,
            "resets_at": "2027-01-01T00:00:00Z",
        },
        "meta": {"request_id": "body-request"},
    }


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("mode", ["json", "human"])
def test_claimable_cli_preserves_recovery_and_sends_once(code, mode, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HYDRADB_API_KEY", "offline-placeholder")
    monkeypatch.setenv("HYDRADB_DATABASE", "db")
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    monkeypatch.setattr("socket.socket.connect", lambda *args, **kwargs: pytest.fail("external connection"))
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            402,
            json=body(code),
            headers={"x-request-id": "claimable-request", "Retry-After": "0"},
        )

    wrapper = HydraDB(token="offline-placeholder", base_url="https://offline.invalid", database="db")
    wrapper._sdk = SDKHydraDB(
        token="offline-placeholder",
        base_url="https://offline.invalid",
        httpx_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(_impl, "get_wrapper", lambda: wrapper)
    result = CliRunner().invoke(app, (["-o", "json"] if mode == "json" else []) + ["ingest", "--text", "offline note"])
    assert result.exit_code == 1
    assert result.stdout == ""
    if mode == "json":
        error = json.loads(result.stderr)
        assert error["success"] is False
        assert error["request_id"] == "claimable-request"
        assert error["error"] == MESSAGE
    else:
        assert MESSAGE in " ".join(result.stderr.split())
        assert "claimable-request" in result.stderr
    assert "app.hydradb.com/upgrade" not in result.stderr
    assert len(calls) == 1


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("claimable", [None, False, "true", 1, {}, []])
def test_only_strict_claimable_true_bypasses_billing_summary(code, claimable):
    error = HydraDBClientError.from_body(402, body(code, claimable), "request", MESSAGE)
    expected = (
        "Your HydraDB workspace is read-only until you add a plan: https://app.hydradb.com/upgrade"
        if code == "PLAN_LIMITED"
        else "Daily thinking_queries limit reached (0/0); resets at 2027-01-01T00:00:00Z"
    )
    assert billing_message(error) == expected


@pytest.mark.parametrize("code", CODES)
def test_claimable_raw_error_keeps_server_message(code):
    error = HydraDBClientError.from_body(402, body(code), "request", MESSAGE)
    assert billing_message(error) == MESSAGE
    assert error.detail == MESSAGE
