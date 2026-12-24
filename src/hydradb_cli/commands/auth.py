"""Authentication commands: login, logout, whoami."""

import os
import sys

import typer
from rich.markup import escape
from rich.panel import Panel

from hydradb_cli import telemetry
from hydradb_cli.config import (
    api_key_env_var,
    base_url_env_vars,
    clean_api_key,
    clear_config,
    database_env_vars,
    forget_scope,
    get_base_url,
    get_full_config,
    login_base_url,
    same_server,
    save_config,
    saved_server,
    shown_url,
)
from hydradb_cli.hydra import HydraDBClientError
from hydradb_cli.output import (
    console,
    get_output_format,
    make_kv_table,
    print_error,
    print_json,
    print_result,
    spinner,
    warn_deprecated,
)
from hydradb_cli.utils.common import build_wrapper, format_acl, mask_api_key, resolve_scope_flags


def login(
    api_key: str | None = typer.Option(None, "--api-key", help="Your HydraDB API key (Bearer token)."),
    database: str | None = typer.Option(None, "--database", "-d", help="Default database to use for all commands."),
    collection: str | None = typer.Option(None, "--collection", help="Default collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help="API base URL for this key. Without it, login uses HYDRADB_BASE_URL or https://api.hydradb.com, "
        "not the server of an earlier login.",
    ),
) -> None:
    """Authenticate with HydraDB and save credentials locally.

    Your API key is stored in ~/.hydradb/config.json with restricted permissions.

    For interactive use, omit --api-key and you will be prompted.
    For agents/scripts, always pass --api-key explicitly.
    """
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    if api_key is None:
        if sys.stdin.isatty():
            api_key = typer.prompt("Enter your HydraDB API key", hide_input=True)
        else:
            print_error("No API key provided. Use --api-key or run interactively.")

    api_key = clean_api_key(api_key or "", "the command line or prompt")
    if not api_key:
        print_error("API key cannot be empty.")
    # The key is checked against, and saved with, this one server.
    server = login_base_url(base_url)
    if not server:
        # An unset shell variable. Do not send the key to a server the user did not choose.
        print_error("--base-url cannot be empty.")
    base_url_warning: str | None = None
    previous = saved_server()
    server_changed = previous is not None and not same_server(previous, server)
    if base_url is None and server_changed:
        base_url_warning = (
            f"The earlier login used {shown_url(previous)}. This login uses {shown_url(server)}. "
            f"To use {shown_url(previous)}, run 'hydradb login' again with --base-url {shown_url(previous)}."
        )

    validation_warning: str | None = None
    # How the key was checked, for telemetry: skipped (no --database), valid,
    # forbidden, http_error or unreachable. Never the key or the database.
    validation = "skipped"
    # A new key may belong to another workspace; the validation answer names it again.
    telemetry.forget_account()

    if tid:
        wrapper = build_wrapper(api_key=api_key, base_url=server, database=tid)
        with spinner("Validating credentials..."):
            try:
                wrapper.databases.readiness(database=tid)
                validation = "valid"
            except HydraDBClientError as e:
                if e.status_code == 401:
                    print_error(
                        " ".join(
                            filter(
                                None,
                                (f"Invalid API key. Authentication failed at {shown_url(server)}.", base_url_warning),
                            )
                        ),
                        request_id=e.request_id,
                        error_class="api_error",
                        http_status=401,
                    )
                elif e.status_code == 403:
                    validation = "forbidden"
                    validation_warning = (
                        "API key was rejected by the server (HTTP 403). "
                        "It may be invalid or lack permission for this database. "
                        "Credentials saved — verify with 'hydradb database monitor'."
                    )
                elif e.status_code != 0:
                    validation = "http_error"
                    validation_warning = (
                        f"Could not validate against database '{tid}' "
                        f"(HTTP {e.status_code}). Credentials saved — verify with 'hydradb doctor'."
                    )
                else:
                    validation = "unreachable"
                    validation_warning = (
                        "Could not reach the API to validate credentials. "
                        "Credentials saved — verify with 'hydradb doctor'."
                    )
            except Exception:
                validation = "unreachable"
                validation_warning = (
                    "Could not reach the API to validate credentials. Credentials saved — verify with 'hydradb doctor'."
                )

    # The saved database and collection are on the earlier server. Another server
    # can have the same names, and a write must not go there by accident.
    scope_warning: str | None = None
    if server_changed and forget_scope() and not (tid and stid):
        scope_warning = (
            "The server changed, so the saved database and collection of the earlier login were removed. "
            "Set them with --database and --collection."
        )
    save_config(api_key=api_key, database=tid, collection=stid, base_url=server)
    telemetry.capture("cli_logged_in", {"validation": validation})

    # An env var beats the config file, so the database saved above is not the
    # one commands will use. Say so, or `ingest` writes to the other database.
    database_warning: str | None = None
    env_vars = database_env_vars()
    if tid and env_vars and os.environ[env_vars[0]] != tid:
        env_value = os.environ[env_vars[0]]
        # Name every variable that would still win after the first is unset:
        # with HYDRADB_DATABASE gone, HYDRA_DB_TENANT_ID takes over.
        to_unset = " and ".join(name for name in env_vars if os.environ[name] != tid)
        database_warning = (
            f"{env_vars[0]}={env_value} is set in your environment and overrides this database, "
            f"so commands will use '{env_value}'. To use '{tid}', unset {to_unset} "
            "or pass --database on each command."
        )

    # The same for the server: the key would go to the one in the environment.
    in_use = get_base_url()
    # Compared as text: the credentials in the URL count here, because commands use them.
    if in_use != server:
        base_url_warning = (
            f"The environment sets the server to {shown_url(in_use)} and overrides this login, "
            f"so commands will use {shown_url(in_use)}. "
            f"To use {shown_url(server)}, unset {' and '.join(base_url_env_vars())}."
        )

    # And for the key: commands would send the one in the environment to this server.
    api_key_warning: str | None = None
    key_var = api_key_env_var()
    if key_var and os.environ[key_var].strip() != api_key:
        api_key_warning = (
            f"{key_var} is set in your environment and overrides this login, so commands will send that key "
            f"to {shown_url(in_use)}. To use the key of this login, unset {key_var}."
        )

    warnings = [
        w for w in (base_url_warning, api_key_warning, scope_warning, database_warning, validation_warning) if w
    ]

    def fmt(r: dict):
        lines = [
            "[green]✓[/green] Logged in to HydraDB",
            "  [dim]Credentials saved to ~/.hydradb/config.json[/dim]",
        ]
        # escape(): a name such as "x[/red]" is text, not Rich markup.
        lines.append(f"  [cyan]Server:[/cyan] {escape(shown_url(server))}")
        if tid:
            lines.append(f"  [cyan]Database:[/cyan] {escape(tid)}")
        lines.extend(f"\n  [yellow]![/yellow] {escape(w)}" for w in warnings)
        return Panel(
            "\n".join(lines),
            border_style="yellow" if warnings else "green",
            padding=(0, 1),
        )

    result = {
        "success": True,
        "message": "Logged in to HydraDB. Credentials saved to ~/.hydradb/config.json",
        # `tenant_id` is part of the documented --output json contract (CONTRACT §3);
        # kept verbatim, with the canonical `database` alongside it.
        "tenant_id": tid,
        "database": tid,
        "base_url": shown_url(server),
    }
    if validation_warning:
        result["warning"] = validation_warning
    if database_warning:
        result["database_warning"] = database_warning
    if base_url_warning:
        result["base_url_warning"] = base_url_warning
    if api_key_warning:
        result["api_key_warning"] = api_key_warning
    if scope_warning:
        result["scope_warning"] = scope_warning
    print_result(result, fmt)


def logout() -> None:
    """Remove stored credentials."""
    clear_config()
    telemetry.forget_account()
    print_result(
        {"success": True, "message": "Logged out. Credentials removed."},
        lambda r: "[green]✓[/green] Logged out. Credentials removed from ~/.hydradb/config.json",
    )


def whoami() -> None:
    """[dim](deprecated)[/dim] Show authentication status — use 'hydradb doctor'."""
    warn_deprecated("whoami", "doctor")
    cfg = get_full_config()

    if get_output_format() == "json":
        safe_cfg = dict(cfg)
        if safe_cfg.get("api_key"):
            safe_cfg["api_key"] = mask_api_key(safe_cfg["api_key"])
        print_json(safe_cfg)
        return

    api_key = cfg.get("api_key")
    pairs: list[tuple[str, str]] = []

    if api_key:
        pairs.append(("API Key", f"{mask_api_key(api_key)} [dim]({cfg['api_key_source']})[/dim]"))
    else:
        pairs.append(("API Key", "[dim]Not configured[/dim]"))

    tenant_id = cfg.get("tenant_id")
    if tenant_id:
        pairs.append(("Database", f"{tenant_id} [dim]({cfg['database_source']})[/dim]"))
    else:
        pairs.append(("Database", "[dim]Not configured[/dim]"))

    sub_tenant = cfg.get("sub_tenant_id")
    if sub_tenant:
        pairs.append(("Collection", sub_tenant))

    pairs.append(("ACL", format_acl(cfg)))

    pairs.append(("Base URL", cfg["base_url"]))
    pairs.append(("Config File", cfg["config_file"]))

    table = make_kv_table(pairs)
    panel = Panel(table, title="[bold cyan]/// Identity[/bold cyan]", border_style="cyan", padding=(0, 1))
    console.print(panel)
