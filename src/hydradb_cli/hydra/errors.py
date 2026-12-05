"""Error type and SDK-exception translation for the HydraDB wrapper.

The wrapper is the firewall between the generated ``hydradb-sdk`` and the rest
of the CLI. SDK calls raise ``hydra_db`` exception types (``ApiError`` and its
subclasses, ``ParsingError``) or raw ``httpx`` errors; every one of them is
translated back into the CLI's own :class:`HydraDBClientError` so the existing
``handle_api_error`` status-code table keeps working unchanged.
"""

from __future__ import annotations

from typing import Any

import httpx
from hydra_db.core.api_error import ApiError
from hydra_db.core.parse_error import ParsingError


class HydraDBClientError(Exception):
    """Raised when a HydraDB API call fails.

    ``status_code`` is the HTTP status (or ``0`` for network/transport errors);
    ``detail`` is a human-readable message; ``request_id`` is the id the API
    gave the failed request (``x-request-id`` / ``meta.request_id``), or
    ``None`` when no response came back. This is the single error type the
    CLI commands catch — SDK exception types never leak past the wrapper.
    """

    def __init__(self, status_code: int, detail: str, request_id: str | None = None):
        self.status_code = status_code
        self.detail = detail
        self.request_id = request_id
        super().__init__(f"HTTP {status_code}: {detail}")


def request_id_from(headers: Any = None, body: Any = None) -> str | None:
    """The request id of a failed response: the ``x-request-id`` header, else ``meta.request_id`` in the body.

    Support needs this id to find the request, so an error that drops it
    leaves the user with nothing to quote.
    """
    if headers:
        for key, value in dict(headers).items():
            if str(key).lower() == "x-request-id" and value:
                return str(value)
    meta = getattr(body, "meta", None)
    if meta is None and isinstance(body, dict):
        meta = body.get("meta")
    rid = getattr(meta, "request_id", None)
    if rid is None and isinstance(meta, dict):
        rid = meta.get("request_id")
    return rid if isinstance(rid, str) and rid else None


def _stringify_body(body: Any) -> str:
    """Pull a human-readable message out of an SDK error body.

    The body may be a pydantic ``HandlerErrorResponse``, a plain dict, a string,
    or ``None``. We return a clean message when we can find one, otherwise a
    ``str(dict)`` that ``handle_api_error`` can still ``ast.literal_eval``.
    """
    if body is None:
        return ""
    dump = getattr(body, "model_dump", None)
    if callable(dump):
        try:
            body = dump(mode="json", exclude_none=True)
        except Exception:
            return str(body)
    if isinstance(body, dict):
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        detail = body.get("detail") if isinstance(body.get("detail"), dict) else {}
        message = error.get("message") or detail.get("message") or body.get("message")
        if message:
            return str(message)
        return str(body)
    return str(body)


def translate_sdk_error(exc: Exception) -> HydraDBClientError:
    """Convert an SDK/transport exception into a :class:`HydraDBClientError`.

    ``ApiError`` covers every HTTP error status raised by the SDK (its per-status
    subclasses all inherit from it). ``ParsingError`` means the server returned
    an unexpected shape. ``httpx`` errors are transport-level (status ``0``),
    mirroring the messages the hand-rolled v1 client used to produce.
    """
    if isinstance(exc, ParsingError):
        status = exc.status_code or 0
        return HydraDBClientError(
            status,
            _stringify_body(exc.body) or "The server returned an unexpected response.",
            request_id_from(getattr(exc, "headers", None), exc.body),
        )
    if isinstance(exc, ApiError):
        status = exc.status_code or 0
        return HydraDBClientError(status, _stringify_body(exc.body) or str(exc), request_id_from(exc.headers, exc.body))
    if isinstance(exc, httpx.ConnectError):
        return HydraDBClientError(0, "Could not connect to the HydraDB API. Check your network and base URL.")
    if isinstance(exc, httpx.ConnectTimeout):
        return HydraDBClientError(0, "Connection timed out reaching the HydraDB API.")
    if isinstance(exc, httpx.ReadTimeout):
        return HydraDBClientError(0, "Request timed out waiting for a response. The server may be under heavy load.")
    if isinstance(exc, httpx.TimeoutException):
        return HydraDBClientError(0, f"Request timed out: {exc}")
    if isinstance(exc, httpx.HTTPError):
        return HydraDBClientError(0, f"Network error: {exc}")
    raise exc
