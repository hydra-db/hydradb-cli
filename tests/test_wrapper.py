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
from hydradb_cli.hydra.client import _bool_str, _Connectors, _is_envelope, _unwrap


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

    def test_query_with_titles_uses_raw_v2_body(self, monkeypatch):
        captured = {}
        w = HydraDB(token="x", base_url="http://test.local", database="db_test", collection="col_test")

        def post(url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return httpx.Response(
                200,
                json={"success": True, "data": {"chunks": []}, "meta": {}},
                request=httpx.Request("POST", url),
            )

        monkeypatch.setattr(httpx, "post", post)
        result = w.context.query(query="q", titles=["Smith, John", "Q3 Roadmap.md"])

        assert result == {"chunks": []}
        assert captured["url"] == "http://test.local/query"
        assert captured["json"]["titles"] == ["Smith, John", "Q3 Roadmap.md"]
        assert captured["json"]["database"] == "db_test"
        assert captured["json"]["collection"] == "col_test"
        assert captured["headers"]["API-Version"] == "2"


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

    def test_ingest_many_merges_results(self):
        # Each file gets one call; results and counts are merged.
        w = _wrapper_with_response(
            {"success": True, "data": {"success_count": 1, "failed_count": 0, "results": [{"id": "x"}]}, "meta": {}}
        )
        docs = [("a.txt", b"aaa", None), ("b.txt", b"bbb", None)]
        result = w.context.ingest_many(kind="knowledge", documents=docs)
        assert result["success_count"] == 2
        assert len(result["results"]) == 2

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
        w = _wrapper_with_response({}, captured=captured)
        w.connectors.remove_resource("c1", "r1")
        assert captured["request"].url.path.endswith("/connectors/c1/resources/r1")

    def test_rotate_credentials_hides_the_generated_sdk_name(self):
        """The SDK spells this `rotate_a_connectors_stored_o_auth_refresh_token`.

        That name is generated from OpenAPI summary text and is exactly the
        churn CONTRACT S2 exists to absorb, so it must appear nowhere outside
        the wrapper.
        """
        captured = {}
        w = _wrapper_with_response({}, captured=captured)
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


class TestAclEnforcementSync:
    def test_query_preserves_warning_and_request_id(self):
        w = _wrapper_with_response(
            {
                "success": True,
                "data": {"chunks": []},
                "meta": {
                    "request_id": "rid",
                    "warnings": [{"code": "acl_ignored_by_connector_enforcement", "message": "ignored"}],
                },
            }
        )
        result = w.context.query(query="hello", acl=["someone"])
        assert result["request_id"] == "rid"
        assert result["warnings"][0]["code"] == "acl_ignored_by_connector_enforcement"

    def test_raw_envelope_preserves_warnings_and_request_id(self, monkeypatch, capsys):
        warning = {"code": "acl_ignored_by_connector_enforcement", "message": "ignored"}
        w = HydraDB(token="x", base_url="http://test.local", database="db_test")
        monkeypatch.setattr(
            httpx,
            "get",
            lambda *a, **kw: httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"sources": []},
                    "meta": {"request_id": "raw-id", "warnings": [warning]},
                },
            ),
        )
        result = w.context.subgraph(id="source")
        assert result == {"sources": [], "request_id": "raw-id", "warnings": [warning]}
        assert "acl_ignored_by_connector_enforcement" in capsys.readouterr().err

    def test_list_preserves_warning_when_flattening(self):
        warning = {"code": "acl_ignored_by_connector_enforcement", "message": "ignored"}
        w = _wrapper_with_response(
            {"success": True, "data": {"inner": {"sources": []}}, "meta": {"warnings": [warning]}}
        )
        assert w.context.list()["warnings"] == [warning]

    def test_list_payload_keeps_shape_and_warning_is_visible(self, capsys):
        from hydradb_cli.hydra.client import _unwrap_payload

        result = _unwrap_payload({"success": True, "data": [1, 2], "meta": {"warnings": [{"code": "warning-code"}]}})
        assert result == [1, 2]
        assert "warning-code" in capsys.readouterr().err

    def test_payload_warning_collision_preserves_envelope_warnings(self, capsys):
        from hydradb_cli.hydra.client import _unwrap_payload

        warning = {"code": "acl_ignored_by_connector_enforcement", "message": "ignored"}
        result = _unwrap_payload(
            {
                "success": True,
                "data": {"warnings": ["payload warning"]},
                "meta": {"warnings": [None, {"message": "missing-code"}, warning]},
            }
        )
        assert result == {"warnings": ["payload warning"], "response_warnings": [warning]}
        assert "acl_ignored_by_connector_enforcement" in capsys.readouterr().err

    def test_existing_response_warning_field_is_not_replaced(self):
        from hydradb_cli.hydra.client import _unwrap_payload

        warning = {"code": "acl_ignored_by_connector_enforcement", "message": "ignored"}
        result = _unwrap_payload(
            {
                "success": True,
                "data": {"warnings": ["payload"], "response_warnings": ["keep-me"]},
                "meta": {"warnings": [warning]},
            }
        )
        assert result == {
            "warnings": ["payload"],
            "response_warnings": ["keep-me", warning],
        }

    @pytest.mark.parametrize(
        "payload",
        [
            {"inner": {"sources": [], "warnings": ["payload"]}},
            {"inner": {"sources": []}, "warnings": ["payload"]},
        ],
    )
    def test_list_flattening_preserves_payload_and_envelope_warnings(self, payload):
        warning = {"code": "acl_ignored_by_connector_enforcement", "message": "ignored"}
        w = _wrapper_with_response({"success": True, "data": payload, "meta": {"warnings": [warning]}})
        assert w.context.list() == {
            "sources": [],
            "warnings": ["payload"],
            "response_warnings": [warning],
        }


def test_query_table_options_and_new_response_fields(monkeypatch):
    captured = {}
    payload = {
        "chunks": [{"chunk_content": "hello", "chunk_metadata": {"page": 2}}],
        "tabular_data": {"sql": "select 1"},
        "temporal_facts": [{"observed_at": "2026-01-01T00:00:00Z"}],
        "graph_context": {"query_paths": [{"source_id": "s", "read_status": "ready"}]},
    }

    def post(url, **kwargs):
        captured.update(kwargs)
        return httpx.Response(
            200,
            json={"success": True, "data": payload, "meta": {"warnings": [{"code": "partial", "collections": ["c"]}]}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", post)
    w = HydraDB(token="x", base_url="http://test.local", database="db", collection="c")
    result = w.context.query(query="q", include_table_sql=False, table_limit=3)
    assert captured["json"]["include_table_sql"] is False
    assert captured["json"]["table_limit"] == 3
    for key, value in payload.items():
        assert result[key] == value
    assert result["warnings"][0]["collections"] == ["c"]


def test_sdk_query_preserves_additive_response_fields():
    payload = {
        "chunks": [{"chunk_content": "hello", "chunk_metadata": {"page": 2}}],
        "tabular_data": {"sql": "select 1"},
        "temporal_facts": [{"observed_at": "2026-01-01T00:00:00Z"}],
        "graph_context": {"query_paths": [{"source_id": "s", "read_status": "ready"}]},
    }
    w = _wrapper_with_response({"success": True, "data": payload, "meta": {}})
    result = w.context.query(query="q")
    for key, value in payload.items():
        assert result[key] == value


def test_sdk_relations_and_connector_preserve_provenance():
    evidence = {"database": "db", "collection": "c", "source_id": "s", "read_status": "ready"}
    relations = {"relations": [{"source": {"name": "a", **evidence}, "target": {"name": "b"}, "relations": [evidence]}]}
    w = _wrapper_with_response({"success": True, "data": relations, "meta": {}})
    result = w.context.relations(id="s")
    assert result["relations"][0]["source"]["source_id"] == "s"
    assert result["relations"][0]["relations"][0]["read_status"] == "ready"
    w = _wrapper_with_response({"connector_id": "c1", "paused_reason": "quota"})
    assert w.connectors.get("c1")["paused_reason"] == "quota"
    w = _wrapper_with_response({"connectors": [{"connector_id": "c1", "paused_reason": "quota"}]})
    assert w.connectors.list()[0]["paused_reason"] == "quota"


@pytest.mark.parametrize("table_options", [{}, {"include_table_sql": False, "table_limit": 3}, {"titles": ["doc"]}])
def test_query_retries_transient_http_failure(monkeypatch, table_options):
    import hydra_db.core.http_client as sdk_http

    monkeypatch.setattr(sdk_http.time, "sleep", lambda _: None)
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, json={"error": "temporary"})
        return httpx.Response(200, json={"success": True, "data": {"chunks": []}, "meta": {}})

    w = HydraDB(token="x", base_url="http://test.local", database="db", collection="c")
    w._sdk = _SdkHydraDB(
        token="x", base_url="http://test.local", httpx_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: handler(httpx.Request("POST", url, json=kwargs["json"])))
    assert w.context.query(query="q", **table_options)["chunks"] == []
    assert len(requests) == 2
    assert json.loads(requests[0].content) == json.loads(requests[1].content)


def test_raw_mutations_do_not_retry(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return httpx.Response(503, json={"error": "temporary"})

    monkeypatch.setattr(httpx, "post", post)
    w = HydraDB(token="x", base_url="http://test.local", database="db")
    with pytest.raises(HydraDBClientError):
        w._raw_post("/feedback", json_body={"feedback": "x"})
    assert len(calls) == 1


@pytest.mark.parametrize("status,expected_attempts", [(400, 1), (408, 3), (409, 3), (429, 3), (503, 3)])
def test_raw_query_retry_status_and_exhaustion(monkeypatch, status, expected_attempts):
    import hydradb_cli.hydra.client as client

    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return httpx.Response(status, json={"error": "failure"})

    monkeypatch.setattr(httpx, "post", post)
    w = HydraDB(token="x", base_url="http://test.local", database="db")
    with pytest.raises(HydraDBClientError) as error:
        w.context.query(query="q", table_limit=1)
    assert error.value.status_code == status
    assert len(calls) == expected_attempts


def test_raw_query_retries_connect_error_and_honors_retry_after(monkeypatch):
    import hydradb_cli.hydra.client as client

    delays = []
    monkeypatch.setattr(client.time, "sleep", delays.append)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ConnectError("temporary")
        if len(calls) == 2:
            return httpx.Response(429, headers={"retry-after": "3"})
        return httpx.Response(200, json={"success": True, "data": {"chunks": []}, "meta": {}})

    monkeypatch.setattr(httpx, "post", post)
    w = HydraDB(token="x", base_url="http://test.local", database="db")
    assert w.context.query(query="q", include_table_sql=True)["chunks"] == []
    assert len(calls) == 3
    assert 0.9 <= delays[0] <= 1.1
    assert delays[1] == 3


@pytest.mark.parametrize("warnings", [None, [], [{}]])
def test_raw_non_query_without_diagnostics_returns_exact_data(warnings):
    from hydradb_cli.hydra.client import _unwrap_payload

    data = {"sources": []}
    assert (
        _unwrap_payload(
            {
                "success": True,
                "data": data,
                "meta": {"request_id": "transport-id", "warnings": warnings},
            }
        )
        == data
    )
    assert data == {"sources": []}


@pytest.mark.parametrize("sdk", [False, True])
def test_warning_diagnostics_keep_their_request_id_on_both_transports(sdk):
    from hydradb_cli.hydra.client import _unwrap_payload

    warning = {"code": "acl_ignored_by_connector_enforcement", "message": "ignored"}
    body = {
        "success": True,
        "data": {"databases": []},
        "meta": {"request_id": "diagnostic-id", "warnings": [warning]},
    }
    result = _wrapper_with_response(body).databases.list() if sdk else _unwrap_payload(body)
    assert result["request_id"] == "diagnostic-id"
    assert result["warnings"] == [warning]
    assert "request_id" not in body["data"]


@pytest.mark.parametrize("warnings", [[], [{"code": "notice", "message": "notice"}]])
@pytest.mark.parametrize("request_id", ["payload-id", None, 0])
def test_raw_warning_metadata_never_replaces_payload_owned_request_id(warnings, request_id):
    from hydradb_cli.hydra.client import _unwrap_payload

    result = _unwrap_payload(
        {
            "success": True,
            "data": {"request_id": request_id},
            "meta": {"request_id": "transport-id", "warnings": warnings},
        }
    )
    assert result["request_id"] == request_id
    assert type(result["request_id"]) is type(request_id)


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("warnings", [[], [{"code": "notice", "message": "notice"}]])
def test_queries_keep_request_id_with_or_without_warning_diagnostics(monkeypatch, raw, warnings):
    body = {"success": True, "data": {"chunks": []}, "meta": {"request_id": "query-id", "warnings": warnings}}
    w = _wrapper_with_response(body)
    if raw:
        monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(200, json=body))
    result = w.context.query(query="hello", **({"table_limit": 1} if raw else {}))
    assert result["request_id"] == "query-id"
