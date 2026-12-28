"""Unit tests for the hand-owned SDK wrapper (``hydradb_cli.hydra``).

The wrapper is exercised against the real SDK wired to an ``httpx.MockTransport``
so genuine request-building and response-parsing run, plus a few direct unit
tests for envelope unwrapping and error translation.
"""

import json
import types

import httpx
import pytest
from hydra_db import HydraDB as _SdkHydraDB
from hydra_db.core.api_error import ApiError
from hydra_db.errors.bad_request_error import BadRequestError
from hydra_db.errors.not_found_error import NotFoundError
from hydra_db.types.handler_error_response import HandlerErrorResponse

from hydradb_cli.hydra import HydraDB, HydraDBClientError
from hydradb_cli.hydra.client import (
    _bool_str,
    _Connectors,
    _is_envelope,
    _redirect_origin,
    _Resource,
    _split_body,
    _unwrap,
)


def _multipart_fields(request: httpx.Request) -> dict:
    """Parse a multipart request body into {field name: text value}."""
    content_type = request.headers.get("content-type", "")
    boundary = content_type.split("boundary=", 1)[1].encode()
    fields = {}
    for part in request.content.split(b"--" + boundary):
        if b'name="' not in part or b"\r\n\r\n" not in part:
            continue
        name = part.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        value = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
        fields[name] = value.decode(errors="replace")
    return fields


class _FakeEnvelope:
    def __init__(self, data):
        self.data = data
        self.success = True
        self.meta = None


def _wrapper_with_response(response_json, status=200, captured=None):
    """Build a wrapper whose SDK returns ``response_json`` for any request."""

    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured["request"] = request
        return httpx.Response(status, json=response_json)

    w = HydraDB(token="x", base_url="http://test.local", database="db_test", collection="col_test")
    w._sdk = _SdkHydraDB(
        token="x", base_url="http://test.local", httpx_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    return w


class TestUnwrap:
    def test_is_envelope_true(self):
        assert _is_envelope(_FakeEnvelope({"a": 1}))

    def test_is_envelope_false_for_plain_dict_model(self):
        class Bare:
            chunks = []

        assert not _is_envelope(Bare())

    def test_unwrap_returns_data(self):
        assert _unwrap(_FakeEnvelope({"chunks": [1]})) == {"chunks": [1]}

    def test_unwrap_null_data_is_empty_dict(self):
        assert _unwrap(_FakeEnvelope(None)) == {}

    def test_bool_str(self):
        assert _bool_str(True) == "true"
        assert _bool_str(False) == "false"
        assert _bool_str(None) is None


class TestQuery:
    def test_query_unwraps_and_scopes(self):
        captured = {}
        env = {"success": True, "data": {"chunks": [{"chunk_content": "hi", "relevancy_score": 0.9}]}, "meta": {}}
        w = _wrapper_with_response(env, captured=captured)
        result = w.context.query(query="q", kind="memory")
        assert result["chunks"][0]["chunk_content"] == "hi"
        body = json.loads(captured["request"].content)
        assert body["type"] == "memory"
        assert body["database"] == "db_test"
        assert body["collection"] == "col_test"

    @staticmethod
    def _wrapper_on(handler, monkeypatch):
        """A wrapper whose SDK client follows redirects, as the real one does.

        A bare ``httpx.post`` is routed to the same mock, so a query that leaves the
        SDK transport is seen by the test instead of reaching the network.
        """
        transport = httpx.MockTransport(handler)
        w = HydraDB(token="x", base_url="http://test.local", database="db_test", collection="col_test")
        w._sdk = _SdkHydraDB(
            token="x",
            base_url="http://test.local",
            httpx_client=httpx.Client(transport=transport, follow_redirects=True),
        )
        monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Client(transport=transport).post(url, **kw))
        return w

    def test_query_with_titles_sends_them_through_the_sdk(self, monkeypatch):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": True, "data": {"chunks": []}, "meta": {}})

        w = self._wrapper_on(handler, monkeypatch)
        assert w.context.query(query="q", titles=["Smith, John", "Q3 Roadmap.md"]) == {"chunks": []}
        assert w.context.query(query="q", titles=[]) == {"chunks": []}

        assert [r.url.path for r in seen] == ["/query", "/query"]
        body = json.loads(seen[0].content)
        assert body["titles"] == ["Smith, John", "Q3 Roadmap.md"]
        assert body["database"] == "db_test"
        assert body["collection"] == "col_test"
        assert "titles" not in json.loads(seen[1].content)

    @pytest.mark.parametrize("status", [429, 503])
    def test_query_with_titles_retries_a_transient_failure(self, status, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda _seconds: None)
        statuses = [status, status, 200]

        def handler(request: httpx.Request) -> httpx.Response:
            code = statuses.pop(0)
            if code != 200:
                return httpx.Response(code, json={"error": {"message": "try again"}})
            return httpx.Response(
                200, json={"success": True, "data": {"chunks": [{"chunk_content": "hi"}]}, "meta": {}}
            )

        w = self._wrapper_on(handler, monkeypatch)
        assert w.context.query(query="q", titles=["Q3 Roadmap.md"]) == {"chunks": [{"chunk_content": "hi"}]}
        assert statuses == []

    def test_query_with_titles_follows_a_redirect_like_a_plain_query(self, monkeypatch):
        hosts = []

        def handler(request: httpx.Request) -> httpx.Response:
            hosts.append(request.url.host)
            if request.url.host == "test.local":
                return httpx.Response(308, headers={"location": "http://moved.local/query"})
            return httpx.Response(
                200, json={"success": True, "data": {"chunks": [{"chunk_content": "hi"}]}, "meta": {}}
            )

        w = self._wrapper_on(handler, monkeypatch)
        plain = w.context.query(query="q")
        assert w.context.query(query="q", titles=["Q3 Roadmap.md"]) == plain == {"chunks": [{"chunk_content": "hi"}]}
        assert hosts == ["test.local", "moved.local"] * 2


class TestIngest:
    def test_ingest_memory_encodes_memories(self):
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {"success_count": 1}, "meta": {}}, captured=captured)
        w.context.ingest(kind="memory", text="dark mode", title="pref")
        request = captured["request"]
        assert request.headers["content-type"].startswith("multipart/form-data")
        assert b'name="memories"' in request.content
        assert b"dark mode" in request.content
        assert b'name="app_knowledge"' not in request.content

    def test_ingest_knowledge_text_uses_app_knowledge(self):
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        w.context.ingest(kind="knowledge", text="report", title="Q3")
        request = captured["request"]
        assert request.headers["content-type"].startswith("multipart/form-data")
        # Text knowledge goes through app_knowledge (preserves a client id),
        # never the v1 app_sources field or a raw documents upload.
        assert b'name="app_knowledge"' in request.content
        assert b'name="type"' in request.content
        assert b"knowledge" in request.content
        assert b'name="app_sources"' not in request.content
        assert b'name="documents"' not in request.content

    def test_ingest_knowledge_text_is_a_knowledge_base_item(self):
        """OSS-70: an app_knowledge item with no kind is chunked as its raw JSON
        record, including the acl_* fields the server stamps on it. A
        knowledge_base item is rendered from its fields, so the text goes in
        app_fields.body_text and the chunk holds the title and the text only.
        content.text stays, because inspect returns it as the stored text."""
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        w.context.ingest(kind="knowledge", text="Q4 pricing", title="Pricing", source_id="k1")
        item = json.loads(_multipart_fields(captured["request"])["app_knowledge"])[0]
        assert item == {
            "id": "k1",
            "title": "Pricing",
            "content": {"text": "Q4 pricing"},
            "app_kind": "knowledge_base",
            "app_fields": {"body_text": "Q4 pricing"},
        }

    def test_ingest_knowledge_text_preserves_source_id_for_delete(self):
        """`--source-id foo` must survive ingest (app_knowledge `id`) so a later
        delete-by-id addresses the same source."""
        cap_ingest = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=cap_ingest)
        w.context.ingest(kind="knowledge", text="report", source_id="foo")
        fields = _multipart_fields(cap_ingest["request"])
        item = json.loads(fields["app_knowledge"])[0]
        assert item["id"] == "foo"

        cap_delete = {}
        w2 = _wrapper_with_response({"success": True, "data": {"deleted_count": 1}, "meta": {}}, captured=cap_delete)
        w2.context.delete(ids=["foo"], kind="knowledge")
        assert json.loads(cap_delete["request"].content)["ids"] == ["foo"]

    def test_ingest_knowledge_text_sends_the_acl_on_the_item(self):
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        w.context.ingest(kind="knowledge", text="report", source_id="k1", acl=["alice@corp.com", "__public__"])
        item = json.loads(_multipart_fields(captured["request"])["app_knowledge"])[0]
        assert item["acl"] == ["alice@corp.com", "__public__"]

    def test_ingest_knowledge_text_without_acl_omits_it(self):
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        w.context.ingest(kind="knowledge", text="report", source_id="k1")
        assert "acl" not in json.loads(_multipart_fields(captured["request"])["app_knowledge"])[0]

    @pytest.mark.parametrize(
        "kwargs", [{"kind": "memory", "text": "x"}, {"kind": "knowledge", "documents": ("a.txt", b"a", None)}]
    )
    def test_ingest_refuses_an_acl_the_form_cannot_carry(self, kwargs):
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        with pytest.raises(ValueError, match="knowledge text"):
            w.context.ingest(acl=["alice@corp.com"], **kwargs)
        assert "request" not in captured


class TestUpdate:
    def test_update_patches_the_metadata_route_with_the_whole_acl(self):
        captured = {}
        w = _wrapper_with_response(
            {"success": True, "data": {"id": "k1", "updated": True}, "meta": {}}, captured=captured
        )
        result = w.context.update(id="k1", acl=["alice@corp.com", "bob@corp.com"], collection="c1")
        req = captured["request"]
        assert req.method == "PATCH" and req.url.path == "/context/k1/metadata"
        assert json.loads(req.content) == {
            "acl": ["alice@corp.com", "bob@corp.com"],
            "collection": "c1",
            "database": "db_test",
        }
        assert result == {"id": "k1", "updated": True}

    def test_an_empty_acl_is_sent_as_an_empty_list(self):
        """The API reads [] as private; it must not be dropped as unset."""
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        w.context.update(id="k1", acl=[])
        assert json.loads(captured["request"].content)["acl"] == []

    def test_no_acl_leaves_it_out(self):
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        w.context.update(id="k1", additional_metadata={"team": "atlas"})
        body = json.loads(captured["request"].content)
        assert "acl" not in body and body["additional_metadata"] == {"team": "atlas"}

    def test_update_is_sent_once_when_the_api_fails(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(500, json={"success": False, "error": {"message": "boom"}})

        w = HydraDB(token="x", base_url="http://test.local", database="db_test", collection="c1")
        w._sdk = _SdkHydraDB(
            token="x", base_url="http://test.local", httpx_client=httpx.Client(transport=httpx.MockTransport(handler))
        )
        with pytest.raises(HydraDBClientError):
            w.context.update(id="k1", acl=[])
        assert len(calls) == 1


class TestListFlatten:
    def test_list_flattens_inner(self):
        env = {"success": True, "data": {"inner": {"sources": [{"id": "s1"}], "total": 1}}, "meta": {}}
        w = _wrapper_with_response(env)
        result = w.context.list(kind="knowledge")
        assert result["sources"][0]["id"] == "s1"
        assert result["total"] == 1
        assert "inner" not in result


class TestScope:
    def test_missing_database_raises(self):
        w = HydraDB(token="x", base_url="http://test.local")  # no default database
        with pytest.raises(HydraDBClientError) as exc:
            w.context.query(query="q")
        assert exc.value.status_code == 0
        assert "database" in exc.value.detail.lower()

    def test_missing_database_hint_names_the_canonical_config_key(self):
        """The suggested command must use the name the CLI documents.

        It pointed at `config set tenant_id`, the deprecated spelling, so the
        fix a user copied from the error was one the rest of the CLI no longer
        mentions (CONTRACT §1: `database` is canonical).
        """
        w = HydraDB(token="x", base_url="http://test.local")
        with pytest.raises(HydraDBClientError) as exc:
            w.context.query(query="q")
        assert "config set database" in exc.value.detail
        assert "tenant_id" not in exc.value.detail


class TestErrorTranslation:
    def test_bad_request_becomes_client_error(self):
        body = {"success": False, "error": {"code": "BAD", "message": "bad input"}}
        w = _wrapper_with_response(body, status=400)
        with pytest.raises(HydraDBClientError) as exc:
            w.databases.create(database="x")
        assert exc.value.status_code == 400
        assert "bad input" in exc.value.detail

    def test_not_found_becomes_client_error(self):
        w = _wrapper_with_response({"detail": "nope"}, status=404)
        with pytest.raises(HydraDBClientError) as exc:
            w.context.inspect(id="missing")
        assert exc.value.status_code == 404

    def test_network_error_is_status_zero(self):
        def handler(request):
            raise httpx.ConnectError("refused")

        w = HydraDB(token="x", base_url="http://test.local", database="db_test")
        w._sdk = _SdkHydraDB(
            token="x", base_url="http://test.local", httpx_client=httpx.Client(transport=httpx.MockTransport(handler))
        )
        with pytest.raises(HydraDBClientError) as exc:
            w.databases.list()
        assert exc.value.status_code == 0

    def test_translate_from_sdk_exception_types(self):
        from hydradb_cli.hydra import translate_sdk_error

        err = BadRequestError(body=HandlerErrorResponse(success=False))
        assert isinstance(translate_sdk_error(err), HydraDBClientError)
        assert translate_sdk_error(err).status_code == 400
        assert translate_sdk_error(NotFoundError(body={"x": 1})).status_code == 404
        assert translate_sdk_error(ApiError(status_code=503, body="down")).status_code == 503


class TestConnectors:
    """The connector surface, including the two things that make it different.

    Connector responses are mostly NOT enveloped, and the SDK's method names on
    this resource are the least stable in the whole API.
    """

    def test_list_handles_a_non_enveloped_response(self):
        """`GET /connectors` returns a bare {"connectors": [...]}.

        ``_unwrap`` checks for the envelope shape rather than assuming it
        (CONTRACT S2 rule 2). This test fails if that ever becomes an
        assumption, because unwrapping a non-envelope would silently return {}
        and the CLI would report "no connectors" for a populated account.
        """
        w = _wrapper_with_response({"connectors": [{"connector_id": "c1", "provider": "slack"}]})
        assert w.connectors.list() == [{"connector_id": "c1", "provider": "slack"}]

    def test_list_also_handles_an_enveloped_response(self):
        """If the endpoint ever starts enveloping, the wrapper must still cope."""
        w = _wrapper_with_response({"success": True, "meta": {}, "data": {"connectors": [{"connector_id": "c2"}]}})
        assert w.connectors.list() == [{"connector_id": "c2"}]

    def test_list_of_an_unexpected_shape_is_an_empty_list_not_a_crash(self):
        w = _wrapper_with_response({"unexpected": True})
        assert w.connectors.list() == []

    def test_get_passes_the_id_positionally(self):
        """Connector methods take path params positionally, unlike the rest.

        ``_invoke`` used to accept keyword arguments only, which made every one
        of these raise TypeError before a request was ever built.
        """
        captured = {}
        w = _wrapper_with_response({"connector_id": "c1"}, captured=captured)
        assert w.connectors.get("c1") == {"connector_id": "c1"}
        assert captured["request"].url.path.endswith("/connectors/c1")

    def test_delete_resource_passes_both_path_params(self):
        captured = {}
        # The API's answer is a bare object, not an envelope (resourceDeleteResponse
        # in the API handler). connector_id and resource_id are required in the
        # SDK model from 2.1.8, so a bare ``{}`` fails to parse there (OSS-186).
        w = _wrapper_with_response({"connector_id": "c1", "resource_id": "r1", "deleted": True}, captured=captured)
        w.connectors.remove_resource("c1", "r1")
        assert captured["request"].url.path.endswith("/connectors/c1/resources/r1")

    def test_rotate_credentials_hides_the_generated_sdk_name(self):
        """The SDK spells this `rotate_a_connectors_stored_o_auth_refresh_token`.

        That name is generated from OpenAPI summary text and is exactly the
        churn CONTRACT S2 exists to absorb, so it must appear nowhere outside
        the wrapper.
        """
        captured = {}
        w = _wrapper_with_response({"connector_id": "c1", "updated": True}, captured=captured)
        w.connectors.rotate_credentials("c1", credentials={"access_token": "x"})
        assert captured["request"].url.path.endswith("/connectors/c1/credentials")

    def test_providers_reads_the_catalogue_over_raw_http(self):
        """The SDK has no method for /connectors/providers."""
        captured = {}
        w = _wrapper_with_response({"providers": [{"provider": "slack"}]}, captured=captured)
        # The raw path uses httpx directly, so point it at the same mock.
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"providers": [{"provider": "slack"}]})
        )
        with httpx.Client(transport=transport) as client:
            original = httpx.get

            def fake_get(url, **kwargs):
                kwargs.pop("timeout", None)
                return client.get(url, **kwargs)

            httpx.get = fake_get
            try:
                assert w.connectors.providers() == [{"provider": "slack"}]
            finally:
                httpx.get = original

    def test_subgraph_takes_the_raw_path_with_an_escaped_id(self):
        """No SDK resource for /context/{id}/subgraph yet (CONTRACT §2 rule 7)."""
        seen = {}

        def handler(request: httpx.Request):
            seen["url"] = str(request.url)
            seen["headers"] = dict(request.headers)
            return httpx.Response(
                200, json={"success": True, "data": {"seed_source_id": "a b", "sources": []}, "meta": {}}
            )

        w = _wrapper_with_response({}, captured={})
        transport = httpx.MockTransport(handler)
        with httpx.Client(transport=transport) as client:
            original = httpx.get

            def fake_get(url, **kwargs):
                kwargs.pop("timeout", None)
                return client.get(url, **kwargs)

            httpx.get = fake_get
            try:
                out = w.context.subgraph(
                    id="a b", kind="memory", depth=2, max_sources=10, database="db1", collection="c1"
                )
            finally:
                httpx.get = original
        assert out == {"seed_source_id": "a b", "sources": []}, "envelope unwrapped by shape"
        # Escaped as a path segment, with the scope and knobs as query params.
        assert "/context/a%20b/subgraph?" in seen["url"]
        for frag in ("database=db1", "collection=c1", "type=memory", "depth=2", "max_sources=10"):
            assert frag in seen["url"], seen["url"]
        assert seen["headers"]["api-version"] == "2"

    def test_subgraph_forwards_acl_as_repeated_params(self):
        """PRO-1684: the subgraph read is ACL-scoped, so principals travel too."""
        seen: dict[str, list[str]] = {"urls": []}

        def handler(request: httpx.Request):
            seen["urls"].append(str(request.url))
            return httpx.Response(
                200, json={"success": True, "data": {"seed_source_id": "s1", "sources": []}, "meta": {}}
            )

        w = _wrapper_with_response({}, captured={})
        transport = httpx.MockTransport(handler)
        with httpx.Client(transport=transport) as client:
            original = httpx.get

            def fake_get(url, **kwargs):
                kwargs.pop("timeout", None)
                return client.get(url, **kwargs)

            httpx.get = fake_get
            try:
                w.context.subgraph(id="s1", acl=["alice@corp.com", "bob@corp.com"], database="db1")
                w.context.subgraph(id="s1", database="db1")
            finally:
                httpx.get = original
        assert len(seen["urls"]) == 2
        assert "acl=alice%40corp.com" in seen["urls"][0] and "acl=bob%40corp.com" in seen["urls"][0], seen["urls"][0]
        assert "acl" not in seen["urls"][1], seen["urls"][1]

    def test_subgraph_error_becomes_a_client_error(self):
        from hydradb_cli.hydra import HydraDBClientError

        w = _wrapper_with_response({}, captured={})
        transport = httpx.MockTransport(
            lambda request: httpx.Response(400, json={"error": {"message": "depth must be a positive integer"}})
        )
        with httpx.Client(transport=transport) as client:
            original = httpx.get

            def fake_get(url, **kwargs):
                kwargs.pop("timeout", None)
                return client.get(url, **kwargs)

            httpx.get = fake_get
            try:
                with pytest.raises(HydraDBClientError) as exc:
                    w.context.subgraph(id="x", depth=99, database="db1")
            finally:
                httpx.get = original
        assert exc.value.status_code == 400

    def test_provider_catalogue_error_becomes_a_client_error(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(404, json={"message": "nope"}))
        w = HydraDB(token="x", base_url="http://test.local", database="db_test")
        with httpx.Client(transport=transport) as client:
            original = httpx.get

            def fake_get(url, **kwargs):
                kwargs.pop("timeout", None)
                return client.get(url, **kwargs)

            httpx.get = fake_get
            try:
                with pytest.raises(HydraDBClientError) as exc:
                    w.connectors.providers()
            finally:
                httpx.get = original
        assert exc.value.status_code == 404


class TestACL:
    """PRO-1684: the caller declares the principals to answer as, and every
    read that the API scopes by ACL must carry them to the wire.

    The API treats an EMPTY acl exactly like an absent one (verified against
    staging: `acl: []` and no acl both returned 134 sources in a database where
    an unknown principal returned 130). [] is therefore not a way to ask for
    "nobody" — the design doc's rule is that absent and [] alike mean
    unrestricted, with __private__ as the marker that admits nobody.

    The wrapper still sends no key at all when the caller passed no --acl, so
    the request says what the caller said rather than leaning on that
    equivalence holding forever.
    """

    def test_query_sends_acl_principals(self):
        captured = {}
        w = _wrapper_with_response({"chunks": []}, captured=captured)
        w.context.query(query="q", acl=["alice@corp.com", "group:google:eng@corp.com"])
        body = json.loads(captured["request"].content)
        assert body["acl"] == ["alice@corp.com", "group:google:eng@corp.com"]

    def test_query_without_acl_omits_the_field_entirely(self):
        captured = {}
        w = _wrapper_with_response({"chunks": []}, captured=captured)
        w.context.query(query="q")
        body = json.loads(captured["request"].content)
        assert "acl" not in body, "an omitted acl must be absent from the request, not []"

    def test_list_sends_acl_principals(self):
        captured = {}
        w = _wrapper_with_response({"sources": []}, captured=captured)
        w.context.list(acl=["bob@corp.com"])
        body = json.loads(captured["request"].content)
        assert body["acl"] == ["bob@corp.com"]

    def test_inspect_sends_acl_principals(self):
        captured = {}
        w = _wrapper_with_response({}, captured=captured)
        w.context.inspect(id="s1", acl=["carol@corp.com"])
        req = captured["request"]
        assert "carol%40corp.com" in str(req.url) or "carol@corp.com" in str(req.url)

    def test_relations_sends_acl_principals(self):
        captured = {}
        w = _wrapper_with_response({"relations": []}, captured=captured)
        w.context.relations(id="s1", acl=["dan@corp.com"])
        req = captured["request"]
        assert "dan%40corp.com" in str(req.url) or "dan@corp.com" in str(req.url)


class TestRotateCredentialsSdkRename:
    """The rotate method's SDK name is generated from the endpoint summary and
    changed between 2.1.2 (`..._refresh_token`) and 2.1.4 (`..._internal_use_only`).
    The wrapper resolves whichever spelling the installed SDK ships, so the CLI
    is not pinned to one release."""

    @staticmethod
    def _wrapper_with_sdk_connectors(obj):
        from unittest.mock import MagicMock

        w = MagicMock()
        w._sdk = types.SimpleNamespace(connectors=obj)
        return _Connectors(w)

    def test_uses_the_new_spelling_when_present(self):
        seen = {}

        class NewOnly:
            def rotate_a_connectors_stored_o_auth_refresh_token_internal_use_only(
                self, cid, request=None, request_options=None
            ):
                seen["called"] = ("new", cid, request)
                return {}

        self._wrapper_with_sdk_connectors(NewOnly()).rotate_credentials("c1", credentials={"access_token": "x"})
        assert seen["called"] == ("new", "c1", {"access_token": "x"})

    def test_falls_back_to_the_older_spelling(self):
        seen = {}

        class OldOnly:
            def rotate_a_connectors_stored_o_auth_refresh_token(self, cid, request=None, request_options=None):
                seen["called"] = ("old", cid, request)
                return {}

        self._wrapper_with_sdk_connectors(OldOnly()).rotate_credentials("c1", credentials={"access_token": "x"})
        assert seen["called"] == ("old", "c1", {"access_token": "x"})

    def test_unknown_spelling_raises_a_named_error(self):
        class Empty:
            pass

        try:
            self._wrapper_with_sdk_connectors(Empty()).rotate_credentials("c1", credentials={})
        except AttributeError as e:
            assert "no known credential-rotation method" in str(e)
        else:
            raise AssertionError("expected AttributeError naming the tried spellings")

    def test_sends_the_same_body_when_the_sdk_names_one_field(self):
        """hydradb-sdk 2.1.8 takes ``refresh_token=`` in place of ``request=<dict>``.

        The body must still be the whole credentials object, and a field the SDK
        does not name must not be dropped (OSS-169).
        """
        seen = {}

        class V218:
            def rotate_a_connectors_stored_o_auth_refresh_token_internal_use_only(
                self, cid, *, refresh_token, request_options=None
            ):
                seen["called"] = (cid, refresh_token, request_options)
                return {}

        self._wrapper_with_sdk_connectors(V218()).rotate_credentials(
            "c1", credentials={"refresh_token": "r", "client_id": "i"}
        )
        cid, refresh_token, request_options = seen["called"]
        assert (cid, refresh_token) == ("c1", "r")
        assert request_options["additional_body_parameters"] == {"client_id": "i"}
        assert request_options["max_retries"] == 0

    def test_a_required_field_the_credentials_lack_is_omitted_not_invented(self):
        seen = {}

        class V218:
            def rotate_a_connectors_stored_o_auth_refresh_token_internal_use_only(
                self, cid, *, refresh_token, request_options=None
            ):
                seen["called"] = (refresh_token, request_options["additional_body_parameters"])
                return {}

        self._wrapper_with_sdk_connectors(V218()).rotate_credentials("c1", credentials={"access_token": "x"})
        # ``...`` is the SDK's OMIT value: the field is left out of the body.
        assert seen["called"] == (..., {"access_token": "x"})

    def test_credential_fields_named_like_call_arguments_stay_in_the_body(self):
        """A credentials object may hold ``id`` or ``request_options``. On 2.1.8
        those are the path argument and the transport options, not body fields."""
        seen = {}

        class V218:
            def rotate_a_connectors_stored_o_auth_refresh_token_internal_use_only(
                self, id, *, refresh_token, request_options=None
            ):
                seen["called"] = (id, refresh_token, request_options)
                return {}

        creds = {"refresh_token": "r", "id": "acct-1", "request_options": "x"}
        self._wrapper_with_sdk_connectors(V218()).rotate_credentials("c1", credentials=creds)
        cid, refresh_token, request_options = seen["called"]
        assert (cid, refresh_token) == ("c1", "r")
        assert request_options["additional_body_parameters"] == {"id": "acct-1", "request_options": "x"}

    def test_a_null_credential_field_is_sent_as_null(self):
        """A null ``refresh_token`` is a value from the user's JSON. On 2.1.8 it
        must reach the body as null, as on 2.1.7, and not become a missing
        required keyword (``_invoke`` drops None keywords)."""
        seen = {}

        class V218:
            def rotate_a_connectors_stored_o_auth_refresh_token_internal_use_only(
                self, cid, *, refresh_token, request_options=None
            ):
                seen["called"] = (refresh_token, request_options["additional_body_parameters"])
                return {}

        creds = {"refresh_token": None, "access_token": "x"}
        self._wrapper_with_sdk_connectors(V218()).rotate_credentials("c1", credentials=creds)
        assert seen["called"] == (..., {"refresh_token": None, "access_token": "x"})

    def test_installed_sdk_sends_the_credentials_as_the_body(self):
        captured = {}
        w = _wrapper_with_response({}, captured=captured)
        creds = {"refresh_token": "r", "client_id": "i", "id": "acct-1", "request_options": "x"}
        w.connectors.rotate_credentials("c1", credentials=creds)
        assert captured["request"].url.path.endswith("/connectors/c1/credentials")
        assert json.loads(captured["request"].content) == creds

    def test_installed_sdk_sends_a_null_refresh_token_as_null(self):
        captured = {}
        w = _wrapper_with_response({}, captured=captured)
        creds = {"refresh_token": None, "access_token": "x"}
        w.connectors.rotate_credentials("c1", credentials=creds)
        assert json.loads(captured["request"].content) == creds


class TestSdkRangeCompat:
    """The CLI accepts ``hydradb-sdk>=2.1.7,<3`` (OSS-169), so the wrapper must
    send the same request whichever 2.x release is installed."""

    def test_split_body_keeps_a_field_the_sdk_names(self):
        def ingest(*, database, app_knowledge=None, request_options=None):
            pass

        assert _split_body(ingest, {"app_knowledge": "[]"}) == ({"app_knowledge": "[]"}, {})

    def test_split_body_moves_a_field_the_sdk_dropped_to_the_extra_body(self):
        def ingest(*, database, context=None, request_options=None):  # 2.1.8 shape
            pass

        assert _split_body(ingest, {"app_knowledge": "[]"}) == ({}, {"app_knowledge": "[]"})

    def test_split_body_passes_everything_to_a_kwargs_function(self):
        def anything(**kwargs):
            pass

        assert _split_body(anything, {"app_knowledge": "[]"}) == ({"app_knowledge": "[]"}, {})

    def test_app_knowledge_reaches_the_form_when_the_sdk_has_no_keyword(self):
        """Drive the real multipart path with ``app_knowledge`` removed from the
        keyword list, as in 2.1.8, whichever SDK release is installed."""
        captured = {}
        w = _wrapper_with_response({"success": True, "data": {}, "meta": {}}, captured=captured)
        real = w._sdk.context.ingest

        def ingest_without_app_knowledge(
            *,
            database,
            collection=None,
            type=None,
            memories=None,
            documents=None,
            document_metadata=None,
            upsert=None,
            request_options=None,
        ):
            return real(
                database=database,
                collection=collection,
                type=type,
                memories=memories,
                documents=documents,
                document_metadata=document_metadata,
                upsert=upsert,
                request_options=request_options,
            )

        w._sdk = types.SimpleNamespace(context=types.SimpleNamespace(ingest=ingest_without_app_knowledge))
        w.context.ingest(kind="knowledge", text="report", source_id="k1")
        item = json.loads(_multipart_fields(captured["request"])["app_knowledge"])[0]
        assert item["id"] == "k1"

    def test_a_2xx_body_the_response_model_rejects_is_returned_unwrapped(self):
        from hydra_db.core.parse_error import ParsingError

        def strict(**kwargs):
            raise ParsingError(status_code=200, body={"success": True, "data": {"database": "d"}, "meta": {}})

        resp = _Resource(object())._invoke(strict)
        assert _unwrap(resp) == {"database": "d"}

    def test_a_2xx_bare_body_is_returned_as_is(self):
        from hydra_db.core.parse_error import ParsingError

        def strict(**kwargs):
            raise ParsingError(status_code=200, body={})

        assert _unwrap(_Resource(object())._invoke(strict)) == {}

    def test_a_parsing_error_on_an_error_status_still_raises(self):
        from hydra_db.core.parse_error import ParsingError

        def strict(**kwargs):
            raise ParsingError(status_code=500, body={"error": "boom"})

        with pytest.raises(HydraDBClientError) as e:
            _Resource(object())._invoke(strict)
        assert e.value.status_code == 500

    def test_a_2xx_body_that_is_not_an_object_still_raises(self):
        from hydra_db.core.parse_error import ParsingError

        def strict(**kwargs):
            raise ParsingError(status_code=200, body="not json")

        with pytest.raises(HydraDBClientError):
            _Resource(object())._invoke(strict)

    def test_the_sdk_dependency_is_a_range_not_an_exact_pin(self):
        import pathlib
        import re

        text = (pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        spec = re.search(r'"hydradb-sdk([^"]*)"', text).group(1)
        assert "==" not in spec
        assert spec.startswith(">=") and "<3" in spec


class TestDeleteCollection:
    """The hand-rolled DELETE path, exercised directly rather than mocked.

    ``databases.delete_collection`` bypasses the SDK (the pinned version has no
    such method), so the command-level tests that patch the wrapper never run
    this code. These do.
    """

    def _wrapper(self):
        return HydraDB(token="tok", base_url="http://test.local", database="db_test")

    def test_empty_collection_raises_the_wrapper_error_not_a_type_error(self):
        # The command layer already rejects an empty collection, so this guard
        # only fires for direct callers. It still has to raise the wrapper's
        # own error: a TypeError here would escape handle_api_error and
        # traceback instead of printing a message.
        with pytest.raises(HydraDBClientError) as exc:
            self._wrapper().databases.delete_collection(collection="   ")
        assert exc.value.status_code == 0
        assert "collection" in exc.value.detail.lower()

    def test_sends_a_versioned_delete_and_unwraps_the_envelope(self, monkeypatch):
        seen = {}

        def fake_request(method, url, **kwargs):
            seen["method"] = method
            seen["url"] = url
            seen["headers"] = kwargs.get("headers", {})
            seen["params"] = kwargs.get("params")
            return httpx.Response(
                200,
                json={"success": True, "data": {"status": "deletion_scheduled"}},
                request=httpx.Request(method, url),
            )

        monkeypatch.setattr(httpx, "request", fake_request)
        out = self._wrapper().databases.delete_collection(database="acme", collection="support")

        assert seen["method"] == "DELETE"
        assert seen["url"].endswith("/databases/collections")
        # The fence and its 404 wording live behind API version 2.
        assert seen["headers"]["API-Version"] == "2"
        assert seen["headers"]["Authorization"] == "Bearer tok"
        # Canonical names on the wire. The server's TenantAliases middleware
        # maps database/collection onto tenant_id/sub_tenant_id, so sending the
        # canonical pair is correct and keeps the CLI off the deprecated names.
        assert seen["params"] == {"database": "acme", "collection": "support"}
        assert out == {"status": "deletion_scheduled"}

    def test_a_fenced_collection_surfaces_the_api_wording(self, monkeypatch):
        # A collection already being torn down answers 404. The point of
        # raising HydraDBClientError here is that the API's own message
        # reaches the user unchanged.
        def fake_request(method, url, **kwargs):
            return httpx.Response(
                404,
                json={"success": False, "error": {"message": "collection is being deleted"}},
                request=httpx.Request(method, url),
            )

        monkeypatch.setattr(httpx, "request", fake_request)
        with pytest.raises(HydraDBClientError) as exc:
            self._wrapper().databases.delete_collection(collection="support")
        assert exc.value.status_code == 404
        assert "being deleted" in exc.value.detail

    def test_a_transport_failure_is_status_zero(self, monkeypatch):
        def fake_request(method, url, **kwargs):
            raise httpx.ConnectError("refused")

        monkeypatch.setattr(httpx, "request", fake_request)
        with pytest.raises(HydraDBClientError) as exc:
            self._wrapper().databases.delete_collection(collection="support")
        assert exc.value.status_code == 0


# The four calls that send their own HTTP request instead of going through the
# SDK: the httpx function each one uses, the call to make, the data a JSON 200
# would carry, what the caller sees back from it, and what an empty 204 means
# for that caller.
_HAND_ROLLED_PATHS = {
    "raw_get": {
        "http": "get",
        "call": lambda w: w._raw_get("/connectors/providers"),
        "data": {"ok": True},
        "result": {"ok": True},
        "empty": {},
    },
    "raw_post": {
        "http": "post",
        "call": lambda w: w._raw_post("/query", json_body={"query": "x"}),
        "data": {"ok": True},
        # _raw_post hands the envelope back whole; its callers unwrap it.
        "result": {"success": True, "data": {"ok": True}, "meta": {}},
        "empty": None,
    },
    "graph_request": {
        "http": "request",
        "call": lambda w: w.graph.query(query="MATCH (n) RETURN n"),
        "data": [{"n": 1}],
        "result": [{"n": 1}],
        "empty": [],
    },
    "delete_collection": {
        "http": "request",
        "call": lambda w: w.databases.delete_collection(collection="c1"),
        "data": {"ok": True},
        "result": {"ok": True},
        "empty": {},
    },
}


class TestUnexpectedResponseGate:
    """A redirect or a non-JSON 200 is an error on every hand-rolled path.

    These calls bypass the SDK, so each of them used to be able to hand back an
    empty result for a response that carried no result at all — a proxy's HTML
    page, or a redirect whose body is empty. They share one gate, so they are
    tested together: `graph load` counting a batch it never loaded is one
    symptom, a query answering "nothing found" that was never answered is
    another.
    """

    @staticmethod
    def _wrapper():
        return HydraDB(token="tok", base_url="http://test.local", database="db_test")

    @staticmethod
    def _serve(monkeypatch, name, response):
        monkeypatch.setattr(httpx, _HAND_ROLLED_PATHS[name]["http"], lambda *args, **kwargs: response)

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_redirect_is_an_error(self, monkeypatch, name):
        self._serve(
            monkeypatch,
            name,
            httpx.Response(301, headers={"Location": "https://elsewhere.example/login", "x-request-id": "req-1"}),
        )
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 301
        # The target is what makes a redirect fixable, and the API's request id
        # still rides along for support.
        assert "elsewhere.example" in exc.value.detail
        assert exc.value.request_id == "req-1"

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_redirect_with_a_json_body_is_still_a_redirect(self, monkeypatch, name):
        self._serve(
            monkeypatch,
            name,
            httpx.Response(
                302,
                json={"success": True, "data": {"ok": True}, "meta": {}},
                headers={"Location": "https://elsewhere.example/login"},
            ),
        )
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 302

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_redirect_reports_a_request_id_carried_only_in_its_body(self, monkeypatch, name):
        # `x-request-id` is not the only place a correlation id lives: the API
        # puts the same one in `meta.request_id`, and a 3xx that carries it there
        # and nowhere else is exactly the case where support has nothing to
        # search on. Reading the body is not honouring it — the redirect is still
        # the error, whatever the body says.
        self._serve(
            monkeypatch,
            name,
            httpx.Response(
                302,
                json={"success": False, "meta": {"request_id": "req-in-body"}},
                headers={"Location": "https://elsewhere.example/login"},
            ),
        )
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 302
        assert exc.value.request_id == "req-in-body"

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_redirect_with_an_html_body_is_rejected_as_a_redirect(self, monkeypatch, name):
        # Looking for a request id in the body must not make a body that is not
        # JSON fatal in its own right, nor turn the error into something other
        # than the redirect: a login portal answers with a page.
        self._serve(
            monkeypatch,
            name,
            httpx.Response(
                302,
                text="<html>sign in</html>",
                headers={"Location": "https://elsewhere.example/login", "content-type": "text/html"},
            ),
        )
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 302
        assert "elsewhere.example" in exc.value.detail
        assert exc.value.request_id is None

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_3xx_without_a_location_is_an_error(self, monkeypatch, name):
        # A 304 is a 3xx but not a redirect: there is no target to name, so the
        # message must say what came back rather than claim a redirect to one.
        self._serve(monkeypatch, name, httpx.Response(304, headers={"x-request-id": "req-2"}))
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 304
        assert "Unexpected 3xx response" in exc.value.detail
        assert "304" in exc.value.detail
        assert "redirect to" not in exc.value.detail
        assert exc.value.request_id == "req-2"

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_redirect_is_named_by_its_host_alone(self, monkeypatch, name):
        # The detail reaches a terminal, a CI log, a `--json` payload and pasted
        # bug reports, so a `Location` that carries credentials or a token must
        # not be echoed whole. The host is the part that makes the redirect
        # fixable, so it is the part that stays.
        self._serve(
            monkeypatch,
            name,
            httpx.Response(
                302,
                headers={"Location": "https://user:secret@elsewhere.example:8443/login?token=abc#frag"},
            ),
        )
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 302
        assert "https://elsewhere.example:8443." in exc.value.detail
        for secret in ("user", "secret", "abc", "frag", "/login", "token"):
            assert secret not in exc.value.detail

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_redirect_to_a_location_without_a_host_says_so(self, monkeypatch, name):
        # A same-host redirect names no host of its own, so there is nothing safe
        # to quote from it. The message still has to be true about what came
        # back: a `Location` was there, it just had no host to name.
        self._serve(monkeypatch, name, httpx.Response(302, headers={"Location": "/login?next=/graph/load"}))
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 302
        assert "without a host" in exc.value.detail
        assert "no Location header" not in exc.value.detail
        assert "/login" not in exc.value.detail
        assert "next=" not in exc.value.detail

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_an_unparseable_location_is_not_an_error_of_its_own(self, monkeypatch, name):
        # A port that is not a number is the server's problem, not one to raise
        # a ValueError about halfway through building an error message.
        self._serve(monkeypatch, name, httpx.Response(302, headers={"Location": "https://elsewhere.example:nope/"}))
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 302
        assert "without a host" in exc.value.detail

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_non_json_success_is_an_error(self, monkeypatch, name):
        self._serve(
            monkeypatch,
            name,
            httpx.Response(200, text="<html>captive portal</html>", headers={"content-type": "text/html"}),
        )
        with pytest.raises(HydraDBClientError) as exc:
            _HAND_ROLLED_PATHS[name]["call"](self._wrapper())
        assert exc.value.status_code == 200
        assert "captive portal" in exc.value.detail

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_a_json_success_still_works(self, monkeypatch, name):
        data = _HAND_ROLLED_PATHS[name]["data"]
        self._serve(monkeypatch, name, httpx.Response(200, json={"success": True, "data": data, "meta": {}}))
        assert _HAND_ROLLED_PATHS[name]["call"](self._wrapper()) == _HAND_ROLLED_PATHS[name]["result"]

    @pytest.mark.parametrize("name", sorted(_HAND_ROLLED_PATHS))
    def test_an_empty_success_is_still_an_empty_result(self, monkeypatch, name):
        # A 204 delete and a graph write with no RETURN are successes.
        self._serve(monkeypatch, name, httpx.Response(204))
        assert _HAND_ROLLED_PATHS[name]["call"](self._wrapper()) == _HAND_ROLLED_PATHS[name]["empty"]


class TestRedirectOrigin:
    """Only the origin of a redirect's `Location` is reported, never the rest.

    The helper is the single place that decides what a `Location` may put into an
    error message, so the cases it must refuse are pinned here rather than only
    through the response gate.
    """

    @pytest.mark.parametrize(
        ("location", "expected"),
        [
            ("https://elsewhere.example/login", "https://elsewhere.example"),
            # A port is part of the origin, and it survives the same way.
            ("https://elsewhere.example:8443/login?token=abc#frag", "https://elsewhere.example:8443"),
            # Userinfo is a credential, so it never reaches the message.
            ("http://user:pw@elsewhere.example/login", "http://elsewhere.example"),
            # Protocol-relative: a host, but no scheme of its own.
            ("//elsewhere.example/login", "elsewhere.example"),
            # No host to name — nothing to report.
            ("/login", None),
            ("login.html", None),
            ("", None),
            (None, None),
            # Unparseable: an invalid port, and a malformed IPv6 literal.
            ("https://elsewhere.example:notaport/login", None),
            ("http://[not-ipv6/login", None),
        ],
    )
    def test_it_keeps_the_origin_and_drops_everything_else(self, location, expected):
        assert _redirect_origin(location) == expected


class TestFeedback:
    """``POST /feedback`` — the raw path, and the guards in front of it."""

    @staticmethod
    def _submit(**kwargs):
        """Run ``feedback.submit`` against a mock and return (body, result)."""
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["request"] = request
            seen["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "recorded": True,
                        "feedback_id": "fb_1",
                        "request_id": seen["body"].get("request_id"),
                    },
                    "success": True,
                    "meta": {"request_id": "outer"},
                },
            )

        w = _wrapper_with_response({})
        transport = httpx.MockTransport(handler)
        with httpx.Client(transport=transport) as client:
            original = httpx.post

            def fake_post(url, **kw):
                kw.pop("timeout", None)
                return client.post(url, **kw)

            httpx.post = fake_post
            try:
                result = w.feedback.submit(**kwargs)
            finally:
                httpx.post = original
        return seen, result

    def test_submits_over_the_raw_path_and_unwraps(self):
        seen, result = self._submit(request_id="r1", feedback="useful")
        assert seen["request"].url.path == "/feedback"
        # CONTRACT §2 rule 6 — the raw path must send the version header too.
        assert seen["request"].headers["API-Version"] == "2"
        assert result == {"recorded": True, "feedback_id": "fb_1", "request_id": "r1"}

    def test_request_id_actually_reaches_the_wire(self):
        """The whole point of the raw path.

        The SDK's generated model is a union of ``{feedback}`` and
        ``{ground_truth}``; neither branch declares ``request_id``, which is the
        only key the endpoint correlates on.
        """
        seen, _ = self._submit(request_id="r1", feedback="useful")
        assert seen["body"]["request_id"] == "r1"

    def test_an_answer_and_source_ids_travel_together(self):
        """Also impossible through the SDK: ``ground_truth`` is itself a union
        of ``{answer}`` and ``{source_ids}``, so one branch drops the other."""
        seen, _ = self._submit(
            request_id="r1",
            ground_truth_answer="42",
            ground_truth_source_ids=["a", "b"],
        )
        assert seen["body"]["ground_truth"] == {"answer": "42", "source_ids": ["a", "b"]}

    def test_source_ids_are_trimmed_and_de_duplicated(self):
        """They are SCORED: the same document twice would weight one piece of
        evidence as two."""
        seen, _ = self._submit(request_id="r1", ground_truth_source_ids=[" a ", "a", "b", "", "  "])
        assert seen["body"]["ground_truth"]["source_ids"] == ["a", "b"]

    def test_rejects_a_submission_with_no_signal(self):
        with pytest.raises(HydraDBClientError) as exc:
            self._submit(request_id="r1")
        assert "--feedback" in str(exc.value)

    def test_rejects_a_blank_request_id(self):
        with pytest.raises(HydraDBClientError) as exc:
            self._submit(request_id="   ", feedback="useful")
        assert "request_id" in str(exc.value)

    def test_caps_ids_only_after_de_duplication(self):
        """150 ids collapsing to 80 distinct is a request the server accepts, so
        refusing it locally would be worse than the round trip this avoids."""
        seen, _ = self._submit(request_id="r1", ground_truth_source_ids=[f"s{i % 80}" for i in range(150)])
        assert len(seen["body"]["ground_truth"]["source_ids"]) == 80

        with pytest.raises(HydraDBClientError) as exc:
            self._submit(request_id="r1", ground_truth_source_ids=[f"s{i}" for i in range(101)])
        assert "100" in str(exc.value)

    def test_source_defaults_to_user_not_the_servers_default(self):
        """A person at a terminal is a user; the MCP client says 'agent'
        because its caller is always a model. The row records which."""
        seen, _ = self._submit(request_id="r1", feedback="useful")
        assert seen["body"]["source"] == "user"

        seen, _ = self._submit(request_id="r1", feedback="useful", source="agent")
        assert seen["body"]["source"] == "agent"


class TestQueryRequestId:
    """``context.query`` has to surface ``meta.request_id``.

    ``_unwrap`` returns ``.data`` and drops ``meta``, so without this the id is
    gone before any caller sees it and ``hydradb feedback`` has nothing to
    attach to — the feedback command would ship unusable.
    """

    def test_query_carries_the_request_id_into_its_payload(self):
        w = _wrapper_with_response(
            {
                "data": {"chunks": [{"chunk_content": "x"}]},
                "success": True,
                "meta": {"request_id": "rid-123"},
            }
        )
        result = w.context.query(query="hello")
        assert result["request_id"] == "rid-123"
        assert result["chunks"] == [{"chunk_content": "x"}]

    def test_query_without_a_request_id_gains_no_key(self):
        """Absent is absent — never invent the one key /feedback correlates on."""
        w = _wrapper_with_response({"data": {"chunks": []}, "success": True, "meta": {}})
        assert "request_id" not in w.context.query(query="hello")

    def test_query_never_overwrites_a_payload_request_id(self):
        """If the server ever puts one in `data`, that one is authoritative."""
        w = _wrapper_with_response(
            {
                "data": {"chunks": [], "request_id": "from-data"},
                "success": True,
                "meta": {"request_id": "from-meta"},
            }
        )
        assert w.context.query(query="hello")["request_id"] == "from-data"
