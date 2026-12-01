import json
from unittest.mock import patch

import httpx
import pytest
from hydra_db import HydraDB as SdkHydraDB
from typer.testing import CliRunner

from hydradb_cli.config import save_config
from hydradb_cli.hydra import HydraDB, HydraDBClientError
from hydradb_cli.main import app
from tests.test_wrapper import _multipart_fields


@pytest.fixture
def mock_api(tmp_path, monkeypatch):
    monkeypatch.setattr("hydradb_cli.config.CONFIG_DIR", tmp_path)
    monkeypatch.setattr("hydradb_cli.config.CONFIG_FILE", tmp_path / "config.json")
    for key in (
        "HYDRADB_API_KEY",
        "HYDRA_DB_API_KEY",
        "HYDRADB_APIKEY",
        "HYDRADB_DATABASE",
        "HYDRADB_COLLECTION",
        "HYDRADB_OUTPUT",
    ):
        monkeypatch.delenv(key, raising=False)
    save_config(api_key="synthetic", database="db", collection="col")

    def run(argv, *, layout="split", status=200, payload=None, probe_status=200):
        seen = []

        def handler(request):
            seen.append(request)
            if request.url.path == "/databases" and request.method == "GET":
                return httpx.Response(
                    probe_status,
                    json={"success": True, "data": {"details": [{"database": "db", "type": layout}]}},
                )
            data = payload if payload is not None else {"results": [], "updated": True}
            return httpx.Response(
                status,
                json={
                    "success": status < 400,
                    "data": data,
                    "meta": {"request_id": "wire-id", "warnings": [{"code": "opaque", "message": "notice"}]},
                },
            )

        transport = httpx.Client(transport=httpx.MockTransport(handler))
        wrapper = HydraDB(token="synthetic", base_url="http://test.local", database="db", collection="col")
        wrapper._sdk = SdkHydraDB(token="synthetic", base_url="http://test.local", httpx_client=transport)
        with (
            patch("hydradb_cli.commands._impl.get_wrapper", return_value=wrapper),
            patch("hydradb_cli.hydra.client.httpx.post", side_effect=transport.post),
            patch("hydradb_cli.hydra.client.httpx.get", side_effect=transport.get),
        ):
            result = CliRunner().invoke(app, argv, env={"COLUMNS": "240", "NO_COLOR": "1", "TERM": "dumb"})
        return result, seen

    return run


@pytest.mark.parametrize("layout, probe_status", [("split", 200), ("split", 503), ("unified", 200)])
def test_ingest_acl_respects_layout_and_preserves_false_controls(mock_api, layout, probe_status):
    args = ["--type", "knowledge"] if layout == "split" else []
    result, seen = mock_api(
        ["-o", "json", "ingest", "--text", "notes", *args, "--acl", "alice", "--no-infer", "--no-upsert"],
        layout=layout,
        probe_status=probe_status,
    )
    assert result.exit_code == 0, result.output
    writes = [request for request in seen if request.method == "POST"]
    assert len(writes) == 1
    if layout == "split":
        fields = _multipart_fields(writes[0])
        assert fields["database"] == "db" and fields["collection"] == "col"
        assert fields["type"] == "knowledge" and fields["upsert"] == "false"
        assert json.loads(fields["app_knowledge"]) == [
            {"id": "", "content": {"text": "notes"}, "infer": False, "acl": ["alice"]}
        ]
    else:
        body = json.loads(writes[0].content)
        assert "type" not in body
        assert body["context"] == [{"text": "notes", "enrich": False, "upsert": False, "acl": ["alice"]}]
    output = json.loads(result.stdout)
    assert output["request_id"] == "wire-id"
    assert output["warnings"] == [{"code": "opaque", "message": "notice"}]
    assert "opaque" in result.stderr


@pytest.mark.parametrize("metadata", [{}, {"off": False, "zero": 0, "empty": "", "null": None, "items": []}])
@pytest.mark.parametrize("explicit_scope", [False, True])
def test_update_keeps_private_acl_metadata_and_scope(mock_api, metadata, explicit_scope):
    scope = ["--database", "override", "--collection", "other"] if explicit_scope else []
    result, seen = mock_api(
        ["-o", "json", "update", "item", "--private", "--additional-metadata", json.dumps(metadata), *scope]
    )
    assert result.exit_code == 0, result.output
    assert len(seen) == 1 and seen[0].method == "PATCH"
    body = json.loads(seen[0].content)
    assert body["acl"] == []
    assert body["additional_metadata"] == metadata
    assert body["database"] == ("override" if explicit_scope else "db")
    assert body["collection"] == ("other" if explicit_scope else "col")
    assert json.loads(result.stdout)["request_id"] == "wire-id"


def test_empty_update_metadata_is_forwarded_when_explicit(mock_api):
    result, seen = mock_api(["update", "item", "--additional-metadata", "{}"])
    assert result.exit_code == 0, result.output
    assert json.loads(seen[0].content)["additional_metadata"] == {}


@pytest.mark.parametrize("flag, expected", [("--upsert", "true"), ("--no-upsert", "false")])
def test_split_knowledge_forwards_explicit_upsert(mock_api, flag, expected):
    result, seen = mock_api(["ingest", "--type", "knowledge", "--text", "notes", flag])
    assert result.exit_code == 0, result.output
    request = next(request for request in seen if request.method == "POST")
    assert _multipart_fields(request)["upsert"] == expected


def test_hidden_empty_instruction_is_forwarded_on_unified_ingest(mock_api):
    result, seen = mock_api(["ingest", "--text", "notes", "--instructions", ""], layout="unified")
    assert result.exit_code == 0, result.output
    request = next(request for request in seen if request.method == "POST")
    assert json.loads(request.content)["context"][0]["instructions"] == ""
    help_result = CliRunner().invoke(app, ["ingest", "--help"])
    assert help_result.exit_code == 0 and "--instructions" not in help_result.stdout


def test_feedback_unwraps_only_the_transport_envelope(monkeypatch):
    payload = {"success": False, "data": None, "warnings": None, "scope": {}, "zero": 0, "empty": ""}
    warning = {"code": "opaque", "message": "notice"}
    transport = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"success": True, "data": payload, "meta": {"request_id": "wire-id", "warnings": [warning]}}
            )
        )
    )
    monkeypatch.setattr("hydradb_cli.hydra.client.httpx.post", transport.post)
    wrapper = HydraDB(token="synthetic", base_url="http://test.local", database="db")
    result = wrapper.feedback.submit(request_id="query-id", feedback="useful")
    assert result == {**payload, "request_id": "wire-id", "response_warnings": [warning]}


@pytest.mark.parametrize("operation", ["create", "ingest", "unified", "update"])
def test_overlapping_writes_remain_single_attempt(monkeypatch, operation):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(500, json={"message": "outcome unknown"})

    transport = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("hydradb_cli.hydra.client.httpx.post", transport.post)
    wrapper = HydraDB(token="synthetic", base_url="http://test.local", database="db", collection="col")
    wrapper._sdk = SdkHydraDB(token="synthetic", base_url="http://test.local", httpx_client=transport)
    calls = {
        "create": lambda: wrapper.databases.create(database="new", layout="unified"),
        "ingest": lambda: wrapper.context.ingest(kind="knowledge", text="notes", acl=[]),
        "unified": lambda: wrapper.context.ingest_context([{"text": "notes", "instructions": ""}]),
        "update": lambda: wrapper.context.update(id="item", acl=[], additional_metadata={}),
    }
    with pytest.raises(HydraDBClientError) as error:
        calls[operation]()
    assert error.value.status_code == 500
    assert len(seen) == 1


@pytest.mark.parametrize("path", ["/query", "/context/ingest", "/databases"])
def test_raw_paths_reject_non_json_success(monkeypatch, path):
    transport = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="not JSON")))
    monkeypatch.setattr("hydradb_cli.hydra.client.httpx.post", transport.post)
    wrapper = HydraDB(token="synthetic", base_url="http://test.local", database="db")
    with pytest.raises(HydraDBClientError, match="expected a JSON response"):
        wrapper._raw_post(path, json_body={})
