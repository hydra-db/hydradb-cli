"""Database deletion contract through the released SDK and CLI."""

import json

import httpx
import pytest
from hydra_db import HydraDB as SdkHydraDB
from typer.testing import CliRunner

from hydradb_cli.hydra import HydraDB, HydraDBClientError
from hydradb_cli.main import app

ACCEPTED = {
    "database": "db",
    "tenant_id": "db",
    "status": "deletion_scheduled",
    "message": "Deletion scheduled for background cleanup",
}
CONFLICT = {
    "success": False,
    "error": {"code": "DATABASE_MAPPING_CHANGED", "message": "Check the current database before retrying."},
    "detail": {"error_code": "OLD_CODE", "message": "Stale compatibility wording"},
}


def _wrapper(handler):
    wrapper = HydraDB(token="offline", base_url="https://offline.invalid")
    wrapper._sdk = SdkHydraDB(
        token="offline",
        base_url="https://offline.invalid",
        httpx_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return wrapper


@pytest.mark.parametrize("status", [200, 202])
def test_database_delete_unwraps_accepted_payload_with_released_sdk(status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"success": True, "data": ACCEPTED, "error": None, "meta": {}})

    assert _wrapper(handler).databases.delete(database="db") == ACCEPTED
    assert len(requests) == 1
    assert requests[0].method == "DELETE"
    assert requests[0].url.path == "/databases"
    assert dict(requests[0].url.params) == {"database": "db"}
    assert requests[0].headers["API-Version"] == "2"


@pytest.mark.parametrize("later_accepts", [False, True])
def test_database_delete_does_not_retry_mapping_conflict(monkeypatch, later_accepts):
    monkeypatch.setattr("hydra_db.core.http_client.time.sleep", lambda _: None)
    requests = []

    def handler(request):
        requests.append(request)
        if later_accepts and len(requests) > 1:
            return httpx.Response(202, json={"success": True, "data": ACCEPTED})
        return httpx.Response(409, json=CONFLICT)

    with pytest.raises(HydraDBClientError) as error:
        _wrapper(handler).databases.delete(database="db")
    assert error.value.status_code == 409
    assert error.value.detail == CONFLICT["error"]["message"]
    assert len(requests) == 1


def test_database_delete_does_not_retry_ambiguous_transport_failure(monkeypatch):
    monkeypatch.setattr("hydra_db.core.http_client.time.sleep", lambda _: None)
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx.ConnectError("offline", request=request)

    with pytest.raises(HydraDBClientError) as error:
        _wrapper(handler).databases.delete(database="db")
    assert error.value.status_code == 0
    assert len(requests) == 1


@pytest.mark.parametrize("command", ["database", "tenant"])
@pytest.mark.parametrize("status", [200, 202])
def test_cli_reports_background_cleanup_as_scheduled(monkeypatch, command, status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"success": True, "data": ACCEPTED})

    monkeypatch.setattr("hydradb_cli.commands._impl.get_wrapper", lambda: _wrapper(handler))
    result = CliRunner().invoke(app, [command, "delete", "db", "--yes"])
    assert result.exit_code == 0, result.output
    assert "scheduled for deletion" in result.output
    assert "background" in result.output
    assert "deleted." not in result.output
    assert len(requests) == 1


def test_cli_keeps_completed_database_delete_message(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={"success": True, "data": {**ACCEPTED, "status": "deleted"}})

    monkeypatch.setattr("hydradb_cli.commands._impl.get_wrapper", lambda: _wrapper(handler))
    result = CliRunner().invoke(app, ["database", "delete", "db", "--yes"])
    assert result.exit_code == 0, result.output
    assert "deleted." in result.output
    assert "scheduled" not in result.output


def test_cli_json_delete_keeps_accepted_payload(monkeypatch):
    def handler(request):
        return httpx.Response(202, json={"success": True, "data": ACCEPTED})

    monkeypatch.setattr("hydradb_cli.commands._impl.get_wrapper", lambda: _wrapper(handler))
    result = CliRunner().invoke(app, ["--output", "json", "database", "delete", "db", "--yes"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ACCEPTED


def test_cli_mapping_conflict_uses_authoritative_message_without_retry(monkeypatch):
    monkeypatch.setattr("hydra_db.core.http_client.time.sleep", lambda _: None)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(409, json=CONFLICT)

    monkeypatch.setattr("hydradb_cli.commands._impl.get_wrapper", lambda: _wrapper(handler))
    result = CliRunner().invoke(app, ["database", "delete", "db", "--yes"])
    assert result.exit_code != 0
    assert CONFLICT["error"]["message"] in result.output
    assert "Stale compatibility" not in result.output
    assert "409" in result.output
    assert len(requests) == 1
