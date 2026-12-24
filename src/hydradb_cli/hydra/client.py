"""Thin, hand-owned wrapper over ``hydradb-sdk`` (import package ``hydra_db``).

This is the firewall described in ``CONTRACT.md``: the SDK's method names are
generated from OpenAPI summary text and can be renamed by a patch release, so
every client wraps the SDK behind a hand-owned layer that exposes the *canonical*
vocabulary (§1). The CLI accepts any ``hydradb-sdk`` 2.x from its tested floor
up, so this layer also absorbs what a newer 2.x release renames or tightens.

Responsibilities (CONTRACT §2):
  * own the ``hydradb-sdk`` dependency and construct ``HydraDB(token, base_url)``
  * unwrap ``HandlerEnvelope{data, success, meta}`` to plain dicts — but by
    *checking* for the envelope shape, never assuming it
  * translate SDK exceptions back into :class:`HydraDBClientError`
  * apply default database/collection scope from config
  * send ``API-Version: 2`` (the SDK does this by default)
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from hydra_db import HydraDB as _SdkHydraDB
from hydra_db.core.api_error import ApiError
from hydra_db.core.file import File
from hydra_db.core.parse_error import ParsingError

from hydradb_cli.hydra.errors import HydraDBClientError, _stringify_body, request_id_from, translate_sdk_error

# Restated rather than imported from ``config`` to keep this module free of a
# dependency on CLI configuration — the wrapper is meant to be portable.
DEFAULT_BASE_URL = "https://api.hydradb.com"
DEFAULT_GRAPH_COLLECTION = "default"


def _is_envelope(obj: Any) -> bool:
    """Whether ``obj`` looks like a ``HandlerEnvelope{data, success, meta}``.

    We check for the shape rather than assuming it: some SDK methods return
    bare payloads (e.g. ``databases.update_metadata_schema``) that must not be
    unwrapped.
    """
    return hasattr(obj, "data") and hasattr(obj, "success") and hasattr(obj, "meta")


def _dump(obj: Any) -> Any:
    """Turn a pydantic model into a plain JSON-able dict; pass through the rest."""
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json")
    return obj


def _unwrap(obj: Any) -> Any:
    """Return the plain-dict payload for an SDK response.

    Enveloped responses collapse to their ``.data`` (an empty dict when data is
    null); non-enveloped responses are dumped as-is.
    """
    if _is_envelope(obj):
        data = _dump(obj.data)
        return data if data is not None else {}
    dumped = _dump(obj)
    return dumped if dumped is not None else {}


def _unwrap_payload(body: Any) -> Any:
    """Unwrap a raw JSON ``HandlerEnvelope`` returned by the non-SDK path.

    The SDK hands back pydantic models, so :func:`_unwrap` inspects attributes.
    The BYOG endpoints are called directly and return plain parsed JSON, so the
    same envelope has to be recognised as a dict instead.

    Unwrapping is by SHAPE, never by assumption (CONTRACT §2 rule 2): a value is
    an envelope only when it carries ``data`` alongside one of its siblings.
    ``data`` may legitimately be a list (every ``/byog/query`` result is one),
    so an empty result must not be confused with a missing payload.
    """
    if isinstance(body, dict) and "data" in body and ({"success", "meta", "error"} & body.keys()):
        data = body["data"]
        return data if data is not None else {}
    return body if body is not None else {}


def _json_body_or_none(response: httpx.Response) -> Any:
    """The response's parsed JSON body, or ``None`` when there is nothing to parse.

    A best-effort read, for a caller that only wants what a body may *carry* on a
    response it is rejecting anyway — the request id in ``meta``. An empty body
    and a non-JSON one (a login portal's HTML page) are both ``None`` here rather
    than an error. :func:`_read_body` is the strict reader, and it is the one that
    decides what a body means.
    """
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def _redirect_origin(location: str | None) -> str | None:
    """The scheme and host of a redirect's ``Location``, or ``None`` when it names no host.

    The origin is the only part of a ``Location`` that is safe to report, and it
    is reported because the host is what makes a redirect fixable: the base URL
    is nearly always the problem. Everything else is dropped rather than echoed.
    ``Location`` is written by whatever answered — a proxy, a login portal — and
    its userinfo, path, query and fragment can carry a token or a session id
    into a terminal, a CI log or a pasted bug report (CWE-209). A relative
    ``/login`` names no host of its own, so there is nothing to report.

    ``None`` covers every form this reader will not vouch for: a missing header,
    a relative target, and a ``Location`` it cannot parse (an invalid port or a
    malformed IPv6 literal), which must not become an error of its own.
    """
    if not location:
        return None
    try:
        parts = urlsplit(location)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    origin = f"{parts.scheme}://{host}" if parts.scheme else host
    return f"{origin}:{port}" if port else origin


def _read_body(response: httpx.Response) -> Any:
    """The parsed JSON body of a request the wrapper sends itself.

    Raises :class:`HydraDBClientError` with the server's message on an error
    status. A success that is not JSON raises too, naming what came back: a
    proxy can answer 200 with an HTML page, and that page is not a result. So
    does any 3xx.
    """
    # httpx does not follow redirects, so a moved endpoint, a login portal or a
    # proxy in front of the API hands the 3xx back as the response. Its body is
    # often empty and sometimes JSON, either of which used to pass for a
    # successful empty result: `graph load` counted the batch as loaded and a
    # query answered "nothing found". Naming the target is what makes it
    # fixable — the base URL is nearly always the problem — but only its origin
    # is named, never the whole `Location` (:func:`_redirect_origin`).
    #
    # Reject every 3xx, not only the ones httpx calls a redirect: a 304 answers
    # with neither a result nor a Location, and that is as wrong an answer as a
    # login portal. The status range is the test — `is_redirect` means "3xx"
    # rather than "has a target" (its docs point at `has_redirect_location` for
    # that), and its exact semantics are not pinned across httpx>=0.24, which
    # pyproject allows. A 3xx with no Location has no target to name, so it says
    # what it is instead.
    if 300 <= response.status_code < 400:
        location = response.headers.get("location")
        origin = _redirect_origin(location)
        if origin:
            detail = f"Unexpected redirect to {origin}. Check the base URL (it should be https://, with no redirect)."
        elif location:
            # A `Location` that names no host this reader will vouch for — a
            # relative `/login`, or one it cannot parse. It is still a redirect,
            # so "no Location header" would be a lie about what came back.
            detail = (
                f"Unexpected redirect (HTTP {response.status_code}) to a location without a host."
                " Check the base URL and any proxy in front of the API."
            )
        else:
            detail = (
                f"Unexpected 3xx response (HTTP {response.status_code}) with no Location header."
                " Check the base URL and any proxy in front of the API."
            )
        # Read the body for the request id only. `x-request-id` is not the only
        # place the API puts it: a JSON body carries the same id in
        # `meta.request_id`, and rejecting the redirect before looking leaves
        # support with nothing to search on. Reading it is not honouring it — the
        # body never becomes a result on this path.
        raise HydraDBClientError(
            response.status_code, detail, request_id_from(response.headers, _json_body_or_none(response))
        )
    try:
        body = response.json() if response.content else None
    except ValueError:
        if not response.is_error:
            kind = response.headers.get("content-type") or "no content type"
            raise HydraDBClientError(
                response.status_code,
                f"expected a JSON response, got {kind}: {response.text[:200]}",
                request_id_from(response.headers),
            ) from None
        body = response.text or None
    if response.is_error:
        raise HydraDBClientError.from_body(
            response.status_code, body, request_id_from(response.headers, body), _stringify_body(body)
        )
    return body


def _request_id_of(obj: Any) -> str | None:
    """The ``meta.request_id`` of an SDK envelope, if it carries one.

    ``_unwrap`` returns ``.data`` and drops ``meta``, which is where the request
    id lives. That id is the ONLY key ``POST /feedback`` correlates on, so a
    query that does not surface it leaves ``hydradb feedback`` with nothing to
    attach to. Read defensively: the SDK hands back a pydantic model, but the
    hand-rolled path parses plain JSON.
    """
    meta = getattr(obj, "meta", None)
    if meta is None and isinstance(obj, dict):
        meta = obj.get("meta")
    if meta is None:
        return None
    rid = getattr(meta, "request_id", None)
    if rid is None and isinstance(meta, dict):
        rid = meta.get("request_id")
    return rid if isinstance(rid, str) and rid else None


def _raw_response(body: dict) -> Any:
    """A parsed JSON body in the form :func:`_unwrap` and :func:`_request_id_of` read.

    An envelope ``{data, success, meta}`` becomes an object with those three
    attributes, as an SDK model has. Any other body stays the dict it is.
    """
    if "data" in body and ({"success", "meta"} & body.keys()):
        return SimpleNamespace(data=body.get("data"), success=body.get("success"), meta=body.get("meta"))
    return body


def _split_body(fn: Callable[..., Any], body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split request body fields into SDK keywords and extra body fields.

    A field that ``fn`` names as a parameter goes back as a keyword. A field it
    does not name goes in the second dict, for ``request_options
    ["additional_body_parameters"]``, so the same field reaches the API on every
    2.x release. Example: 2.1.8 dropped the ``app_knowledge`` keyword from
    ``context.ingest``, but the API still reads that form field.
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return dict(body), {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(body), {}
    # Only keyword-only parameters are body fields. A path parameter (``id``) is
    # positional, and ``request_options`` is the wrapper's own; a body field
    # with either name stays a body field.
    fields = {
        name for name, p in params.items() if p.kind is inspect.Parameter.KEYWORD_ONLY and name != "request_options"
    }
    named = {k: v for k, v in body.items() if k in fields}
    extra = {k: v for k, v in body.items() if k not in fields}
    return named, extra


def _bool_str(value: bool | None) -> str | None:
    """The SDK's multipart ``upsert`` field is a string; map bools to it."""
    if value is None:
        return None
    return "true" if value else "false"


class _Resource:
    """Base for the ``databases``/``context`` sub-resources."""

    def __init__(self, wrapper: HydraDB):
        self._w = wrapper

    def _invoke(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Call an SDK method, dropping ``None`` kwargs so the SDK's own OMIT
        defaults apply, and translating any SDK/transport error.

        Positional arguments pass through untouched. The connector methods take
        their path parameters positionally (``connectors.get(id)``,
        ``connectors.delete_resource(id, resource_id)``), unlike the
        database/context methods which are keyword-only — and unlike kwargs,
        a positional is never dropped, which is right: a path parameter is
        never optional.
        """
        clean = {k: v for k, v in kwargs.items() if v is not None}
        try:
            return fn(*args, **clean)
        except ParsingError as exc:
            # A 2xx JSON answer that the SDK's generated response model rejects.
            # Newer 2.x releases made more response fields required; the CLI reads
            # the answer as a plain dict and never needed them. Hand the parsed
            # body on, so the caller unwraps it by shape as it does an SDK model.
            status = exc.status_code or 0
            if 200 <= status < 300 and isinstance(exc.body, dict):
                return _raw_response(exc.body)
            raise translate_sdk_error(exc) from exc
        except (ApiError, httpx.HTTPError) as exc:
            raise translate_sdk_error(exc) from exc

    def _invoke_write(
        self, fn: Callable[..., Any], *args: Any, extra_body: dict[str, Any] | None = None, **kwargs: Any
    ) -> Any:
        """:meth:`_invoke` for a write, sent once.

        The SDK retries a 5xx, 408, 409 or 429 up to twice. For a write, a 5xx
        leaves the outcome unknown: the first attempt may have been applied,
        so a retry can apply it again. The caller sees the error and decides.

        ``extra_body`` holds body fields that this SDK release has no keyword
        for (see :func:`_split_body`). The SDK adds them to the request body as
        they are, for a JSON body and a multipart form alike.
        """
        request_options: dict[str, Any] = {"max_retries": 0}
        if extra_body:
            request_options["additional_body_parameters"] = extra_body
        return self._invoke(fn, *args, request_options=request_options, **kwargs)


class _Databases(_Resource):
    """Database-scoped operations (was the ``tenant`` group)."""

    def create(
        self,
        *,
        database: str,
        embeddings_dimension: int | None = None,
        is_embeddings_tenant: bool | None = None,
        database_metadata_schema: Any | None = None,
    ) -> dict:
        resp = self._invoke_write(
            self._w._sdk.databases.create,
            database=database,
            embeddings_dimension=embeddings_dimension,
            is_embeddings_tenant=is_embeddings_tenant,
            database_metadata_schema=database_metadata_schema,
        )
        return _unwrap(resp)

    def delete(self, *, database: str) -> dict:
        resp = self._invoke_write(self._w._sdk.databases.delete, database=database)
        return _unwrap(resp)

    def list(self) -> dict:
        resp = self._invoke(self._w._sdk.databases.list)
        return _unwrap(resp)

    def collections(self, *, database: str | None = None) -> dict:
        resp = self._invoke(self._w._sdk.databases.collections, database=self._w._require_database(database))
        return _unwrap(resp)

    def delete_collection(self, *, database: str | None = None, collection: str) -> dict:
        """Delete one collection, leaving the parent database intact.

        Hand-rolled for the same reason :class:`_Graph` is: the pinned
        ``hydradb-sdk==2.1.2`` has no ``databases.delete_collection``. It reuses
        the wrapper's own ``httpx``, sends the same ``API-Version: 2`` header,
        unwraps the same envelope and raises the same
        :class:`HydraDBClientError`, so ``handle_api_error`` treats it exactly
        like an SDK call. When the SDK grows the method this becomes a one-line
        ``self._invoke`` and no caller changes.
        """
        db = self._w._require_database(database)
        if not (collection or "").strip():
            raise HydraDBClientError(0, "collection is required")
        url = f"{self._w._base_url.rstrip('/')}/databases/collections"
        headers = {
            **self._w._headers,
            "Authorization": f"Bearer {self._w._token}",
            "Content-Type": "application/json",
            "API-Version": "2",
        }
        try:
            response = httpx.request(
                "DELETE",
                url,
                headers=headers,
                params={"database": db, "collection": collection},
                timeout=self._w._timeout,
            )
        except httpx.HTTPError as exc:
            raise translate_sdk_error(exc) from exc
        self._w._on_response(response)

        return _unwrap_payload(_read_body(response)) or {}

    def stats(self, *, database: str | None = None) -> dict:
        resp = self._invoke(self._w._sdk.databases.stats, database=self._w._require_database(database))
        return _unwrap(resp)

    def readiness(self, *, database: str | None = None) -> dict:
        """Infrastructure provisioning status (CONTRACT: renamed away from ``status``)."""
        resp = self._invoke(self._w._sdk.databases.status, database=self._w._require_database(database))
        return _unwrap(resp)


class _Context(_Resource):
    """Context-family operations: query, ingest, list, inspect, delete, relations."""

    def query(
        self,
        *,
        query: str,
        kind: str | None = None,
        operator: str | None = None,
        max_results: int | None = None,
        mode: str | None = None,
        alpha: float | None = None,
        recency_bias: float | None = None,
        graph_context: bool | None = None,
        additional_context: str | None = None,
        query_by: str | None = None,
        titles: list[str] | None = None,
        acl: list[str] | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """The single retrieval entry point (absorbs recall full/preferences/keyword).

        Maps to the SDK's top-level ``client.query``; ``kind`` becomes ``type``.
        """
        database_name = self._w._require_database(database)
        collection_name = self._w._resolve_collection(collection)

        # hydradb-sdk 2.1.4 predates the titles field and would reject the
        # unknown keyword before sending a request. Use the wrapper's equivalent
        # v2 JSON transport only for title-filtered queries until the generated
        # SDK exposes it; ordinary queries remain on the SDK path.
        if titles:
            body = {
                key: value
                for key, value in {
                    "type": kind,
                    "query": query,
                    "operator": operator,
                    "max_results": max_results,
                    "mode": mode,
                    "alpha": alpha,
                    "recency_bias": recency_bias,
                    "graph_context": graph_context,
                    "additional_context": additional_context,
                    "query_by": query_by,
                    "titles": titles,
                    "acl": acl,
                    "database": database_name,
                    "collection": collection_name,
                }.items()
                if value is not None
            }
            resp = self._w._raw_post("/query", json_body=body)
            data = _unwrap_payload(resp)
        else:
            resp = self._invoke(
                self._w._sdk.query,
                type=kind,
                query=query,
                operator=operator,
                max_results=max_results,
                mode=mode,
                alpha=alpha,
                recency_bias=recency_bias,
                graph_context=graph_context,
                additional_context=additional_context,
                query_by=query_by,
                acl=acl,
                database=database_name,
                collection=collection_name,
            )
            data = _unwrap(resp)
        if not isinstance(data, dict):
            return {}
        # Carry the request id into the payload rather than dropping it with
        # the rest of `meta`. It is additive -- /query's data has no
        # `request_id` of its own -- so the documented `--output json` shape
        # gains a key and loses none, and `hydradb feedback` becomes reachable
        # by piping it. Without this the feedback command is unusable: nothing
        # else in the response identifies the query it would be about.
        request_id = _request_id_of(resp)
        if request_id and "request_id" not in data:
            data["request_id"] = request_id
        return data

    def ingest(
        self,
        *,
        kind: str,
        text: str | None = None,
        documents: File | list[File] | None = None,
        title: str | None = None,
        source_id: str | None = None,
        user_name: str | None = None,
        infer: bool | None = None,
        is_markdown: bool | None = None,
        upsert: bool | None = None,
        document_metadata: str | None = None,
        acl: list[str] | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """Ingest one memory (``memories``), one text/structured knowledge item
        (``app_knowledge``), or one knowledge file (``documents``) as a single
        multipart ``context/ingest`` call.

        Field choice matters (v2 handler, per the PRO-1298 ruling): only
        ``app_knowledge`` preserves a client-assigned ``id`` verbatim as the
        source_id — a ``documents`` upload always gets a server-minted uuid. So
        text/structured knowledge goes through ``app_knowledge`` (keeping
        ``--source-id`` addressable for later delete/verify), and ``documents``
        is reserved for actual FILE uploads where no client id is supplied.
        There is no ``app_sources`` on the SDK path (that was the v1 field).

        ``documents`` is one file or a list of files sent in one request (see
        ``do_ingest_knowledge_files``). ``document_metadata`` is a JSON array
        with one item per file, in the same order. An item may carry an ``id``,
        which the API keeps as the source id in place of the content hash.

        ``acl`` is the item's whole access list. Only an ``app_knowledge`` item
        carries one: a ``memories`` item has no ACL field, and a
        ``document_metadata`` item refuses the key.
        """
        memories: str | None = None
        app_knowledge: str | None = None
        if kind == "memory":
            memory: dict[str, Any] = {
                "text": text,
                "infer": True if infer is None else bool(infer),
                "is_markdown": bool(is_markdown),
            }
            if title:
                memory["title"] = title
            if source_id:
                memory["source_id"] = source_id
            if user_name:
                memory["user_name"] = user_name
            memories = json.dumps([memory])
        elif kind == "knowledge" and documents is None and text is not None:
            # Text/structured knowledge -> app_knowledge so a client-supplied id
            # survives verbatim as the source_id (empty id -> server mints one).
            # The server chunks an item with no kind as its whole JSON record,
            # acl_* fields included. A knowledge_base item is rendered from its
            # fields instead, so search returns the title and text (OSS-70).
            # The renderer does not read content.text, but inspect returns it as
            # the stored text, so the text goes in both places.
            item: dict[str, Any] = {
                "id": source_id or "",
                "content": {"text": text},
                "app_kind": "knowledge_base",
                "app_fields": {"body_text": text},
            }
            if title:
                item["title"] = title
            # The API infers by default, so only a refusal needs sending.
            if infer is False:
                item["infer"] = False
            if acl is not None:
                item["acl"] = list(acl)
            app_knowledge = json.dumps([item])
        if acl is not None and app_knowledge is None:
            raise ValueError("acl can be sent only with knowledge text; set it later with update()")

        fn = self._w._sdk.context.ingest
        # 2.1.8 has no app_knowledge keyword; the API still reads the form field.
        named, extra = _split_body(fn, {"app_knowledge": app_knowledge} if app_knowledge is not None else {})
        resp = self._invoke_write(
            fn,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            type=kind,
            memories=memories,
            documents=documents,
            document_metadata=document_metadata,
            upsert=_bool_str(upsert),
            extra_body=extra,
            **named,
        )
        return _unwrap(resp)

    def update(
        self,
        *,
        id: str,
        acl: list[str] | None = None,
        additional_metadata: dict[str, Any] | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """Replace an item's access list or merge into its additional metadata
        (``PATCH /context/{id}/metadata``), sent once.

        ``acl`` replaces the whole list: ``[]`` makes the item private and
        ``None`` leaves it as it is. The route needs the collection named.
        """
        resp = self._invoke_write(
            self._w._sdk.context.update_source_metadata,
            id,
            acl=acl,
            additional_metadata=additional_metadata,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
        )
        return _unwrap(resp)

    def list(
        self,
        *,
        kind: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        ids: list[str] | None = None,
        acl: list[str] | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        resp = self._invoke(
            self._w._sdk.context.list,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            type=kind,
            page=page,
            page_size=page_size,
            ids=ids,
            acl=acl,
        )
        data = _unwrap(resp)
        # The v2 list payload nests the real fields under `inner`; flatten it so
        # callers see the familiar {sources, total, pagination, ...} shape.
        if isinstance(data, dict):
            inner = data.get("inner")
            if isinstance(inner, dict):
                return inner
            if "inner" in data:
                return {k: v for k, v in data.items() if k != "inner"}
        return data

    def inspect(
        self,
        *,
        id: str,
        mode: str | None = None,
        expiry_seconds: int | None = None,
        acl: list[str] | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """Fetch a source's content, inferred content, and a download URL (was
        "fetch content")."""
        resp = self._invoke(
            self._w._sdk.context.inspect,
            id=id,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            mode=mode,
            expiry_seconds=expiry_seconds,
            acl=acl,
        )
        return _unwrap(resp)

    def delete(
        self,
        *,
        ids: list[str],
        kind: str | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        resp = self._invoke_write(
            self._w._sdk.context.delete,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            ids=ids,
            type=kind,
        )
        # A delete that removed nothing still answers HTTP 200, so no error
        # carries its request id. Keep it here, outside the payload, whose
        # documented `--output json` shape stays as it was.
        self._w.last_request_id = _request_id_of(resp)
        return _unwrap(resp)

    def relations(
        self,
        *,
        id: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
        cursor: float | None = None,
        acl: list[str] | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        resp = self._invoke(
            self._w._sdk.context.relations,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            id=id,
            type=kind,
            limit=limit,
            cursor=cursor,
            acl=acl,
        )
        return _unwrap(resp)

    def subgraph(
        self,
        *,
        id: str,
        kind: str | None = None,
        depth: int | None = None,
        max_sources: int | None = None,
        acl: list[str] | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """The connected subgraph of one item (``GET /context/{id}/subgraph``).

        Every item reachable from ``id`` through item-level relations — explicit
        links declared at ingest, a shared thread, parent/child hierarchy — plus
        the relations among the members and the structural graph around them.

        No SDK resource for this yet (CONTRACT §2 rule 7), so it takes the raw
        path behind the same surface: same headers, same envelope unwrap, same
        :class:`HydraDBClientError`. When the SDK grows ``context.subgraph``,
        only this method changes.
        """
        params: dict[str, Any] = {
            "database": self._w._require_database(database),
        }
        col = self._w._resolve_collection(collection)
        if col:
            params["collection"] = col
        if kind:
            params["type"] = kind
        if depth is not None:
            params["depth"] = depth
        if max_sources is not None:
            params["max_sources"] = max_sources
        # Repeated params (httpx encodes a list value as ?acl=a&acl=b), which
        # the API reads alongside the comma-separated form. Omit when unset:
        # the API treats [] the same as absent, so sending nothing keeps the
        # request faithful to what the caller said.
        if acl:
            params["acl"] = list(acl)
        # The id is a path segment: escape it, or an id with a slash walks the
        # request to a different route.
        return self._w._raw_get(f"/context/{quote(id, safe='')}/subgraph", params=params)

    def ingestion_status(
        self,
        *,
        ids: list[str],
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """Per-source indexing progress (CONTRACT: renamed away from ``status``)."""
        resp = self._invoke(
            self._w._sdk.context.status,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            ids=ids,
        )
        return _unwrap(resp)


class _Graph(_Resource):
    """BYOG (Bring Your Own Graph) operations — full Cypher over graph collections.

    Unlike every other resource here, this one does NOT go through the SDK: the
    pinned ``hydradb-sdk==2.1.2`` exposes ``context``, ``databases``,
    ``connectors`` and ``webhooks`` and has no ``byog`` resource at all, so the
    ``/byog/*`` endpoints are unreachable through it.

    It is still not a second client. It reuses the wrapper's own ``httpx``
    dependency, unwraps the same ``HandlerEnvelope`` by shape, and raises the
    same :class:`HydraDBClientError` with the same status codes, so
    ``handle_api_error`` treats a BYOG failure exactly like an SDK one. When the
    SDK grows a ``byog`` resource, this class is reimplemented over it and no
    caller changes.
    """

    def _request(self, method: str, path: str, *, json_body: Any = None, params: dict | None = None) -> Any:
        url = f"{self._w._base_url.rstrip('/')}{path}"
        headers = {
            **self._w._headers,
            "Authorization": f"Bearer {self._w._token}",
            "Content-Type": "application/json",
            # CONTRACT §2 rule 6. The SDK sends this on every call; a hand-rolled
            # path that omitted it would silently get v1 behaviour from the same
            # endpoints.
            "API-Version": "2",
        }
        try:
            response = httpx.request(
                method,
                url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=self._w._timeout,
            )
        except httpx.HTTPError as exc:
            raise translate_sdk_error(exc) from exc
        self._w._on_response(response)

        return _unwrap_payload(_read_body(response))

    def query(
        self,
        *,
        query: str,
        params: dict | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> list[dict]:
        """Run Cypher against one collection (``POST /byog/query``).

        Returns rows verbatim: a list of row dicts keyed by the query's RETURN
        column names. A write with no RETURN yields ``[]``, which is a success
        and must not be read as a failure.
        """
        body = {
            "database": self._w._require_database(database),
            "collection": collection or self._w.default_graph_collection,
            "query": query,
        }
        if params:
            body["params"] = params
        rows = self._request("POST", "/byog/query", json_body=body)
        return rows if isinstance(rows, list) else []

    def create_database(self, *, database: str) -> dict:
        """Create a graph database (``POST /byog/databases``). Ready immediately."""
        result = self._request("POST", "/byog/databases", json_body={"database": database})
        return result if isinstance(result, dict) else {}

    def collections(self, *, database: str | None = None) -> list[str]:
        """List the collections in a graph database (``GET /byog/collections``)."""
        result = self._request(
            "GET",
            "/byog/collections",
            params={"database": self._w._require_database(database)},
        )
        if isinstance(result, dict) and isinstance(result.get("collections"), list):
            return result["collections"]
        return []

    def drop_collection(self, *, collection: str, database: str | None = None) -> dict:
        """Drop one collection and all its data. Idempotent."""
        result = self._request(
            "DELETE",
            "/byog/collections",
            json_body={"database": self._w._require_database(database), "collection": collection},
        )
        return result if isinstance(result, dict) else {}

    def drop_database(self, *, database: str | None = None) -> dict:
        """Drop a graph database and every collection in it.

        ``deleted`` is ``False`` when the database was created through the
        standard database API and merely holds graph collections — in that case
        only the collections go. Callers must report that distinction rather
        than smoothing it over.
        """
        result = self._request(
            "DELETE",
            "/byog/databases",
            json_body={"database": self._w._require_database(database)},
        )
        return result if isinstance(result, dict) else {}


class _Feedback(_Resource):
    """``POST /feedback`` — was this query's answer any good?

    Hand-rolled rather than routed through ``sdk.feedback.submit`` (CONTRACT §2
    rule 7). The SDK *has* the resource, but its generated model cannot express
    a valid request: ``submit`` takes a union of ``{feedback}`` and
    ``{ground_truth}``, and ``ground_truth`` is itself a union of ``{answer}``
    and ``{source_ids}``. Both unions are undiscriminated and dropped every
    field their branches share -- ``request_id`` included -- so the correlation
    key the endpoint exists for is not on either model.

    It does happen to work today: the models are ``extra="allow"``, so
    undeclared fields ride along and reach the wire (verified against staging).
    But that means every field this endpoint needs travels as an accident of
    pydantic config, at two levels of nesting, and sending an answer together
    with source ids means picking one branch and smuggling the other past it.
    A generated model that cannot name its own required field is equivalent to
    no model. When the spec is fixed so the branches keep their siblings, this
    becomes a one-file change back to the SDK.
    """

    #: The server de-duplicates before applying its own 100-id cap, so the cap
    #: is checked HERE, after our own de-duplication -- 150 ids collapsing to
    #: 80 is a valid request and must not be refused locally.
    MAX_GROUND_TRUTH_SOURCE_IDS = 100

    def submit(
        self,
        *,
        request_id: str,
        feedback: str | None = None,
        rating: str | None = None,
        ground_truth_answer: str | None = None,
        ground_truth_source_ids: list[str] | None = None,
        source: str | None = None,
        metadata: dict | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """Record feedback about a query that already ran.

        ``request_id`` comes from that query's ``meta.request_id``, which
        ``context.query`` surfaces on its result. Nothing else about the
        original query is re-sent, so nothing has to be trusted from here.
        """
        rid = (request_id or "").strip()
        if not rid:
            raise HydraDBClientError(
                0,
                "feedback needs the request_id of the query it is about. "
                "Run 'hydradb query' and use the request id it prints.",
            )

        text = (feedback or "").strip()

        # Trimmed and de-duplicated because they are SCORED: the same document
        # listed twice would weight one piece of evidence as two.
        ids: list[str] = []
        seen: set[str] = set()
        for value in ground_truth_source_ids or []:
            candidate = (value or "").strip()
            if candidate and candidate not in seen:
                seen.add(candidate)
                ids.append(candidate)

        answer = (ground_truth_answer or "").strip()

        if not text and not answer and not ids:
            raise HydraDBClientError(
                0,
                "feedback needs something to record: pass --feedback, "
                "--ground-truth-answer, or --ground-truth-source-id. The server "
                "refuses an empty submission too, but only after a round trip.",
            )

        if len(ids) > self.MAX_GROUND_TRUTH_SOURCE_IDS:
            raise HydraDBClientError(
                0,
                f"at most {self.MAX_GROUND_TRUTH_SOURCE_IDS} distinct ground-truth "
                f"source ids, got {len(ids)}. A question answered by that many "
                "documents is not specific enough to grade retrieval against.",
            )

        ground_truth: dict = {}
        if answer:
            ground_truth["answer"] = answer
        if ids:
            ground_truth["source_ids"] = ids

        body: dict = {
            "request_id": rid,
            # The server defaults this to "user"; say it explicitly so the row
            # records who it came from rather than inheriting a default that
            # could change.
            "source": source or "user",
            "database": self._w._require_database(database),
        }
        scope = self._w._resolve_collection(collection)
        if scope:
            body["collection"] = scope
        if text:
            body["feedback"] = text
        if rating:
            body["rating"] = rating
        if ground_truth:
            body["ground_truth"] = ground_truth
        if metadata:
            body["metadata"] = metadata

        return _unwrap_payload(self._w._raw_post("/feedback", json_body=body))


class _Connectors(_Resource):
    """Managed integrations that sync external sources into a database.

    This resource is where CONTRACT §2's firewall earns its keep most visibly:
    the SDK's method for rotating a stored credential is generated from OpenAPI
    summary text and is called
    ``rotate_a_connectors_stored_o_auth_refresh_token``. That name is one
    regeneration away from changing, and no CLI command should ever reference
    it. Every method here exposes the canonical verb and maps to whatever the
    SDK currently calls it.

    The documented lifecycle is create → discover → configure → sync → poll →
    query → delete.
    """

    def providers(self) -> list[dict]:
        """The provider catalogue (``GET /connectors/providers``).

        Read from the API rather than hardcoded: the catalogue gains providers
        without a CLI release, and a baked-in list would quietly become a lie
        that tells users a supported provider does not exist.

        The SDK has no method for this endpoint — its ``connectors.list``
        ``provider`` argument filters *connectors*, not the catalogue — so this
        one call goes over raw HTTP. It still returns through the same error
        translation as every other method here.
        """
        result = self._w._raw_get("/connectors/providers")
        if isinstance(result, dict) and isinstance(result.get("providers"), list):
            return result["providers"]
        return []

    def provider(self, provider_id: str) -> dict:
        """One provider's credential schema and searchable/filterable fields."""
        result = self._w._raw_get("/connectors/providers", params={"id": provider_id})
        return result if isinstance(result, dict) else {}

    def list(self, *, provider: str | None = None) -> list[dict]:
        """List connectors for the organisation.

        Note the response is NOT enveloped — it is a bare ``{"connectors": [...]}``.
        ``_unwrap`` checks for the envelope shape rather than assuming it
        (CONTRACT §2 rule 2), which is exactly why that check exists: assuming
        the envelope here would silently return ``{}``.
        """
        resp = self._invoke(self._w._sdk.connectors.list, provider=provider)
        data = _unwrap_payload(_unwrap(resp))
        if isinstance(data, dict) and isinstance(data.get("connectors"), list):
            return data["connectors"]
        return []

    def get(self, connector_id: str) -> dict:
        resp = self._invoke(self._w._sdk.connectors.get, connector_id)
        return _unwrap(resp)

    def create(
        self,
        *,
        provider: str,
        name: str | None = None,
        database: str | None = None,
        collection: str | None = None,
        provider_account_scope: str | None = None,
        credentials: dict | None = None,
        auth_type: str | None = None,
        sync_interval_seconds: int | None = None,
    ) -> dict:
        resp = self._invoke_write(
            self._w._sdk.connectors.create,
            provider=provider,
            name=name,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            provider_account_scope=provider_account_scope,
            credentials=credentials,
            auth_type=auth_type,
            sync_interval_seconds=sync_interval_seconds,
        )
        return _unwrap(resp)

    def delete(self, connector_id: str) -> dict:
        resp = self._invoke_write(self._w._sdk.connectors.delete, connector_id)
        return _unwrap(resp)

    def discover(self, connector_id: str, *, cursor: str | None = None, limit: int | None = None) -> dict:
        """List resources available from the provider, before configuring any."""
        resp = self._invoke(self._w._sdk.connectors.discover, connector_id, cursor=cursor, limit=limit)
        return _unwrap(resp)

    def configure(
        self,
        connector_id: str,
        *,
        resources: list[dict],
        lookback_days: int | None = None,
    ) -> dict:
        """Activate resources and set sync options."""
        resp = self._invoke_write(
            self._w._sdk.connectors.configure,
            connector_id,
            resources=resources,
            lookback_days=lookback_days,
        )
        return _unwrap(resp)

    def resources(self, connector_id: str) -> list[dict]:
        """Configured resources and their per-resource sync state."""
        resp = self._invoke(self._w._sdk.connectors.list_resources, connector_id)
        data = _unwrap_payload(_unwrap(resp))
        if isinstance(data, dict) and isinstance(data.get("resources"), list):
            return data["resources"]
        return data if isinstance(data, list) else []

    def add_resource(
        self,
        connector_id: str,
        *,
        resource_id: str,
        resource_type: str | None = None,
        display_name: str | None = None,
        collection_override: str | None = None,
    ) -> dict:
        resp = self._invoke_write(
            self._w._sdk.connectors.create_resource,
            connector_id,
            resource_id=resource_id,
            resource_type=resource_type,
            display_name=display_name,
            collection_override=collection_override,
        )
        return _unwrap(resp)

    def remove_resource(self, connector_id: str, resource_id: str) -> dict:
        resp = self._invoke_write(self._w._sdk.connectors.delete_resource, connector_id, resource_id)
        return _unwrap(resp)

    def sync(self, connector_id: str) -> dict:
        """Trigger an on-demand sync cycle."""
        resp = self._invoke_write(self._w._sdk.connectors.sync, connector_id)
        return _unwrap(resp)

    # The SDK generates this method's name from the endpoint's summary text, so
    # it moves whenever the summary is reworded: 2.1.2 called it
    # ``rotate_a_connectors_stored_o_auth_refresh_token`` and 2.1.4 appends
    # ``_internal_use_only``. Absorbing that churn is what this wrapper is for
    # (CONTRACT S2), so the candidates live here, newest spelling first, rather
    # than pinning the CLI to one SDK release.
    _ROTATE_SDK_NAMES = (
        "rotate_a_connectors_stored_o_auth_refresh_token_internal_use_only",
        "rotate_a_connectors_stored_o_auth_refresh_token",
    )

    def rotate_credentials(self, connector_id: str, *, credentials: dict) -> dict:
        """Replace a connector's stored credentials."""
        for name in self._ROTATE_SDK_NAMES:
            fn = getattr(self._w._sdk.connectors, name, None)
            if fn is not None:
                # The body is the credentials object on every release, but the
                # keywords moved: up to 2.1.7 it is ``request=<dict>``, and 2.1.8
                # names one field, ``refresh_token=``. Keep the body the same.
                params = inspect.signature(fn).parameters
                if "request" in params:
                    named, extra = {"request": credentials}, {}
                else:
                    named, extra = _split_body(fn, credentials)
                    # A JSON null is a value the user sent, but ``_invoke`` drops
                    # None keywords. Send it in the extra body, where the SDK
                    # keeps it as null, as 2.1.7 does.
                    for field in [k for k, v in named.items() if v is None]:
                        extra[field] = named.pop(field)
                    # A required keyword the credentials do not hold goes as
                    # ``...``, the SDK's "omitted" value, which it leaves out of
                    # the body. The body then holds the credentials and nothing else.
                    for param, p in params.items():
                        if p.kind is p.KEYWORD_ONLY and p.default is p.empty and param not in named:
                            named[param] = ...
                resp = self._invoke_write(fn, connector_id, extra_body=extra, **named)
                return _unwrap(resp)
        # A rename we have not seen. Say so plainly instead of failing with a
        # bare AttributeError from somewhere inside the generated client.
        raise AttributeError(
            "hydradb-sdk exposes no known credential-rotation method; tried: " + ", ".join(self._ROTATE_SDK_NAMES)
        )


class HydraDB:
    """Canonical, hand-owned wrapper around the generated ``hydra_db`` SDK.

    Exposes :attr:`databases`, :attr:`context`, :attr:`graph` and
    :attr:`connectors` sub-resources whose method names follow the shared
    contract's canonical vocabulary.
    """

    def __init__(
        self,
        *,
        token: str | None = None,
        base_url: str | None = None,
        database: str | None = None,
        collection: str | None = None,
        graph_collection: str | None = None,
        timeout: float = 60.0,
        headers: dict[str, str] | None = None,
        on_response: Callable[[httpx.Response], None] | None = None,
    ):
        # ``headers`` ride on every request, the SDK's and the hand-rolled ones.
        # They never replace ``Authorization`` or ``API-Version``, and the SDK
        # still sends its ``X-Fern-*`` headers. ``on_response`` sees every
        # response before its body is read.
        self._headers = dict(headers or {})
        self._on_response = on_response or (lambda _response: None)
        self._sdk = _SdkHydraDB(
            token=token,
            base_url=base_url,
            timeout=timeout,
            headers=self._headers,
            # The client the SDK builds by default, plus the response hook.
            httpx_client=httpx.Client(
                timeout=timeout, follow_redirects=True, event_hooks={"response": [self._on_response]}
            ),
        )
        self.default_database = database
        self.default_collection = collection
        # A graph collection is a different namespace from a context collection:
        # the same database can hold both, and Cypher aimed at the wrong one
        # reads an empty graph rather than failing. So it is scoped separately
        # and never falls back to `default_collection`.
        self.default_graph_collection = graph_collection or DEFAULT_GRAPH_COLLECTION
        # The BYOG path is hand-rolled rather than an SDK call, so it needs the
        # raw credentials and base URL the SDK client keeps to itself.
        self._token = token
        self._base_url = base_url or DEFAULT_BASE_URL
        self._timeout = timeout
        # The request id of the last delete. Its no-op answer is HTTP 200, so
        # no error carries the id; `hydradb delete` reads it from here.
        self.last_request_id: str | None = None
        self.databases = _Databases(self)
        self.context = _Context(self)
        self.graph = _Graph(self)
        self.feedback = _Feedback(self)
        self.connectors = _Connectors(self)

    def _raw_get(self, path: str, *, params: dict | None = None) -> Any:
        """GET an endpoint the SDK does not expose, with the same error contract.

        Used for ``/connectors/providers`` and ``/context/{id}/subgraph``. It
        sends the same auth and
        ``API-Version: 2`` headers the SDK does, unwraps the envelope by shape,
        and raises the same :class:`HydraDBClientError`, so a caller cannot tell
        it apart from an SDK call and ``handle_api_error`` works unchanged.
        """
        headers = {
            **self._headers,
            "Authorization": f"Bearer {self._token}",
            # CONTRACT §2 rule 6 — omitting this would silently get v1 behaviour.
            "API-Version": "2",
        }
        try:
            response = httpx.get(
                f"{self._base_url.rstrip('/')}{path}",
                headers=headers,
                params=params,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise translate_sdk_error(exc) from exc
        self._on_response(response)

        return _unwrap_payload(_read_body(response))

    def _raw_post(self, path: str, *, json_body: Any) -> Any:
        """POST an endpoint the SDK cannot express, with the same error contract.

        The sibling of :meth:`_raw_get` (CONTRACT §2 rule 7). Same auth and
        ``API-Version: 2`` headers and the same translated error type. It
        returns the body with its envelope intact, because ``/query`` keeps the
        request id in ``meta``; callers unwrap with :func:`_unwrap_payload`.
        """
        headers = {
            **self._headers,
            "Authorization": f"Bearer {self._token}",
            "API-Version": "2",
        }
        try:
            response = httpx.post(
                f"{self._base_url.rstrip('/')}{path}",
                headers=headers,
                json=json_body,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise translate_sdk_error(exc) from exc
        self._on_response(response)

        return _read_body(response)

    def _require_database(self, database: str | None) -> str:
        db = database or self.default_database
        if not db or not str(db).strip():
            raise HydraDBClientError(
                0,
                # `database` is the canonical spelling (CONTRACT §1). Suggesting
                # the deprecated `tenant_id` sent people to a name the rest of
                # the CLI no longer documents.
                "No database specified. Use --database or run 'hydradb config set database <id>'.",
            )
        return db

    def _resolve_collection(self, collection: str | None) -> str | None:
        return collection or self.default_collection
