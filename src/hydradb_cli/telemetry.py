"""Opt-out usage telemetry for what never reaches the API (ENG-6009).

The API sees every request, and each one names the CLI in ``X-HydraDB-Client``.
So the CLI itself reports only local events: the first run after install
(``cli_installed``), ``login`` (``cli_logged_in``) and a failed command
(``cli_command_failed``, with a bounded error class).

An event carries a random install id, the CLI and Python versions, the OS, and
the workspace id the API named for the saved key, if it named one. Never an
argument, content, an error message, an API key or an email. Every event also
passes the analytics sanitizer every HydraDB runtime shares.

Nothing is sent when ``DO_NOT_TRACK=1``, when ``HYDRADB_TELEMETRY=0``, after
``hydradb telemetry disable``, or in a build without the PostHog key (source
and editable installs). A send runs on a daemon thread with a short timeout;
at exit the CLI waits at most ``EXIT_WAIT_SECONDS`` for it, and every failure
is dropped.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import platform
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from hydradb_cli import __version__, _posthog_key, config

CAPTURE_URL = "https://us.i.posthog.com/batch/"
SEND_TIMEOUT_SECONDS = 1.0
EXIT_WAIT_SECONDS = 1.0

CLIENT_NAME = "hydradb-cli"
ENV_TELEMETRY = "HYDRADB_TELEMETRY"
_OFF = frozenset({"0", "false", "off", "no"})

NOTICE = (
    "HydraDB CLI sends anonymous usage events: the first run, logins and failed commands, with the CLI version, "
    "OS and a random install id. It never sends arguments, content, error messages, API keys or emails.\n"
    "Turn it off with 'hydradb telemetry disable', HYDRADB_TELEMETRY=0 or DO_NOT_TRACK=1."
)

# A workspace id is a short slug; a header value of any other shape is not one.
_WORKSPACE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

_pending: list[threading.Thread] = []


# ── Shared analytics sanitizer ───────────────────────────────────────────────
# Same rules and test vectors as the dashboard's sanitizeAnalytics.ts and the
# MCP server's src/sanitize.ts. At any depth, a property whose name is a
# credential name (ignoring case and punctuation) is dropped. A URL keeps its
# origin and path and only its utm_* parameters; credentials and the fragment go.

_PRIVATE_FIELDS = frozenset(
    {
        "token",
        "apikey",
        "xapikey",
        "authorization",
        "proxyauthorization",
        "password",
        "secret",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "clientsecret",
        "codeverifier",
    }
)
_ATTRIBUTION_PARAMS = frozenset({"utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"})
_URL_PROPERTY = re.compile(r"(?:^|[_$])(?:url|referrer|href)$", re.IGNORECASE)
_HTTP_URL = re.compile(r"^https?://", re.IGNORECASE)
_DEFAULT_PORTS = {"http": 80, "https": 443}


def sanitize_url(value: str) -> str:
    """``value`` with no credentials, fragment or non-utm query parameter; ``""`` when it is not an http(s) URL."""
    if value == "$direct":
        return value
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return ""
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc += f":{port}"
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k in _ATTRIBUTION_PARAMS])
    return urlunsplit((scheme, netloc, parts.path or "/", query, ""))


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, dict):
        return sanitize(value)
    if isinstance(value, str) and _HTTP_URL.match(value):
        return sanitize_url(value)
    return value


def sanitize(properties: dict[str, Any]) -> dict[str, Any]:
    """``properties`` without credential-named keys, with every URL cleaned."""
    clean: dict[str, Any] = {}
    for name, value in properties.items():
        if re.sub(r"[^a-z0-9]", "", name.lower()) in _PRIVATE_FIELDS:
            continue
        is_url_property = isinstance(value, str) and _URL_PROPERTY.search(name)
        clean[name] = sanitize_url(value) if is_url_property else _sanitize_value(value)
    return clean


# ── State: ~/.hydradb/telemetry.json ─────────────────────────────────────────
# Kept apart from config.json, which `logout` deletes: the install id and the
# user's choice outlive a logout.


def _state_file():
    return config.CONFIG_DIR / "telemetry.json"


def _read_state() -> dict[str, Any]:
    try:
        state = json.loads(_state_file().read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_state(state: dict[str, Any]) -> None:
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    _state_file().write_text(json.dumps(state, indent=2) + "\n")


def _install_id(state: dict[str, Any]) -> str | None:
    value = state.get("install_id")
    try:
        return str(uuid.UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def disabled_reason(state: dict[str, Any] | None = None) -> str | None:
    """Why telemetry is off, or ``None`` when it is on."""
    if os.environ.get("DO_NOT_TRACK", "").strip() == "1":
        return "DO_NOT_TRACK=1 is set"
    if os.environ.get(ENV_TELEMETRY, "").strip().lower() in _OFF:
        return f"{ENV_TELEMETRY}={os.environ[ENV_TELEMETRY].strip()} is set"
    if (_read_state() if state is None else state).get("enabled") is False:
        return "turned off with 'hydradb telemetry disable'"
    if not _posthog_key.POSTHOG_KEY.startswith("phc_"):
        return "this build has no PostHog key (a source or development install)"
    return None


def status() -> dict[str, Any]:
    """What ``hydradb telemetry status`` reports."""
    state = _read_state()
    reason = disabled_reason(state)
    return {"enabled": reason is None, "reason": reason, "install_id": _install_id(state)}


def set_enabled(enabled: bool) -> None:
    """Save the user's choice. Raises ``OSError`` when it cannot be saved."""
    state = _read_state()
    state["enabled"] = enabled
    _write_state(state)


# ── Events ───────────────────────────────────────────────────────────────────


def on_start(command: list[str]) -> None:
    """On the first run with telemetry on: print the notice once and send ``cli_installed``.

    Skipped for ``hydradb telemetry ...``, so a user can turn it off before
    anything is sent. Nothing is shown or sent when the install id cannot be
    saved, or every run would count as an install.
    """
    with contextlib.suppress(Exception):  # telemetry never affects the command
        state = _read_state()
        if command[:1] == ["telemetry"] or disabled_reason(state) or _install_id(state):
            return
        state["install_id"] = str(uuid.uuid4())
        _write_state(state)
        print(NOTICE, file=sys.stderr)
        capture("cli_installed")


def capture(event: str, properties: dict[str, Any] | None = None) -> None:
    """Send ``event`` in the background, or nothing when telemetry is off."""
    with contextlib.suppress(Exception):  # telemetry never affects the command
        state = _read_state()
        install_id = _install_id(state)
        if disabled_reason(state) or not install_id:
            return
        body = {"api_key": _posthog_key.POSTHOG_KEY, "batch": [_event(event, install_id, state, properties or {})]}
        thread = threading.Thread(target=_send, args=(body,), name="hydradb-telemetry", daemon=True)
        thread.start()
        _pending.append(thread)


def command_failed(command: list[str], error_class: str, **properties: Any) -> None:
    """Send ``cli_command_failed``: which command, and a bounded class of why. Never the message."""
    capture(
        "cli_command_failed",
        {"command": " ".join(command), "error_class": error_class, **properties},
    )


def remember_account(response: httpx.Response) -> None:
    """Keep the workspace id the API names for the caller's key, for later events.

    An ``httpx`` response hook on every API call. It writes only when the id
    changes, and never raises: a hook that raised would fail the API call.
    """
    with contextlib.suppress(Exception):  # telemetry never affects the command
        workspace_id = response.headers.get("X-HydraDB-Workspace-Id", "")
        if not _WORKSPACE_ID.fullmatch(workspace_id):
            return
        state = _read_state()
        if disabled_reason(state) or state.get("workspace_id") == workspace_id:
            return
        state["workspace_id"] = workspace_id
        _write_state(state)


def forget_account() -> None:
    """Drop the remembered workspace id: the saved key is changing or gone."""
    with contextlib.suppress(Exception):  # telemetry never affects the command
        state = _read_state()
        if state.pop("workspace_id", None) is not None:
            _write_state(state)


def _event(event: str, install_id: str, state: dict[str, Any], properties: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = {
        "$lib": CLIENT_NAME,
        "$lib_version": __version__,
        # The install id is not a person; no GeoIP lookup on the user's address.
        "$process_person_profile": False,
        "$geoip_disable": True,
        "schema_version": 1,
        "surface": "cli",
        "source_surface": "cli",
        "client": "cli",
        "client_name": CLIENT_NAME,
        "client_version": __version__,
        "app_env": _app_env(),
        "os": platform.system().lower(),
        "python_version": platform.python_version(),
        "is_ci": bool(os.environ.get("CI")),
        **{k: v for k, v in properties.items() if v is not None},
    }
    workspace_id = state.get("workspace_id")
    if isinstance(workspace_id, str) and _WORKSPACE_ID.fullmatch(workspace_id):
        props["workspace_id"] = workspace_id
        props["$groups"] = {"workspace": workspace_id}
    return {
        "event": event,
        "distinct_id": install_id,
        "uuid": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "properties": sanitize(props),
    }


def _app_env() -> str:
    """The HydraDB environment the CLI talks to, read from its API base URL."""
    host = urlsplit(_base_url()).hostname or ""
    if host == "api.hydradb.com":
        return "production"
    if host in ("localhost", "127.0.0.1", "::1"):
        return "development"
    if host.endswith(".hydradb.com"):
        return "staging"
    return "customer_hosted"


def _base_url() -> str:
    """:func:`config.get_base_url` without its warnings, or its error on an unreadable config file."""
    names = (config.ENV_BASE_URL, *config._DEPRECATED_ENV_ALIASES[config.ENV_BASE_URL])
    url = next((os.environ[name] for name in names if os.environ.get(name)), None)
    if not url:
        try:
            url = json.loads(config.CONFIG_FILE.read_text()).get("base_url")
        except (OSError, ValueError, AttributeError):
            url = None
    return url if isinstance(url, str) and url else config.DEFAULT_BASE_URL


def _send(body: dict[str, Any]) -> None:
    with contextlib.suppress(Exception):  # telemetry never affects the command
        httpx.post(CAPTURE_URL, json=body, timeout=SEND_TIMEOUT_SECONDS)


def flush(timeout: float = EXIT_WAIT_SECONDS) -> None:
    """Wait at most ``timeout`` seconds in all for the sends still running."""
    deadline = time.monotonic() + timeout
    while _pending:
        _pending.pop().join(max(0.0, deadline - time.monotonic()))


atexit.register(flush)
