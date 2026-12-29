"""Common utilities shared across CLI commands."""

import math
import os
import sys

import httpx
from rich.markup import escape

from hydradb_cli import __version__, telemetry
from hydradb_cli.config import (
    DEFAULT_TIMEOUT_SECONDS,
    ENV_ACL,
    ENV_TIMEOUT_SECONDS,
    get_acl,
    get_api_key,
    get_base_url,
    get_collection,
    get_database,
    get_graph_collection,
)
from hydradb_cli.hydra import HydraDB, HydraDBClientError, billing_message
from hydradb_cli.output import print_error, warn_deprecated

# Help for --acl on every command that reads, so the text cannot drift between them.
ACL_READ_HELP = (
    "Principals to answer as, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). "
    "Restricts results to documents whose access list admits one of them. Defaults to HYDRADB_ACL. "
    "Omit both to search everything the API key can reach. A blank value is an error."
)


def mask_api_key(key: str) -> str:
    """Mask an API key for display, showing only prefix and suffix.

    The visible part is a fixed few characters at each end, chosen so that no
    key ever shows most of itself: a short key is hidden completely rather than
    half-revealed, because the point of the mask is that the value cannot be
    reconstructed from what is printed.
    """
    if len(key) >= 24:
        return f"{key[:8]}...{key[-4:]}"
    if len(key) >= 16:
        return f"{key[:4]}...{key[-4:]}"
    return "***"


def no_api_key_message() -> str:
    """The setup choice printed when no API key is configured: hosted first, then local.

    Plain lines with exact commands, so an agent can finish setup without the docs. The
    same two options are printed by the HydraDB MCP server and the coding-agent plugins.
    The setup tool writes the key to the project's env file, which this CLI does not read,
    so the last hosted line says how to give both values to the CLI.
    """
    return "\n".join(
        [
            "No API key configured. Choose one option:",
            "1. Hosted HydraDB (recommended):",
            "   No account: npx -y @hydradb/setup@latest init -y --agent generic --claimable --email <address>",
            "   Use the person's own email: only they can claim the database. Unclaimed, it is deleted after 3 days.",
            "   With an account: get an API key at https://dashboard.hydradb.com/keys",
            "   Then run: hydradb login --api-key <key> --database <database>"
            " (no account: copy both from the env file that setup wrote)",
            "   In a terminal, leave out --api-key to type the key at a hidden prompt.",
            "2. Local dev mode (free, no account):",
            '   pip install "selfgraph[mcp,kuzu]" && selfgraph install',
        ]
    )


def require_api_key() -> str:
    """Get the API key or exit with a helpful error."""
    key = get_api_key()
    if not key:
        # print_error escapes Rich markup, so "selfgraph[mcp,kuzu]" prints as typed.
        print_error(no_api_key_message(), error_class="missing_api_key")
    return key  # type: ignore[return-value]


def require_tenant_id(tenant_id: str | None = None) -> str:
    """Get the database (tenant) scope from argument, config, or exit with error."""
    tid = tenant_id or get_database()
    if not tid or not tid.strip():
        # A fresh install has neither: the missing key, with its setup choice, comes first.
        require_api_key()
        print_error(
            "No database specified. Use --database or run 'hydradb config set database <id>'.",
            error_class="missing_database",
        )
    return tid  # type: ignore[return-value]


def resolve_sub_tenant_id(sub_tenant_id: str | None = None) -> str | None:
    """Get the collection (sub-tenant) scope from argument or config (may be None)."""
    return sub_tenant_id or get_collection()


def resolve_acl(acl: list[str] | None = None) -> list[str] | None:
    """Principals a read answers as: ``--acl``, else ``HYDRADB_ACL``, else ``None`` (no filter).

    A blank principal exits with an error. The API reads a list of blank
    principals as no filter, so an unset shell variable (``--acl "$USER_EMAIL"``)
    would return restricted items.
    """
    if acl is not None:
        # The API splits a principal on commas on some reads, so "," is blank there too.
        if not acl or not all(p.replace(",", "").strip() for p in acl):
            print_error("--acl cannot be blank. Check that the shell variable you pass to it is set.")
        return acl
    principals = get_acl()
    if principals == []:
        print_error(
            f"{ENV_ACL} is set but blank. Set it to at least one principal, or unset it to read with no filter."
        )
    return principals


def format_acl(cfg: dict) -> str:
    """The ACL default from ``get_full_config`` as Rich markup, for the config displays."""
    if cfg["acl"] is None:
        return "[dim](not set)[/dim]"
    if not cfg["acl"]:
        return f"[red]blank[/red] [dim]({ENV_ACL} is set but blank: reads without --acl will fail)[/dim]"
    return f"{escape(', '.join(cfg['acl']))} [dim]({cfg['acl_source']})[/dim]"


def resolve_scope_flags(
    database: str | None = None,
    collection: str | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Collapse the canonical and deprecated scope flags into one pair (CONTRACT §1).

    ``--database``/``--collection`` are canonical; ``--tenant-id``/``--sub-tenant-id``
    remain as hidden aliases that warn once each. The canonical spelling wins when both
    are given. Every command routes its scope flags through here so the warning is
    emitted in exactly one place.
    """
    if tenant_id and not database:
        warn_deprecated("--tenant-id", "--database")
    if sub_tenant_id and not collection:
        warn_deprecated("--sub-tenant-id", "--collection")
    return database or tenant_id, collection or sub_tenant_id


def get_timeout_seconds() -> float:
    """The request timeout from ``HYDRADB_TIMEOUT_SECONDS``, or exit if it is not a positive number."""
    raw = os.environ.get(ENV_TIMEOUT_SECONDS)
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):
        print_error(f"{ENV_TIMEOUT_SECONDS} must be a positive number of seconds, got '{raw}'.")
    return seconds


# Names the CLI to the API on every request (ENG-6009). The API reads "<name>/<version>".
CLIENT_HEADERS = {"X-HydraDB-Client": f"hydradb-cli/{__version__}"}


def build_wrapper(
    api_key: str,
    base_url: str | None = None,
    database: str | None = None,
    collection: str | None = None,
) -> HydraDB:
    """Construct the SDK wrapper from explicit values (used by ``login``)."""
    return HydraDB(
        token=api_key,
        base_url=base_url or get_base_url(),
        database=database,
        collection=collection,
        timeout=get_timeout_seconds(),
        headers=CLIENT_HEADERS,
        on_response=telemetry.remember_account,
    )


def get_wrapper() -> HydraDB:
    """Create an authenticated HydraDB wrapper or exit with error.

    Default database/collection scope is pulled from config so commands can omit
    ``--tenant-id``/``--sub-tenant-id`` when a default is configured.
    """
    api_key = require_api_key()
    return HydraDB(
        token=api_key,
        base_url=get_base_url(),
        database=get_database(),
        collection=get_collection(),
        graph_collection=get_graph_collection(),
        timeout=get_timeout_seconds(),
        headers=CLIENT_HEADERS,
        on_response=telemetry.remember_account,
    )


def _extract_error_message(detail: str) -> str:
    """Pull a human-readable message out of structured or raw error details."""
    import ast

    try:
        parsed = ast.literal_eval(detail)
        if isinstance(parsed, dict):
            return parsed.get("message") or parsed.get("detail") or str(parsed)
        return str(parsed)
    except Exception:
        return detail


_STATUS_LABELS = {
    401: "Authentication failed",
    403: "Access denied",
    404: "Not found",
    422: "Invalid request",
    429: "Rate limited",
    500: "Server error",
}

_STATUS_HINTS = {
    401: "Check your API key or run 'hydradb login'.",
    403: "Your API key may not have permission for this operation.",
    429: "Wait and try again.",
}


def handle_api_error(e: HydraDBClientError, hint: str | None = None) -> None:
    """Print an API error with its HTTP status and the server's message, then exit."""
    if e.status_code == 0:
        print_error(f"Connection error: {e.detail}", error_class="network_error")
    billing = billing_message(e)
    if billing:
        # A billing refusal (PLAN_LIMITED / DAILY_*): one plain line, no retry hint.
        print_error(billing, request_id=getattr(e, "request_id", None), error_class="api_error", http_status=402)
    label = _STATUS_LABELS.get(e.status_code, "API error")
    msg = _extract_error_message(e.detail)
    hint = hint or _STATUS_HINTS.get(e.status_code)
    print_error(
        " ".join(part for part in (f"{label} (HTTP {e.status_code}):", msg, hint) if part),
        request_id=getattr(e, "request_id", None),
        error_class="api_error",
        http_status=e.status_code,
    )


def handle_network_error(e: httpx.RequestError) -> None:
    """Format and print a network-level error, then exit."""
    print_error(
        f"Network error: Unable to reach the HydraDB API. Check your connection and base URL. ({e})",
        error_class="network_error",
    )


def validate_range(value: float, name: str, low: float, high: float) -> None:
    """Validate a numeric value is within [low, high], or exit with error."""
    if not (low <= value <= high):
        print_error(f"--{name} must be between {low} and {high}, got {value}")


def require_non_empty(value: str | None, name: str) -> str:
    """Validate a string is non-empty/non-whitespace, or exit with error."""
    if not value or not value.strip():
        print_error(f"{name} cannot be empty.")
    return value.strip()  # type: ignore[union-attr]


def read_stdin_to_eof() -> str | None:
    """Read piped stdin until the writer closes it, however long that takes.

    For an explicit ``--text -``: the user asked for stdin, so a slow producer
    (``git log``, ``curl``, an LLM call) must not be cut off. Returns the
    stripped content, or None when it is empty or unreadable.
    """
    try:
        data = sys.stdin.read()
    except (OSError, ValueError):
        return None
    return data.strip() or None


def read_stdin_safe() -> str | None:
    """Read from stdin if data is available, without hanging.

    Only for input the user did NOT ask for (no ``--text``): a caller can leave
    an open pipe on stdin that never closes, so wait at most 0.1 s for the
    first byte. An explicit ``--text -`` uses :func:`read_stdin_to_eof`.
    Returns the stripped content or None if nothing is available.
    """
    if sys.stdin.isatty():
        return None

    import select

    try:
        ready, _, _ = select.select([sys.stdin], [], [], 0.1)
        if ready:
            data = sys.stdin.read().strip()
            return data if data else None
    except (OSError, ValueError):
        pass
    return None
