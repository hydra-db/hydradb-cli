"""Thin, hand-owned wrapper over ``hydradb-sdk`` (import package ``hydra_db``).

This is the firewall described in ``CONTRACT.md``: the SDK's method names are
generated from OpenAPI summary text and can be renamed by a patch release, so
every client wraps the SDK behind a hand-owned layer that exposes the *canonical*
vocabulary (§1) and pins the SDK **exactly** (never a range).

Responsibilities (CONTRACT §2):
  * own the ``hydradb-sdk`` dependency and construct ``HydraDB(token, base_url)``
  * unwrap ``HandlerEnvelope{data, success, meta}`` to plain dicts — but by
    *checking* for the envelope shape, never assuming it
  * translate SDK exceptions back into :class:`HydraDBClientError`
  * apply default database/collection scope from config
  * send ``API-Version: 2`` (the SDK does this by default)
"""

from __future__ import annotations

import email.utils
import inspect
import json
import random
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx
from hydra_db import HydraDB as _SdkHydraDB
from hydra_db.core.api_error import ApiError
from hydra_db.core.file import File
from hydra_db.core.parse_error import ParsingError

from hydradb_cli.hydra.errors import HydraDBClientError, _stringify_body, translate_sdk_error

# Restated rather than imported from ``config`` to keep this module free of a
# dependency on CLI configuration — the wrapper is meant to be portable.
DEFAULT_BASE_URL = "https://api.hydradb.com"
DEFAULT_GRAPH_COLLECTION = "default"
NO_DATABASE_MESSAGE = (
    "No database specified. Use --database or run 'hydradb config set database <id>'. "
    "List your databases with 'hydradb database list', or create one with 'hydradb database create <name>'."
)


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


def _merge_warning_field(target: dict[str, Any], key: str, value: Any) -> None:
    """Copy a payload warning field without replacing an existing value."""
    if key not in target:
        target[key] = value
        return
    existing = target.get("response_warnings", [])
    existing_items = existing if isinstance(existing, list) else [existing]
    value_items = value if isinstance(value, list) else [value]
    target["response_warnings"] = [*existing_items, *value_items]


def _with_warnings(data: Any, meta: Any) -> Any:
    """Preserve envelope warnings using the compatibility bridge from PR #41."""
    from hydradb_cli.output import err_console

    meta = _dump(meta)
    raw_warnings = meta.get("warnings") if isinstance(meta, dict) else None
    if not isinstance(raw_warnings, list):
        return data
    warnings = []
    for warning in raw_warnings:
        warning = _dump(warning)
        if (
            isinstance(warning, dict)
            and isinstance(warning.get("code"), str)
            and warning["code"]
            and (warning.get("message") is None or isinstance(warning["message"], str))
        ):
            warnings.append(warning)
    if not warnings:
        return data
    for warning in warnings:
        err_console.print("warning: " + json.dumps(warning, ensure_ascii=False), markup=False)
    if isinstance(data, dict):
        result = dict(data)
        _merge_warning_field(result, "warnings", warnings)
        return result
    return data


def _query_controls(
    *,
    query_explicit_relations: bool | None = None,
    follow_forceful_relations: bool | None = None,
    query_forceful_relations: bool | None = None,
    additional_graph_context: str | None = None,
    additional_context: str | None = None,
    context: str | None = None,
) -> dict[str, Any]:
    """Send each setting once under its new name, picking the first alias
    present and keeping false and empty-string overrides."""
    controls: dict[str, Any] = {}
    relations = next(
        (v for v in (query_explicit_relations, follow_forceful_relations, query_forceful_relations) if v is not None),
        None,
    )
    if relations is not None:
        controls["query_explicit_relations"] = relations
    hint = next((v for v in (additional_graph_context, additional_context, context) if v is not None), None)
    if hint is not None:
        controls["additional_graph_context"] = hint
    return controls


def _unwrap(obj: Any) -> Any:
    """Return the plain-dict payload for an SDK response.

    Enveloped responses collapse to their ``.data`` with additive warning and
    request-ID metadata; non-enveloped responses are dumped as-is.
    """
    if _is_envelope(obj):
        return _unwrap_payload({"data": _dump(obj.data), "meta": _dump(obj.meta), "success": obj.success})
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
        result = _with_warnings(data if data is not None else {}, body.get("meta"))
        rid = _request_id_of(body)
        if rid and isinstance(result, dict) and "request_id" not in result:
            result = {**result, "request_id": rid}
        return result
    return body if body is not None else {}


def _read_body(response: httpx.Response) -> Any:
    """The parsed JSON body of a request the wrapper sends itself.

    Raises :class:`HydraDBClientError` with the server's message on an error
    status. A success that is not JSON raises too, naming what came back: a
    proxy can answer 200 with an HTML page, and that page is not a result.
    """
    try:
        body = response.json() if response.content else None
    except ValueError:
        if not response.is_error:
            kind = response.headers.get("content-type") or "no content type"
            raise HydraDBClientError(
                response.status_code, f"expected a JSON response, got {kind}: {response.text[:200]}"
            ) from None
        body = response.text or None
    if response.is_error:
        raise HydraDBClientError(response.status_code, _stringify_body(body))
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


def _bool_str(value: bool | None) -> str | None:
    """The SDK's multipart ``upsert`` field is a string; map bools to it."""
    if value is None:
        return None
    return "true" if value else "false"


def _query_retry_delay(response: httpx.Response | None, retries: int) -> float:
    """Mirror the SDK read retry policy, as in PR #41's wire bridge."""
    if response is not None:
        headers = response.headers
        value = headers.get("retry-after-ms")
        try:
            delay = int(value) / 1000 if value is not None else 0
        except ValueError:
            delay = 0
        if delay > 0:
            return min(delay, 60.0)
        value = headers.get("retry-after")
        if value:
            try:
                delay = (
                    float(int(value))
                    if value.strip().isdigit()
                    else email.utils.parsedate_to_datetime(value).timestamp() - time.time()
                )
            except (ValueError, TypeError, OverflowError):
                delay = 0
            if delay > 0:
                return min(delay, 60.0)
        try:
            reset_delay = int(headers.get("x-ratelimit-reset", "0")) - time.time()
        except ValueError:
            reset_delay = 0
        if reset_delay > 0:
            return min(reset_delay, 60.0) * (1 + random.SystemRandom().random() * 0.2)
    return min(2.0**retries, 60.0) * (0.9 + random.SystemRandom().random() * 0.2)


#: Storage layouts (PRO-1618). ``split`` is every database that predates the
#: change: a knowledge and a memory corpus, selected by ``type`` on every call.
#: ``unified`` is one corpus; ``type`` is never sent to it.
LAYOUT_SPLIT = "split"
LAYOUT_UNIFIED = "unified"

#: Item cap on a unified ``POST /context/ingest``, checked locally so an
#: oversized batch is refused before it costs a round trip.
UNIFIED_INGEST_MAX_ITEMS = 100

#: The layout probe runs before every command, so it gets a short budget and
#: no SDK retries: a slow or failing ``GET /databases`` must not hold up (or
#: fail) a command that would otherwise succeed.
LAYOUT_PROBE_TIMEOUT_S = 5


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
        except (ApiError, ParsingError, httpx.HTTPError) as exc:
            raise translate_sdk_error(exc) from exc

    def _invoke_write(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """:meth:`_invoke` for a write, sent once.

        The SDK retries a 5xx, 408, 409 or 429 up to twice. For a write, a 5xx
        leaves the outcome unknown: the first attempt may have been applied,
        so a retry can apply it again. The caller sees the error and decides.
        """
        return self._invoke(fn, *args, request_options={"max_retries": 0}, **kwargs)


class _Databases(_Resource):
    """Database-scoped operations (was the ``tenant`` group)."""

    def create(
        self,
        *,
        database: str,
        embeddings_dimension: int | None = None,
        is_embeddings_tenant: bool | None = None,
        database_metadata_schema: Any | None = None,
        layout: str | None = None,
    ) -> dict:
        """Create a database.

        ``layout`` is the storage layout (PRO-1618), sent as the wire field
        ``type``: ``split`` or ``unified`` (one corpus; ``type`` is never sent
        on later calls). Without one the server picks, and current servers
        pick unified.
        """
        if layout is not None and layout not in (LAYOUT_SPLIT, LAYOUT_UNIFIED):
            raise ValueError(f"layout must be '{LAYOUT_SPLIT}' or '{LAYOUT_UNIFIED}', got {layout!r}")
        if layout is not None and "type" not in inspect.signature(self._w._sdk.databases.create).parameters:
            return self._w._raw_post(
                "/databases",
                json_body={
                    key: value
                    for key, value in {
                        "database": database,
                        "embeddings_dimension": embeddings_dimension,
                        "is_embeddings_tenant": is_embeddings_tenant,
                        "database_metadata_schema": database_metadata_schema,
                        "type": layout,
                    }.items()
                    if value is not None
                },
            )
        resp = self._invoke_write(
            self._w._sdk.databases.create,
            database=database,
            embeddings_dimension=embeddings_dimension,
            is_embeddings_tenant=is_embeddings_tenant,
            database_metadata_schema=database_metadata_schema,
            type=layout,
        )
        return _unwrap(resp)

    def delete(self, *, database: str) -> dict:
        resp = self._invoke_write(self._w._sdk.databases.delete, database=database)
        return _unwrap(resp)

    def list(self) -> dict:
        resp = self._invoke(self._w._sdk.databases.list)
        return _unwrap(resp)

    def layouts(self) -> dict[str, str]:
        """Every database this key can see, mapped to its storage layout.

        Read from ``GET /databases`` ``details[].type`` (PRO-1618) and memoised
        on the wrapper: a layout is fixed at creation, so it cannot go stale
        within one process. A database missing from ``details[]`` (an older
        server, or one that does not expose the field) is split, which is what
        every pre-PRO-1618 database is.
        """
        if self._w._layouts is not None:
            return self._w._layouts
        listed = _unwrap(
            self._invoke(
                self._w._sdk.databases.list,
                request_options={"timeout_in_seconds": LAYOUT_PROBE_TIMEOUT_S, "max_retries": 0},
            )
        )
        layouts: dict[str, str] = {}
        rows = listed.get("details") if isinstance(listed, dict) else None
        for row in rows or []:
            if isinstance(row, dict) and row.get("database"):
                layouts[str(row["database"])] = LAYOUT_UNIFIED if row.get("type") == LAYOUT_UNIFIED else LAYOUT_SPLIT
        self._w._layouts = layouts
        return layouts

    def layout(self, database: str) -> str:
        """The storage layout of one database: ``unified`` or ``split``.

        Split is what a SUCCESSFUL probe reports: a database missing from
        ``details[]`` (an older server, or one that does not expose the
        field) is what every pre-PRO-1618 database is. A failed probe
        propagates instead: answering split on a network, auth or parse
        failure would send the split request shape to a database that may
        be unified. Failures are not memoised either: ``layouts()`` only
        caches a response it actually got, so the next call asks again.
        """
        return self.layouts().get(database, LAYOUT_SPLIT)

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
        additional_graph_context: str | None = None,
        context: str | None = None,
        query_explicit_relations: bool | None = None,
        follow_forceful_relations: bool | None = None,
        query_forceful_relations: bool | None = None,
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
        controls = _query_controls(
            query_explicit_relations=query_explicit_relations,
            follow_forceful_relations=follow_forceful_relations,
            query_forceful_relations=query_forceful_relations,
            additional_graph_context=additional_graph_context,
            additional_context=additional_context,
            context=context,
        )

        if titles or any(key not in inspect.signature(self._w._sdk.query).parameters for key in controls):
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
                    **controls,
                    "query_by": query_by,
                    "titles": titles,
                    "acl": acl,
                    "database": database_name,
                    "collection": collection_name,
                }.items()
                if value is not None
            }
            result = self._w._raw_post("/query", json_body=body, read_only=True)
            return result if isinstance(result, dict) else {}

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
            **controls,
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

    def query_unified(
        self,
        *,
        query: str,
        operator: str | None = None,
        max_results: int | None = None,
        mode: str | None = None,
        alpha: float | None = None,
        recency_bias: float | None = None,
        graph_context: bool | None = None,
        additional_context: str | None = None,
        additional_graph_context: str | None = None,
        context: str | None = None,
        query_explicit_relations: bool | None = None,
        query_forceful_relations: bool | None = None,
        query_by: str | None = None,
        titles: list[str] | None = None,
        acl: list[str] | None = None,
        follow_forceful_relations: bool | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> tuple[dict, str | None]:
        """``POST /query`` against a physical UNIFIED database (PRO-1618).

        Never sends ``type``: a unified database has one corpus, and the server
        refuses ``knowledge``/``memory`` there. Unsupported request controls
        use the wrapper's raw transport; published SDK schemas withhold them.

        Returns ``(body, request_id)``. During rollout, the server can return
        either the unified body or V2RetrievalResult for the same physical
        layout. The body keeps its actual wire shape, dumped with
        ``exclude_unset`` so no key is added by SDK defaults.
        ``request_id`` is lifted from the envelope's ``meta`` for feedback.
        Envelope warnings are preserved alongside the response payload.
        """
        kwargs = {
            "database": self._w._require_database(database),
            "collection": self._w._resolve_collection(collection),
            "query": query,
            "operator": operator,
            "max_results": max_results,
            "mode": mode,
            "alpha": alpha,
            "recency_bias": recency_bias,
            "graph_context": graph_context,
            **_query_controls(
                query_explicit_relations=query_explicit_relations,
                follow_forceful_relations=follow_forceful_relations,
                query_forceful_relations=query_forceful_relations,
                additional_graph_context=additional_graph_context,
                additional_context=additional_context,
                context=context,
            ),
            "query_by": query_by,
            "titles": titles,
            "acl": acl,
        }
        if any(
            value is not None and key not in inspect.signature(self._w._sdk.query).parameters
            for key, value in kwargs.items()
        ):
            envelope = self._w._raw_post(
                "/query", json_body={k: v for k, v in kwargs.items() if v is not None}, unwrap=False, read_only=True
            )
            body = envelope
            if isinstance(envelope, dict) and "data" in envelope and {"success", "meta", "error"} & envelope.keys():
                body = _with_warnings(envelope["data"] or {}, envelope.get("meta"))
            if not isinstance(body, dict):
                raise HydraDBClientError(200, "Malformed query response: expected an object.")
            return body, _request_id_of(envelope)
        try:
            resp = self._w._sdk.query(**{k: v for k, v in kwargs.items() if v is not None})
        except ParsingError as exc:
            # A successful answer the SDK's model rejects (it requires every
            # list key, and the contract lets `forceful_relations` be absent)
            # is still the server's answer: use it as sent, no second request.
            envelope = exc.body if isinstance(exc.body, dict) else None
            body = envelope.get("data") if envelope else None
            if exc.status_code and 200 <= exc.status_code < 300:
                if not isinstance(body, dict):
                    raise HydraDBClientError(exc.status_code, "Malformed query response: expected an object.") from exc
                return _with_warnings(body, envelope.get("meta")), _request_id_of(envelope)
            raise translate_sdk_error(exc) from exc
        except (ApiError, httpx.HTTPError) as exc:
            raise translate_sdk_error(exc) from exc
        data = getattr(resp, "data", None)
        dump = getattr(data, "model_dump", None)
        body = dump(mode="json", by_alias=True, exclude_unset=True) if callable(dump) else data
        if not isinstance(body, dict):
            raise HydraDBClientError(200, "Malformed query response: expected an object.")
        return _with_warnings(body, getattr(resp, "meta", None)), _request_id_of(resp)

    def ingest(
        self,
        *,
        kind: str,
        text: str | None = None,
        documents: File | None = None,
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

        Multi-file ingest is a caller-side loop over this method (see
        ``ingest_many``); the SDK's ``documents`` takes exactly one file.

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
            item: dict[str, Any] = {"id": source_id or "", "content": {"text": text}}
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

        if (
            app_knowledge is not None
            and "app_knowledge" not in inspect.signature(self._w._sdk.context.ingest).parameters
        ):
            return self._w._raw_post(
                "/context/ingest",
                form_body={
                    key: value
                    for key, value in {
                        "database": self._w._require_database(database),
                        "collection": self._w._resolve_collection(collection),
                        "type": kind,
                        "app_knowledge": app_knowledge,
                        "document_metadata": document_metadata,
                        "upsert": _bool_str(upsert),
                    }.items()
                    if value is not None
                },
            )
        resp = self._invoke_write(
            self._w._sdk.context.ingest,
            database=self._w._require_database(database),
            collection=self._w._resolve_collection(collection),
            type=kind,
            memories=memories,
            app_knowledge=app_knowledge,
            documents=documents,
            document_metadata=document_metadata,
            upsert=_bool_str(upsert),
        )
        return _unwrap(resp)

    def ingest_context(
        self,
        items: list[dict[str, Any]],
        *,
        enrich: bool | None = None,
        upsert: bool | None = None,
        instructions: str | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """``POST /context/ingest`` on a UNIFIED database (PRO-1618).

        A JSON body whose ``context`` list holds items of exactly one ``text``
        or one ``conversation`` each, in the contract's field names. No
        ``type``, no multipart, none of the split-era fields. Items are sent as
        given; ``enrich``/``upsert``/``instructions`` are the request-level
        defaults for them and travel only when set.

        Returns the 202 payload: ``results[].id`` is the item's
        ``context_id`` (server-minted when the item carried none).
        """
        if not items:
            raise ValueError("ingest_context needs at least one item")
        if len(items) > UNIFIED_INGEST_MAX_ITEMS:
            raise ValueError(f"at most {UNIFIED_INGEST_MAX_ITEMS} items per request, got {len(items)}")
        for index, item in enumerate(items):
            if not isinstance(item, dict) or ("text" in item) == ("conversation" in item):
                raise ValueError(f"context[{index}] must carry exactly one of 'text' or 'conversation'")
        # A JSON body, as the shared conformance vector `ingest-unified-json`
        # requires. The SDK (2.1.6) can only send `context` as a multipart form
        # field, so this one call stays on the raw path.
        body: dict[str, Any] = {"database": self._w._require_database(database)}
        coll = self._w._resolve_collection(collection)
        if coll:
            body["collection"] = coll
        body["context"] = list(items)
        if enrich is not None:
            body["enrich"] = bool(enrich)
        if upsert is not None:
            body["upsert"] = bool(upsert)
        if instructions is not None:
            body["instructions"] = instructions
        result = self._w._raw_post("/context/ingest", json_body=body)
        return result if isinstance(result, dict) else {}

    def ingest_many(
        self,
        *,
        kind: str,
        documents: list[File],
        upsert: bool | None = None,
        document_metadata: str | None = None,
        database: str | None = None,
        collection: str | None = None,
    ) -> dict:
        """Ingest N files by looping :meth:`ingest` once per file and merging the
        per-file results into one response — the SDK accepts a single file per
        call, so files must never be silently dropped."""
        merged: dict[str, Any] = {"success_count": 0, "failed_count": 0, "results": []}
        for document in documents:
            result = self.ingest(
                kind=kind,
                documents=document,
                upsert=upsert,
                document_metadata=document_metadata,
                database=database,
                collection=collection,
            )
            merged["success_count"] += result.get("success_count") or 0
            merged["failed_count"] += result.get("failed_count") or 0
            merged["results"].extend(result.get("results") or [])
            for key in ("warnings", "response_warnings"):
                if key in result:
                    warnings = result[key]
                    merged.setdefault(key, []).extend(warnings if isinstance(warnings, list) else [warnings])
        return merged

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
                flattened = dict(inner)
                for key in ("warnings", "response_warnings"):
                    if key in data:
                        _merge_warning_field(flattened, key, data[key])
                return flattened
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

        return self._w._raw_post("/feedback", json_body=body)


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
                resp = self._invoke_write(fn, connector_id, request=credentials)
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
    ):
        self._sdk = _SdkHydraDB(token=token, base_url=base_url, timeout=timeout)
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
        # Storage layouts by database name, filled by the first
        # ``databases.layouts()`` probe (PRO-1618). None until then.
        self._layouts: dict[str, str] | None = None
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

        return _unwrap_payload(_read_body(response))

    def _raw_post(
        self,
        path: str,
        *,
        json_body: Any = None,
        form_body: dict | None = None,
        unwrap: bool = True,
        read_only: bool = False,
    ) -> Any:
        """POST an endpoint the SDK cannot express, with the same error contract.

        The sibling of :meth:`_raw_get` (CONTRACT §2 rule 7). Same auth and
        ``API-Version: 2`` headers and the same translated error type. By
        default it unwraps the envelope once; ``unwrap=False`` preserves the
        body when a caller needs the envelope's request id separately.
        """
        headers = {
            "Authorization": f"Bearer {self._token}",
            "API-Version": "2",
        }
        for attempt in range(3 if read_only else 1):
            try:
                response = httpx.post(
                    f"{self._base_url.rstrip('/')}{path}",
                    headers=headers,
                    **(
                        {"files": {key: (None, value) for key, value in form_body.items()}}
                        if form_body is not None
                        else {"json": json_body}
                    ),
                    timeout=self._timeout,
                )
            except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                if read_only and attempt < 2:
                    time.sleep(_query_retry_delay(None, attempt))
                    continue
                raise translate_sdk_error(exc) from exc
            except httpx.HTTPError as exc:
                raise translate_sdk_error(exc) from exc
            if read_only and attempt < 2 and (response.status_code >= 500 or response.status_code in (408, 409, 429)):
                time.sleep(_query_retry_delay(response, attempt))
                continue
            break

        body = _read_body(response)
        return _unwrap_payload(body) if unwrap else body

    def _require_database(self, database: str | None) -> str:
        db = database or self.default_database
        if not db or not str(db).strip():
            raise HydraDBClientError(0, NO_DATABASE_MESSAGE)
        return db

    def _resolve_collection(self, collection: str | None) -> str | None:
        return collection or self.default_collection
