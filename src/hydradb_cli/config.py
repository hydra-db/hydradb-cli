"""Configuration management for HydraDB CLI.

Handles API key storage, database/collection defaults, and base URL.
Config is stored in ``~/.hydradb/config.json``. Environment variables override
file-based config.

Environment variables use the canonical ``HYDRADB_`` prefix (CONTRACT §1). The
older ``HYDRA_DB_*`` / ``HYDRA_OPENCLAW_*`` names are still honoured as
deprecated aliases, each emitting exactly one stderr warning per process naming
its canonical replacement. The canonical name wins when both are set.
"""

import ipaddress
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

# Escape hatch for a base URL that is not https (see `validate_base_url`). Only
# the environment can set it, never the config file: it is a decision about the
# host in front of you right now, not a setting to leave behind on disk for
# every later command to inherit.
ENV_ALLOW_INSECURE_HTTP = "HYDRADB_ALLOW_INSECURE_HTTP"
_INSECURE_HTTP_TRUTHY = frozenset({"1", "true", "yes", "on"})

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
_warned_insecure_http = False


def _warn_env_alias(alias: str, canonical: str) -> None:
    if alias in _warned_env_aliases:
        return
    _warned_env_aliases.add(alias)
    print(  # noqa: T201 - deliberate one-line stderr deprecation notice
        f"warning: environment variable {alias} is deprecated; use {canonical} instead.",
        file=sys.stderr,
    )


def _env_with_name(canonical: str) -> tuple[str, str] | None:
    """Resolve an env var to ``(name it came from, value)``, or ``None``.

    The name matters as much as the value: an error about what the variable
    holds has to say *which* variable to fix, and a deprecated alias resolves to
    the alias, not to the canonical name it stands in for.
    """
    value = os.environ.get(canonical)
    if value:
        return canonical, value
    for alias in _DEPRECATED_ENV_ALIASES.get(canonical, []):
        alias_value = os.environ.get(alias)
        if alias_value:
            _warn_env_alias(alias, canonical)
            return alias, alias_value
    return None


def _env(canonical: str) -> str | None:
    """Resolve an env var by its canonical name, falling back to deprecated
    aliases (with a one-time warning). Canonical wins if both are set."""
    resolved = _env_with_name(canonical)
    return resolved[1] if resolved else None


def _ensure_config_dir() -> None:
    """Create ``~/.hydradb`` private to the user.

    The API key lives in this directory, so it is created 0700: a 0755
    directory lets anyone on the machine list it, and the file inside is only
    0600. The mode is applied at creation only — an existing directory may
    predate this CLI or be a path the user chose, and changing the permissions
    of a directory we did not create is not ours to do. On Windows the mode is
    ignored, which is the platform's own model for per-user directories.
    """
    if CONFIG_DIR.is_dir():
        return
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)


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
        # encoding="utf-8" because _write_config_file writes UTF-8: the default
        # (the machine's locale, e.g. cp1252 on Windows) would mangle a non-ASCII
        # value the CLI itself saved, or refuse it as undecodable.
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


# ── Base URL validation ──────────────────────────────────────────────────────
#
# Every request carries the API key in an Authorization header, so the base URL
# decides who receives the credential: a plain http:// host on the path reads it
# in cleartext, and a value httpx misreads can send it somewhere unintended.
# https is therefore required, with two exceptions: a loopback host, where the
# request never leaves the machine, and an explicit HYDRADB_ALLOW_INSECURE_HTTP
# for a host the user is looking at. Validation happens wherever a base URL is
# produced — the env var, the config file, `save_config`, and the flags that
# feed it — so no path can hand the key to a host the user did not choose.

_BASE_URL_FIX = "Use the API's origin, e.g. https://api.hydradb.com."


def _is_loopback_host(host: str) -> bool:
    """Whether ``host`` names this machine: localhost, 127.0.0.0/8 or ::1."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _insecure_http_allowed() -> bool:
    return os.environ.get(ENV_ALLOW_INSECURE_HTTP, "").strip().lower() in _INSECURE_HTTP_TRUTHY


def _display_origin(url: str) -> str:
    """``scheme://host[:port]`` from ``url``: the origin, and nothing after it.

    Only ever called with a value that has already passed :func:`validate_base_url`,
    so the scheme, host and port are known to be present and readable. Everything
    past the authority is dropped deliberately: a base URL can carry a credential
    in its path or its query, and this string is written to stderr, which ``-o json``
    output and CI logs both capture.
    """
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"  # an IPv6 literal is bracketed inside an authority
    port = parsed.port
    return f"{parsed.scheme}://{host}:{port}" if port is not None else f"{parsed.scheme}://{host}"


def _warn_insecure_http(url: str) -> None:
    """Warn once per process that the override is in force, naming only the origin."""
    global _warned_insecure_http
    if _warned_insecure_http:
        return
    _warned_insecure_http = True
    print(  # noqa: T201 - deliberate one-line stderr warning
        f"warning: {ENV_ALLOW_INSECURE_HTTP} is set, so requests to {_display_origin(url)} go over http:// "
        "and your API key is sent in cleartext.",
        file=sys.stderr,
    )


def is_insecure_base_url(url: str) -> bool:
    """Whether requests to ``url`` leave this machine without TLS.

    True for the escaped http override, so `doctor`, `config show` and `whoami`
    can flag a setting that would otherwise look ordinary. Loopback http is not
    insecure: the request never reaches the network.
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return True
    return parsed.scheme == "http" and not _is_loopback_host(parsed.hostname or "")


def _base_url_error(source: str, problem: str, fix: str) -> NoReturn:
    print_error(f"Invalid base URL from {source}: it {problem}. {fix}")
    raise AssertionError("print_error exits")  # pragma: no cover - print_error always raises


def validate_base_url(url: str, source: str = "the base URL setting") -> str:
    """Return ``url`` with any trailing slash removed, or exit naming ``source``.

    ``source`` is what produced the value — an environment variable, the config
    file, or a flag — because the fix differs for each: an env var is exported
    again or unset, the file is edited or set with ``config set``, and a flag is
    retyped. The message names it, states what is wrong, and says what to do.

    The rejected value is never quoted back. It is written to stderr, and stderr
    is what ``-o json`` output and CI logs capture, so echoing a base URL like
    ``https://user:SECRET@api.hydradb.com`` would put a live credential into every
    log the error touches — the exact disclosure this check exists to prevent.
    Only the host of a URL that already parsed may be named.
    """
    if not isinstance(url, str):
        _base_url_error(source, f"is not text but {type(url).__name__}", _BASE_URL_FIX)
    raw = url.strip()
    if not raw:
        _base_url_error(source, "is empty", _BASE_URL_FIX)
    if any(char.isspace() for char in raw):
        _base_url_error(source, "contains whitespace", "Remove the whitespace.")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        # The exception is not interpolated: for a netloc that changes under NFKC
        # normalization (a fullwidth '#', say) its message quotes the netloc, and
        # the netloc is exactly where any user:pass@ credential would sit.
        _base_url_error(source, "is not a URL", _BASE_URL_FIX)
    if not parsed.scheme or not parsed.hostname:
        _base_url_error(source, "is not an absolute URL with a scheme and host", _BASE_URL_FIX)
    if parsed.scheme not in ("http", "https"):
        _base_url_error(
            source,
            f"uses the scheme '{parsed.scheme}'",
            f"Use https:// instead of {parsed.scheme}://.",
        )
    if "@" in parsed.netloc:
        _base_url_error(
            source,
            "embeds credentials before the host",
            "Remove the user:pass@ part; the API key travels as a bearer token, not in the URL.",
        )
    try:
        # urlsplit defers the port: ':abc' and ':99999' parse without complaint and
        # only fail when the value is read. Assigning to '_' rather than leaving a
        # bare expression, which ruff reads as a statement with no effect.
        _ = parsed.port
    except ValueError:
        _base_url_error(source, "has an invalid port", "Use a numeric port between 0 and 65535.")
    if "?" in raw or "#" in raw:
        # Tested against the raw string, not parsed.query/parsed.fragment: a bare
        # 'https://host/?' or 'https://host#' parses to an empty query and fragment,
        # so it slips through and is then taken for an origin the client appends
        # its API path to — hiding that path behind the query.
        _base_url_error(
            source,
            "includes a query string or fragment",
            "Use the bare origin with no '?' or '#'.",
        )
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        if not _insecure_http_allowed():
            _base_url_error(
                source,
                "uses http://, which sends your API key in cleartext",
                f"Use https://, or set {ENV_ALLOW_INSECURE_HTTP}=1 to override this check.",
            )
        _warn_insecure_http(raw)
    return raw.rstrip("/")


def get_base_url() -> str:
    """Get the API base URL from env var or config file, validated.

    Both sources are checked here, not only where they are written: the env var
    is set outside the CLI entirely, and a config file can be edited by hand or
    written by an older version. An http:// value fails the command with the
    name of the variable or the file to fix.
    """
    resolved = _env_with_name(ENV_BASE_URL)
    if resolved:
        name, value = resolved
        return validate_base_url(value, source=f"the environment variable {name}")
    raw = _read_config_file().get("base_url")
    if raw is None:
        return DEFAULT_BASE_URL
    return validate_base_url(raw, source=f"the config file {CONFIG_FILE}")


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
        # Checked here as well as at the call sites: this is the one place that
        # writes the setting, so no future caller can store a URL that every
        # later command would refuse — or worse, that an older CLI would use.
        data["base_url"] = validate_base_url(base_url, source=f"the value for 'base_url' written to {CONFIG_FILE}")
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
    base_url = get_base_url()
    return {
        "api_key": get_api_key(),
        "tenant_id": get_database(),
        "sub_tenant_id": get_collection(),
        "acl": acl,
        "base_url": base_url,
        # True only for the escaped http override, so `doctor`, `config show`
        # and `whoami` can flag a URL the API key travels to in cleartext.
        "base_url_insecure": is_insecure_base_url(base_url),
        "config_file": str(CONFIG_FILE),
        "api_key_source": "env" if _env(ENV_API_KEY) else ("file" if file_cfg.get("api_key") else "none"),
        "tenant_id_source": "env" if db_env_var else ("file" if db_in_file else "none"),
        # Like `tenant_id_source`, but names the variable, e.g. "env: HYDRADB_DATABASE".
        "database_source": f"env: {db_env_var}" if db_env_var else ("file" if db_in_file else "none"),
        "acl_source": "none" if acl is None else "env",
    }
