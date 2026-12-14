"""Opt-out usage telemetry for what never reaches the API (ENG-6009).

The API sees every request, and each one names the CLI in ``X-HydraDB-Client``.
So the CLI itself reports only local events: a new install
(``cli_installed``), ``login`` (``cli_logged_in``) and a failed command
(``cli_command_failed``, with a bounded error class).

The notice comes first. The first run prints it and sends nothing, so the user
can turn telemetry off before any event leaves the machine. ``cli_installed``
goes with the first event of a later command. ``--version`` and ``--help``
never send.

An event carries a random install id, the CLI and Python versions, the OS, and
the workspace id the API named for the saved key, if it named one. Never an
argument, content, an error message, an API key or an email. Every event also
passes the analytics sanitizer every HydraDB runtime shares.

Nothing is sent when ``DO_NOT_TRACK=1``, when ``HYDRADB_TELEMETRY=0``, after
``hydradb telemetry disable``, in a build without the PostHog key (source and
editable installs), or when the CLI talks to a customer-hosted HydraDB.

A command's events are held until it ends, then judged once against the
settings the command leaves behind: ``login --base-url`` to a customer-hosted
API, or ``telemetry disable``, sends nothing. The send runs on a daemon thread
with a short timeout; at exit the CLI waits at most ``EXIT_WAIT_SECONDS`` for
it, and every failure is dropped.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import hmac
import json
import os
import platform
import re
import sys
import tempfile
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
FIRST_RUN_NOTE = "This run sent nothing. Events start with your next command."

# A workspace id is a short slug; a header value of any other shape is not one.
_WORKSPACE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

_pending: list[threading.Thread] = []
# The running command's path, from when it starts until its events are sent or dropped.
_command: list[str] | None = None
# True when the running command only shows the version or help: it sends nothing.
_informational = False
# Events captured during the running command: (event, properties, uuid, timestamp).
_queue: list[tuple[str, dict[str, Any], str, str]] = []
# A workspace the API named before the install id existed (a first login), as
# (workspace_id, api_key, origin): its binding needs the install id, so
# finish() saves it once the first run has created one.
_unsaved_account: tuple[str, str, str] | None = None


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


# ── State in ~/.hydradb ──────────────────────────────────────────────────────
# Kept apart from config.json, which `logout` deletes: the install id and the
# user's choice outlive a logout. Each fact has its own file and one writer, so
# no command ever reads, edits and rewrites another command's state. A command
# that runs during `telemetry disable` cannot write the old choice back.
#
#   telemetry.json          {"install_id": ...}, created once, never rewritten
#   telemetry-install-pending  present from the first run (which shows the
#                           notice and sends nothing) until a later command
#                           sends cli_installed
#   telemetry-disabled      present after `hydradb telemetry disable`
#   telemetry-account.json  {"workspace_id": ..., "binding": ...}, the API's
#                           answer for one key at one API origin


def _install_file():
    return config.CONFIG_DIR / "telemetry.json"


def _disabled_file():
    return config.CONFIG_DIR / "telemetry-disabled"


def _pending_file():
    return config.CONFIG_DIR / "telemetry-install-pending"


def _account_file():
    return config.CONFIG_DIR / "telemetry-account.json"


def _read_json(path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _replace_json(path, data: dict[str, Any]) -> None:
    """Write ``data`` to a temporary file, then rename it over ``path``: a reader sees the old or the new file, whole."""
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=config.CONFIG_DIR, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _install_id() -> str | None:
    value = _read_json(_install_file()).get("install_id")
    try:
        return str(uuid.UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def _create_install_id() -> str | None:
    """Create the install id, or ``None`` when another run already did (or it cannot be saved).

    The file is created exclusively, so two first runs at once count one install.
    """
    install_id = str(uuid.uuid4())
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(_install_file(), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps({"install_id": install_id}, indent=2) + "\n")
    return install_id


def _claim_pending_install() -> bool:
    """True for the one run that removes the pending-install marker, and so sends ``cli_installed``."""
    try:
        _pending_file().unlink()
    except OSError:
        return False
    return True


def disabled_reason() -> str | None:
    """Why telemetry is off, or ``None`` when it is on."""
    if os.environ.get("DO_NOT_TRACK", "").strip() == "1":
        return "DO_NOT_TRACK=1 is set"
    if os.environ.get(ENV_TELEMETRY, "").strip().lower() in _OFF:
        return f"{ENV_TELEMETRY}={os.environ[ENV_TELEMETRY].strip()} is set"
    if _disabled_file().exists():
        return "turned off with 'hydradb telemetry disable'"
    if not _posthog_key.POSTHOG_KEY.startswith("phc_"):
        return "this build has no PostHog key (a source or development install)"
    if _app_env() == "customer_hosted":
        return "the CLI talks to a customer-hosted HydraDB, which sends no usage data"
    return None


def status() -> dict[str, Any]:
    """What ``hydradb telemetry status`` reports."""
    reason = disabled_reason()
    return {"enabled": reason is None, "reason": reason, "install_id": _install_id()}


def set_enabled(enabled: bool) -> None:
    """Save the user's choice. Raises ``OSError`` when it cannot be saved."""
    if enabled:
        with contextlib.suppress(FileNotFoundError):
            _disabled_file().unlink()
        return
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    _disabled_file().touch()
    forget_account()


def _binding(api_key: str, origin: str) -> str | None:
    """A local tag for one key at one API origin. Keyed by the install id; stored on this machine, never sent."""
    install_id = _install_id()
    if not install_id or not api_key or not origin:
        return None
    return hmac.new(install_id.encode(), f"{origin}\n{api_key}".encode(), hashlib.sha256).hexdigest()


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}" if parts.scheme and parts.netloc else ""
    except ValueError:
        return ""


def _current_binding() -> str | None:
    """The binding for the key and API origin the CLI would use now."""
    names = (config.ENV_API_KEY, *config._DEPRECATED_ENV_ALIASES[config.ENV_API_KEY])
    api_key = next((os.environ[name] for name in names if os.environ.get(name)), None)
    if not api_key:
        api_key = _read_json(config.CONFIG_FILE).get("api_key")
    return _binding(api_key, _origin(_base_url())) if isinstance(api_key, str) else None


# ── Events ───────────────────────────────────────────────────────────────────


def on_start(command: list[str], *, informational: bool = False) -> None:
    """Note that ``command`` started. Nothing is decided, written or sent until :func:`finish`.

    ``informational`` is true for ``--version`` and ``--help``: such a run can
    show the notice, but it sends nothing.
    """
    global _command, _informational
    with contextlib.suppress(Exception):  # telemetry never affects the command
        _command = list(command)
        _informational = informational
        _queue.clear()


def capture(event: str, properties: dict[str, Any] | None = None) -> None:
    """Hold ``event`` until the command ends; :func:`finish` sends it or drops it."""
    with contextlib.suppress(Exception):  # telemetry never affects the command
        _queue.append((event, dict(properties or {}), str(uuid.uuid4()), datetime.now(timezone.utc).isoformat()))


def finish() -> None:
    """At the end of a command: send its events in the background, or drop them when telemetry is off.

    The first run with telemetry on creates the install id and the
    pending-install marker, prints the notice, and sends nothing: the user
    sees the notice, and the off switch, before any event is sent.
    ``hydradb telemetry ...`` never counts as the first run. A later command
    that is not ``--version`` or ``--help`` removes the marker and sends
    ``cli_installed`` with its own events. When the install id cannot be saved
    nothing is sent, or every run would count as an install. Runs once per
    command; later calls do nothing.
    """
    global _command, _unsaved_account, _informational
    command, held, unsaved, informational = _command, list(_queue), _unsaved_account, _informational
    _command, _unsaved_account, _informational = None, None, False
    _queue.clear()
    with contextlib.suppress(Exception):  # telemetry never affects the command
        if command is None or disabled_reason():
            return
        install_id = _install_id()
        if install_id is None:
            if command[:1] == ["telemetry"]:
                return
            # Mark the install as pending first, so a crash between the two
            # writes cannot leave an install id that never reports its install.
            config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            _pending_file().touch()
            if _create_install_id() is None:  # another first run created it, and shows the notice
                return
            print(f"{NOTICE}\n{FIRST_RUN_NOTE}", file=sys.stderr)
            if unsaved and _install_id():
                _save_account(*unsaved)
            return
        if unsaved:
            _save_account(*unsaved)
        if informational:
            return
        events: list[tuple[str, dict[str, Any], str, str]] = []
        if _claim_pending_install():
            events.append(("cli_installed", {}, str(uuid.uuid4()), datetime.now(timezone.utc).isoformat()))
        events.extend(held)
        if not events:
            return
        batch = [
            _event(name, install_id, properties, event_id, timestamp)
            for name, properties, event_id, timestamp in events
        ]
        body = {"api_key": _posthog_key.POSTHOG_KEY, "batch": batch}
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
    """Keep the workspace id the API names for the key that made this request, for later events.

    An ``httpx`` response hook on every API call. The id is bound to that key
    and API origin, so an event is attributed to it only while the CLI still
    uses both. On a first run the binding waits for the install id, which
    :func:`finish` creates. It never raises: a hook that raised would fail the
    API call.
    """
    global _unsaved_account
    with contextlib.suppress(Exception):  # telemetry never affects the command
        workspace_id = response.headers.get("X-HydraDB-Workspace-Id", "")
        if not _WORKSPACE_ID.fullmatch(workspace_id) or disabled_reason():
            return
        scheme, _, api_key = response.request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return
        account = (workspace_id, api_key.strip(), _origin(str(response.request.url)))
        if _install_id() is None:
            _unsaved_account = account
            return
        _save_account(*account)


def _save_account(workspace_id: str, api_key: str, origin: str) -> None:
    binding = _binding(api_key, origin)
    account = {"workspace_id": workspace_id, "binding": binding}
    if binding and _read_json(_account_file()) != account:
        _replace_json(_account_file(), account)


def forget_account() -> None:
    """Drop the remembered workspace id: the saved key is changing or gone."""
    global _unsaved_account
    _unsaved_account = None
    with contextlib.suppress(Exception):  # telemetry never affects the command
        _account_file().unlink()


def _event(event: str, install_id: str, properties: dict[str, Any], event_id: str, timestamp: str) -> dict[str, Any]:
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
    account = _read_json(_account_file())
    workspace_id = account.get("workspace_id")
    binding = _current_binding()
    bound = binding is not None and hmac.compare_digest(str(account.get("binding", "")), binding)
    if bound and isinstance(workspace_id, str) and _WORKSPACE_ID.fullmatch(workspace_id):
        props["workspace_id"] = workspace_id
        props["$groups"] = {"workspace": workspace_id}
    return {
        "event": event,
        "distinct_id": install_id,
        "uuid": event_id,
        "timestamp": timestamp,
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
    """Send what a command that never reached :func:`finish` captured, then wait at most ``timeout`` seconds in all."""
    finish()
    deadline = time.monotonic() + timeout
    while _pending:
        _pending.pop().join(max(0.0, deadline - time.monotonic()))


atexit.register(flush)
