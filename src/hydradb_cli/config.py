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
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

from hydradb_cli.output import hide_secret, print_error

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


# Config-file keys that name a place on one server. They mean nothing on another.
_SCOPE_KEYS = ("database", "tenant_id", "collection", "sub_tenant_id", "graph_collection")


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
        data = json.loads(CONFIG_FILE.read_text())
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
    _ensure_config_dir()
    CONFIG_FILE.write_text(json.dumps(data, indent=2) + "\n")
    # Restrict permissions on config file (contains API key)
    CONFIG_FILE.chmod(0o600)


def clean_api_key(key: str, source: str) -> str:
    """``key`` without the whitespace around it, or exit with an error when it cannot be a key.

    A ``.env`` file with Windows line ends or a careless paste adds a stray
    character. The HTTP client refuses such a header and quotes it, key
    included, so every key is cleaned here before it is used or saved. The
    error names ``source`` and never shows the key. An all-blank key gives "".
    """
    key = key.strip()
    if not all("!" <= char <= "~" for char in key):
        print_error(
            f"The API key from {source} has a space, a control character or a non-ASCII character inside it. "
            "Copy the key again. The key is not shown here.",
            error_class="invalid_api_key",
        )
    hide_secret(key)
    return key


def api_key_env_var() -> str | None:
    """Name of the environment variable that sets the API key, or ``None``. A blank one does not count."""
    names = (ENV_API_KEY, *_DEPRECATED_ENV_ALIASES[ENV_API_KEY])
    return next((name for name in names if os.environ.get(name, "").strip()), None)


def _env_api_key() -> str:
    name = api_key_env_var()
    if name is None:
        return ""
    if name != ENV_API_KEY:
        _warn_env_alias(name, ENV_API_KEY)
    return clean_api_key(os.environ[name], f"the environment ({name})")


def get_api_key() -> str | None:
    """Get API key from env var or config file."""
    return _env_api_key() or clean_api_key(str(_read_config_file().get("api_key") or ""), str(CONFIG_FILE)) or None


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


def _clean_url(url: str | None) -> str:
    """``url`` without the whitespace around it and the slashes at its end. "/" names no server, so it gives ""."""
    return (url or "").strip().rstrip("/")


def shown_url(url: str) -> str:
    """``url`` for display, without the credentials that a ``user:password@`` part holds."""
    return re.sub(r"//[^/]*@", "//***@", url)


def same_server(a: str, b: str) -> bool:
    """Whether two URLs name one server: case, a default port and credentials do not count."""

    def parts(url: str) -> tuple:
        try:
            u = urlsplit(url)
            port = u.port or {"http": 80, "https": 443}.get(u.scheme)
        except ValueError:
            return (url,)
        return u.scheme, u.hostname, port, u.path.rstrip("/")

    return parts(a) == parts(b)


def get_base_url() -> str:
    """Get API base URL from env var or config file."""
    env_val = _clean_url(_env(ENV_BASE_URL))
    if env_val:
        return env_val
    return _read_config_file().get("base_url", DEFAULT_BASE_URL)


def login_base_url(flag: str | None) -> str:
    """The server for a login: ``--base-url``, else the environment variable, else the default.

    A server from ``config set base_url`` counts too while no key is saved: the
    user chose it for this login. "" when the flag is given but names no server.

    Never the server of an earlier login. It belongs to the earlier key, and a
    new key must not go there without notice.
    """
    if flag is not None:
        return _clean_url(flag)
    data = _read_config_file()
    chosen = "" if data.get("api_key") else _clean_url(str(data.get("base_url") or ""))
    return _clean_url(_env(ENV_BASE_URL)) or chosen or DEFAULT_BASE_URL


def base_url_env_vars() -> list[str]:
    """Names of the environment variables that set the server, in precedence order."""
    return [name for name in (ENV_BASE_URL, *_DEPRECATED_ENV_ALIASES[ENV_BASE_URL]) if os.environ.get(name)]


def saved_server() -> str | None:
    """The server that the saved login uses, or ``None`` when no login is saved."""
    data = _read_config_file()
    return (_clean_url(str(data.get("base_url") or "")) or DEFAULT_BASE_URL) if data.get("api_key") else None


def forget_scope() -> bool:
    """Remove the saved database and collections. Returns whether there were any."""
    data = _read_config_file()
    kept = {k: v for k, v in data.items() if k not in _SCOPE_KEYS}
    if kept == data:
        return False
    _write_config_file(kept)
    return True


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
        data["base_url"] = base_url.rstrip("/")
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
    api_key = get_api_key()
    db_env_var = database_env_var()
    acl = get_acl()
    db_in_file = bool(file_cfg.get("database") or file_cfg.get("tenant_id"))
    return {
        "api_key": api_key,
        "tenant_id": get_database(),
        "sub_tenant_id": get_collection(),
        "acl": acl,
        "base_url": get_base_url(),
        "config_file": str(CONFIG_FILE),
        "api_key_source": "env" if _env_api_key() else ("file" if api_key else "none"),
        "tenant_id_source": "env" if db_env_var else ("file" if db_in_file else "none"),
        # Like `tenant_id_source`, but names the variable, e.g. "env: HYDRADB_DATABASE".
        "database_source": f"env: {db_env_var}" if db_env_var else ("file" if db_in_file else "none"),
        "acl_source": "none" if acl is None else "env",
    }
