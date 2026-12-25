"""Configuration management for HydraDB CLI.

Handles API key storage, database/collection defaults, and base URL.
Config is stored in ``~/.hydradb/config.json``. Environment variables override
file-based config.

Environment variables use the canonical ``HYDRADB_`` prefix (CONTRACT §1). The
older ``HYDRA_DB_*`` / ``HYDRA_OPENCLAW_*`` names are still honoured as
deprecated aliases, each emitting exactly one stderr warning per process naming
its canonical replacement. The canonical name wins when both are set.
"""

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

from hydradb_cli.output import print_error

# Canonical environment variable names (CONTRACT §1).
ENV_API_KEY = "HYDRADB_API_KEY"
ENV_DATABASE = "HYDRADB_DATABASE"
ENV_COLLECTION = "HYDRADB_COLLECTION"
ENV_BASE_URL = "HYDRADB_BASE_URL"
ENV_ACL = "HYDRADB_ACL"
# Graph (BYOG) scope. A graph collection is a different namespace from a
# context collection, so it is configured separately and never falls back to
# HYDRADB_COLLECTION — Cypher aimed at the wrong one reads an empty graph
# rather than failing, which is the hardest kind of mistake to notice.
ENV_GRAPH_COLLECTION = "HYDRADB_GRAPH_COLLECTION"
DEFAULT_GRAPH_COLLECTION = "default"
# How long one request may wait for the API. The MCP server reads the same name.
ENV_TIMEOUT_SECONDS = "HYDRADB_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_SECONDS = 60.0

# Back-compat aliases for the historical constant names used elsewhere/in tests.
ENV_TENANT_ID = ENV_DATABASE
ENV_SUB_TENANT_ID = ENV_COLLECTION

# Deprecated env aliases still read (each warns once, naming the canonical name).
# A client aliases ONLY the legacy prefix it historically used — for the CLI that
# is `HYDRA_DB_*`. Other clients' prefixes (e.g. `HYDRA_OPENCLAW_*`, the plugin's
# bare `HYDRADB_TENANT_ID`) are intentionally NOT read here (CONTRACT §1).
_DEPRECATED_ENV_ALIASES: dict[str, list[str]] = {
    ENV_API_KEY: ["HYDRA_DB_API_KEY"],
    ENV_DATABASE: ["HYDRA_DB_TENANT_ID"],
    ENV_COLLECTION: ["HYDRA_DB_SUB_TENANT_ID"],
    # `HYDRADB_API_URL` is the spelling the CLI's own docs page shipped, so it is one of
    # this client's historical names under the §1 per-client scoping rule.
    ENV_BASE_URL: ["HYDRA_DB_BASE_URL", "HYDRADB_API_URL"],
}

DEFAULT_BASE_URL = "https://api.hydradb.com"
CONFIG_DIR = Path.home() / ".hydradb"
CONFIG_FILE = CONFIG_DIR / "config.json"

_warned_env_aliases: set[str] = set()


def _warn_env_alias(alias: str, canonical: str) -> None:
    if alias in _warned_env_aliases:
        return
    _warned_env_aliases.add(alias)
    print(  # noqa: T201 - deliberate one-line stderr deprecation notice
        f"warning: environment variable {alias} is deprecated; use {canonical} instead.",
        file=sys.stderr,
    )


def _env(canonical: str) -> str | None:
    """Resolve an env var by its canonical name, falling back to deprecated
    aliases (with a one-time warning). Canonical wins if both are set."""
    value = os.environ.get(canonical)
    if value:
        return value
    for alias in _DEPRECATED_ENV_ALIASES.get(canonical, []):
        alias_value = os.environ.get(alias)
        if alias_value:
            _warn_env_alias(alias, canonical)
            return alias_value
    return None


def _ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)


def validate_base_url(url: str, source: str) -> str:
    """Validate and normalize a base URL.

    Requirements (per PR #72):
    - Must have a scheme and host
    - Only ``https`` is allowed; ``http`` is allowed for loopback only
      (``localhost``, ``127.0.0.0/8``, ``::1``)
    - Rejects userinfo (``user:pass@``), query, fragment, whitespace,
      empty and non-string values
    - Strips trailing slash
    - Returns the clean URL string on success
    - Raises SystemExit (via print_error) on failure with a message that
      never exposes the raw URL credentials

    The ``source`` argument is the name shown in error messages,
    e.g. ``"config file"``, ``"environment variable"``, ``"--base-url"``,
    or ``"config set"``.
    """
    if not isinstance(url, str):
        print_error(
            f"Invalid base URL from {source}: must be a string, got {type(url).__name__}.",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits")

    url = url.strip()
    if not url:
        print_error(
            f"Invalid base URL from {source}: cannot be empty.",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits")

    # Reject userinfo (user:pass@)
    if "@" in url:
        print_error(
            f"Invalid base URL from {source}: must not contain user information (user:pass@).",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits")

    # Reject query and fragment
    if "?" in url or "#" in url:
        print_error(
            f"Invalid base URL from {source}: must not contain query (?) or fragment (#).",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits")

    parsed = urlsplit(url)

    # Check scheme
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        print_error(
            f"Invalid base URL from {source}: unsupported scheme '{scheme}'. Only https is allowed, "
            f"and http only for loopback addresses.",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits")

    # http only allowed for loopback
    if scheme == "http":
        hostname = parsed.hostname
        if hostname is None:
            print_error(
                f"Invalid base URL from {source}: http scheme requires a host.",
                error_class="invalid_base_url",
            )
            raise AssertionError("print_error exits")
        # Check for loopback: localhost, 127.0.0.0/8, ::1
        is_loopback = False
        if hostname.lower() == "localhost":
            is_loopback = True
        try:
            import ipaddress

            addr = ipaddress.ip_address(hostname)
            is_loopback = addr.is_loopback
        except ValueError:
            pass  # not an IP address, keep is_loopback as checked above

        if not is_loopback:
            print_error(
                f"Invalid base URL from {source}: http scheme is only allowed for loopback addresses "
                f"(localhost, 127.0.0.0/8, ::1).",
                error_class="invalid_base_url",
            )
            raise AssertionError("print_error exits")

    # Check port - must be a valid integer in range.
    # Do not read parsed.port again in the handler: it raises the same
    # ValueError for a malformed or out-of-range port.
    try:
        _ = parsed.port
    except ValueError:
        print_error(
            f"Invalid base URL from {source}: port must be a valid integer between 0 and 65535.",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits") from None

    # Host must be present
    if not parsed.hostname:
        print_error(
            f"Invalid base URL from {source}: must include a host.",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits")

    # Strip trailing slash (already done by rstrip above, but ensure consistency)
    clean_url = url.rstrip("/")
    if not clean_url:
        print_error(
            f"Invalid base URL from {source}: base URL cannot be just a scheme and host.",
            error_class="invalid_base_url",
        )
        raise AssertionError("print_error exits")

    return clean_url


def _read_config_file() -> dict:
    """The config file as a dict, ``{}`` when there is no file.

    A file that exists but cannot be read, is not valid JSON, or is not a JSON
    object stops the command with an error that names the file. Treating it
    as empty would hide the user's saved key and database behind a confusing
    "No database specified", and the next ``config set`` would overwrite the
    file and lose the saved API key.
    """
    if not CONFIG_FILE.exists():
        return {}
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        _config_file_error(f"is not valid JSON ({e})")
    except UnicodeError as e:
        _config_file_error(f"is not UTF-8 text ({e.reason})")
    except OSError as e:
        _config_file_error(f"cannot be read ({e.strerror or e})")
    if not isinstance(data, dict):
        _config_file_error(f"must hold a JSON object, not {type(data).__name__}")
    return data


def _config_file_error(problem: str) -> NoReturn:
    print_error(
        f"Config file {CONFIG_FILE} {problem}. Fix the file, or remove it with 'hydradb logout' "
        "and run 'hydradb login' again. Nothing was changed.",
        error_class="config_invalid",
    )
    raise AssertionError("print_error exits")  # pragma: no cover - print_error always raises


def _write_config_file(data: dict) -> None:
    """Write the config atomically, through a fresh 0600 temp file.

    The file holds the API key, so it must never be world-readable, never be
    truncated by an interrupted write, and never be written through a path
    someone else could have prepared. ``mkstemp`` gives all three: an
    unpredictable name in the config directory, created with ``O_EXCL`` and
    mode 0600, so a planted file or symlink at that name is an error rather
    than something we write through. ``os.replace`` then swaps it in, which is
    atomic on POSIX and on Windows alike.
    """
    _ensure_config_dir()
    fd, tmp_name = tempfile.mkstemp(dir=CONFIG_DIR, prefix=".config.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1  # fdopen owns the descriptor from here on
            fh.write(json.dumps(data, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, CONFIG_FILE)
    except BaseException:
        # Any failure before the replace leaves the previous config untouched:
        # drop the half-written temp file and let the error reach the caller.
        if fd != -1:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def get_api_key() -> str | None:
    """Get API key from env var or config file."""
    return _env(ENV_API_KEY) or _read_config_file().get("api_key")


def get_database() -> str | None:
    """Get default database (canonical name for the tenant scope).

    Reads the canonical config-file key ``database`` first, then the deprecated
    ``tenant_id`` key for back-compat with existing config files.
    """
    # Environment first: a set variable must not need a readable config file.
    env = _env(ENV_DATABASE)
    if env:
        return env
    file_cfg = _read_config_file()
    return file_cfg.get("database") or file_cfg.get("tenant_id")


def get_collection() -> str | None:
    """Get default collection (canonical name for the sub-tenant scope)."""
    env = _env(ENV_COLLECTION)
    if env:
        return env
    file_cfg = _read_config_file()
    return file_cfg.get("collection") or file_cfg.get("sub_tenant_id")


def get_graph_collection() -> str:
    """Default graph (BYOG) collection.

    Falls back to the literal "default" rather than to ``get_collection()``:
    the context collection names a memory/knowledge partition and means
    nothing to a graph, so inheriting it would silently point Cypher at a
    collection the user never chose.
    """
    env = _env(ENV_GRAPH_COLLECTION)
    if env:
        return env
    return _read_config_file().get("graph_collection") or DEFAULT_GRAPH_COLLECTION


def get_acl() -> list[str] | None:
    """Default principals to answer as, from ``HYDRADB_ACL`` (comma- or whitespace-separated).

    ``None`` when the variable is not set. ``[]`` when it is set but holds no
    principal: ``resolve_acl`` refuses that, because a blank value must not
    read as "no filter". So this does not use ``_env``, which treats both alike.
    """
    raw = os.environ.get(ENV_ACL)
    if raw is None:
        return None
    return [p for p in re.split(r"[,\s]+", raw) if p]


# Historical names kept as thin aliases so existing call sites keep working.
def get_tenant_id() -> str | None:
    """Deprecated internal alias for :func:`get_database`."""
    return get_database()


def get_sub_tenant_id() -> str | None:
    """Deprecated internal alias for :func:`get_collection`."""
    return get_collection()


def get_base_url() -> str:
    """Get API base URL from env var or config file."""
    env_val = _env(ENV_BASE_URL)
    if env_val:
        url = env_val.rstrip("/")
        return validate_base_url(url, "environment variable")
    file_cfg = _read_config_file()
    url = file_cfg.get("base_url", DEFAULT_BASE_URL)
    if url != DEFAULT_BASE_URL:
        # If the user set a non-default URL, validate it
        return validate_base_url(url, "config file")
    return DEFAULT_BASE_URL


def save_config(
    api_key: str | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
    base_url: str | None = None,
    database: str | None = None,
    collection: str | None = None,
) -> None:
    """Save configuration values to config file.

    ``database``/``collection`` are the canonical keys; ``tenant_id``/
    ``sub_tenant_id`` are their deprecated spellings. Each scope is one slot
    written under both spellings, so setting either name takes effect and a
    file written here stays readable by older CLI versions. The canonical
    argument wins when both are passed.
    """
    data = _read_config_file()
    if api_key is not None:
        data["api_key"] = api_key
    # Write both spellings of each scope. Storing only the name the caller
    # happened to use lets the other one shadow it: `get_database` reads
    # `database` before `tenant_id`, so saving `tenant_id` alone onto a config
    # that already has `database` would report success and change nothing.
    database_value = database if database is not None else tenant_id
    if database_value is not None:
        data["database"] = database_value
        data["tenant_id"] = database_value
    collection_value = collection if collection is not None else sub_tenant_id
    if collection_value is not None:
        data["collection"] = collection_value
        data["sub_tenant_id"] = collection_value
    if base_url is not None:
        data["base_url"] = validate_base_url(base_url.rstrip("/"), "config set")
    _write_config_file(data)


def clear_config() -> None:
    """Remove the config file."""
    if CONFIG_FILE.exists():
        CONFIG_FILE.unlink()


def database_env_vars() -> list[str]:
    """Names of the environment variables that set a database, in precedence order.

    Follows the same order as :func:`get_database`: the canonical name first,
    then its deprecated aliases. An empty value does not count. The first name
    is the one that wins; the others take over if it is unset.
    """
    return [name for name in (ENV_DATABASE, *_DEPRECATED_ENV_ALIASES.get(ENV_DATABASE, [])) if os.environ.get(name)]


def database_env_var() -> str | None:
    """Name of the environment variable that sets the database, or ``None``.

    ``doctor`` and ``login`` use it to tell the user which variable overrides
    the database saved in the config file, and ``get_full_config`` reports it
    in ``database_source``.
    """
    names = database_env_vars()
    return names[0] if names else None


def get_full_config() -> dict:
    """Return the resolved config (env vars override file values)."""
    file_cfg = _read_config_file()
    db_env_var = database_env_var()
    acl = get_acl()
    db_in_file = bool(file_cfg.get("database") or file_cfg.get("tenant_id"))
    return {
        "api_key": get_api_key(),
        "tenant_id": get_database(),
        "sub_tenant_id": get_collection(),
        "acl": acl,
        "base_url": get_base_url(),
        "config_file": str(CONFIG_FILE),
        "api_key_source": "env" if _env(ENV_API_KEY) else ("file" if file_cfg.get("api_key") else "none"),
        "tenant_id_source": "env" if db_env_var else ("file" if db_in_file else "none"),
        # Like `tenant_id_source`, but names the variable, e.g. "env: HYDRADB_DATABASE".
        "database_source": f"env: {db_env_var}" if db_env_var else ("file" if db_in_file else "none"),
        "acl_source": "none" if acl is None else "env",
    }
