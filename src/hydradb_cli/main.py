"""HydraDB CLI — Agent-friendly command line interface for HydraDB.

The context layer for AI. Query context, ingest knowledge and memories, and
inspect stored data from the terminal.

Usage:
    hydradb <command> [options]

Canonical commands:
    query      Retrieve knowledge or memories
    ingest     Store memories or knowledge (text or files)
    update     Change who can see an item, or its metadata
    list       List ingested sources and memories
    inspect    Fetch a source's content
    delete     Delete memories or knowledge sources
    relations  Explore knowledge-graph relations
    verify     Check per-source ingestion status
    database   Manage databases
    graph      Run Cypher against graph collections you own (BYOG)
    connectors Sync external sources (Slack, GitHub, Notion, …)
    doctor     Check config and API reachability
    login / logout / config   Authentication and configuration
    telemetry  Turn usage telemetry off or on

Every legacy command (tenant, memories, knowledge, recall, fetch, whoami)
remains available as a deprecated alias.
"""

from typing import Any

import typer
from typer.core import TyperGroup

from hydradb_cli import __version__, telemetry
from hydradb_cli.commands import (
    auth,
    canonical,
    config_cmd,
    connectors,
    fetch,
    graph,
    knowledge,
    memories,
    recall,
    telemetry_cmd,
    tenant,
)
from hydradb_cli.output import CommandFailed, console, set_output_format

_OUTPUT_FLAGS = ("-o", "--output")
_OUTPUT_VALUES = ("human", "json")


# Typer vendors Click from 0.26 on and depends on it before that, so the
# command tree is read by duck typing instead of importing either.


def _takes_value(command: Any, ctx: Any, token: str) -> bool:
    """True when ``token`` is an option of ``command`` that reads the next argument as its value."""
    for param in command.get_params(ctx):
        if getattr(param, "param_type_name", "") == "option" and token in (*param.opts, *param.secondary_opts):
            return not param.is_flag and not param.count
    return False


def hoist_output_flag(args: list[str], root: Any, ctx: Any) -> list[str]:
    """Move ``-o/--output <human|json>`` from anywhere in ``args`` to the front.

    ``--output`` is a root option, so Click only reads it before the command
    name, and ``hydradb list -o json`` failed with "No such option: -o".
    gh, kubectl and aws take global flags anywhere, and agents write them that
    way first.

    The walk follows the command tree the way Click will parse it, so a token
    that is the VALUE of another option (``--text -ojson``, ``--title -o``) is
    never taken. Nothing after ``--`` is touched, and only a flag with a valid
    format is moved.
    """
    hoisted: list[str] = []
    rest: list[str] = []
    command = root
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            rest.extend(args[i:])
            break
        if arg in _OUTPUT_FLAGS and i + 1 < len(args) and args[i + 1] in _OUTPUT_VALUES:
            hoisted += [arg, args[i + 1]]
            i += 2
            continue
        if any(arg == f"{flag}{sep}{v}" for flag, sep in (("--output", "="), ("-o", "")) for v in _OUTPUT_VALUES):
            hoisted.append(arg)
            i += 1
            continue
        rest.append(arg)
        if arg.startswith("-") and "=" not in arg and _takes_value(command, ctx, arg) and i + 1 < len(args):
            rest.append(args[i + 1])  # this option's value, whatever it looks like
            i += 2
            continue
        if not arg.startswith("-") and hasattr(command, "get_command"):
            sub = command.get_command(ctx, arg)
            if sub is not None:
                command = sub
        i += 1
    return hoisted + rest


def command_path(args: list[str], root: Any, ctx: Any) -> list[str]:
    """The registered command names that ``args`` select, e.g. ``["database", "create"]``.

    Only names from the command tree, never an argument or option value, so
    telemetry can say which command failed without saying what it was given.
    """
    path: list[str] = []
    command = root
    tokens = iter(args)
    for arg in tokens:
        if arg == "--":
            break
        if arg.startswith("-"):
            if "=" not in arg and _takes_value(command, ctx, arg):
                next(tokens, None)
            continue
        sub = command.get_command(ctx, arg) if hasattr(command, "get_command") else None
        if sub is None:
            break
        path.append(arg)
        command = sub
    return path


def _is_help_exit(exc: Exception) -> bool:
    """True for the exit a command's ``--help`` raises: ``Exit`` with code 0.

    A command that runs returns normally, or fails with a nonzero code; only
    an eager option (``--help``, ``--version``) ends a run with ``Exit(0)``.
    """
    return isinstance(exc, typer.Exit) and getattr(exc, "exit_code", None) == 0


def _failure_class(exc: Exception) -> dict[str, Any] | None:
    """Telemetry's account of why a command stopped, or ``None`` when it did not fail.

    ``print_error`` names its class. A Click usage error carries ``exit_code``
    and ``show``. A plain ``typer.Exit`` is a chosen exit code (``verify``
    returns 3 for "not ready"), and ``typer.Abort`` is the user cancelling.
    """
    if isinstance(exc, CommandFailed):
        return {"error_class": exc.error_class, "http_status": exc.http_status}
    if isinstance(exc, (typer.Exit, typer.Abort)):
        return None
    if hasattr(exc, "exit_code") and hasattr(exc, "show"):
        return {"error_class": "usage_error"}
    return {"error_class": "unhandled_exception", "exception_type": type(exc).__name__}


class _OutputAnywhereGroup(TyperGroup):
    """The root group: accepts ``-o/--output`` after the subcommand, and reports telemetry."""

    def parse_args(self, ctx, args):  # type: ignore[no-untyped-def]
        args = hoist_output_flag(list(args), self, ctx)
        if not ctx.resilient_parsing:  # shell completion runs no command
            ctx.meta["hydradb.command"] = command_path(args, self, ctx)
            telemetry.on_start(ctx.meta["hydradb.command"])
        try:
            return super().parse_args(ctx, args)
        except Exception:  # --version, the root --help and root usage errors exit here, before invoke
            telemetry.finish(informational=True)
            raise

    def invoke(self, ctx):  # type: ignore[no-untyped-def]
        informational = False
        try:
            return super().invoke(ctx)
        except Exception as exc:
            # A clean exit raised before the command body ran: a command's --help.
            informational = _is_help_exit(exc)
            failure = _failure_class(exc)
            if failure is not None:
                telemetry.command_failed(ctx.meta.get("hydradb.command", []), **failure)
            raise
        finally:
            telemetry.finish(informational=informational)


app = typer.Typer(
    cls=_OutputAnywhereGroup,
    name="hydradb",
    help=(
        "[bold cyan]///[/bold cyan] HydraDB CLI\n\n"
        "The context layer for AI — query context, ingest knowledge and memories, "
        "and inspect stored data from the terminal."
    ),
    no_args_is_help=True,
    rich_markup_mode="rich",
)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"[bold cyan]///[/bold cyan] [bold]hydradb-cli[/bold] {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    output: str = typer.Option(
        "human",
        "--output",
        "-o",
        help="Output format: 'human' (default) or 'json'.",
        envvar="HYDRADB_OUTPUT",
    ),
    version: bool | None = typer.Option(
        None,
        "--version",
        "-v",
        callback=_version_callback,
        is_eager=True,
        help="Show version and exit.",
    ),
) -> None:
    """[bold cyan]///[/bold cyan] HydraDB CLI — The context layer for AI, from the terminal."""
    if output not in ("human", "json"):
        typer.echo(f"Error: --output must be 'human' or 'json', got '{output}'", err=True)
        raise typer.Exit(code=1)
    set_output_format(output)


# ── Canonical commands ───────────────────────────────────────────────────────
app.command(name="query", help="Retrieve knowledge or memories.")(canonical.query)
app.command(
    name="ingest",
    help=(
        "Store memories or knowledge (text or files). "
        "--text, --title, --source-id, --user-name, --markdown and --no-infer cannot be used with file arguments."
    ),
)(canonical.ingest)
app.command(name="update", help="Change who can see an item, or merge into its metadata.")(canonical.update)
app.command(name="list", help="List ingested sources and memories.")(canonical.list_items)
app.command(name="inspect", help="Fetch a source's content by ID.")(canonical.inspect)
app.command(name="delete", help="Delete memories or knowledge sources.")(canonical.delete)
app.command(name="relations", help="Explore knowledge-graph relations.")(canonical.relations)
app.command(name="subgraph", help="Everything connected to one item: thread, replies, hierarchy, links.")(
    canonical.subgraph
)
app.command(name="feedback", help="Report whether a query's results were useful.")(canonical.feedback)
app.command(name="verify", help="Check per-source ingestion status.")(canonical.verify)
app.command(name="doctor", help="Check config and API reachability.")(canonical.doctor)
app.add_typer(canonical.database_app, name="database", help="[bold]Database[/bold] management.")

# ── Graph (BYOG) ─────────────────────────────────────────────────────────────
# HydraDB's graph database offering: full Cypher over graph collections you own
# end to end. A separate store from the memory/knowledge corpora above — nothing
# crosses between them.
app.add_typer(graph.app, name="graph", help="[bold]Graph[/bold] (Cypher) queries and collections.")

# ── Connectors ───────────────────────────────────────────────────────────────
# Managed integrations that sync external sources (Slack, GitHub, Notion, Jira,
# Google Drive, …) into a database. Lifecycle: create -> discover -> configure
# -> sync; once synced, the data is reachable through the ordinary `query`.
app.add_typer(connectors.app, name="connectors", help="[bold]Connectors[/bold] — sync external sources.")

# ── Auth + config ────────────────────────────────────────────────────────────
app.command(name="login", help="Authenticate with HydraDB and save credentials.")(auth.login)
app.command(name="logout", help="Remove stored credentials.")(auth.logout)
app.command(name="whoami", help="[dim](deprecated)[/dim] Show auth status — use 'hydradb doctor'.")(auth.whoami)
app.add_typer(config_cmd.app, name="config", help="CLI [bold]configuration[/bold].")
app.add_typer(telemetry_cmd.app, name="telemetry", help="Usage [bold]telemetry[/bold]: status, disable, enable.")

# ── Deprecated command aliases (kept working; each emits a stderr warning) ────
app.add_typer(tenant.app, name="tenant", help="[dim](deprecated)[/dim] use 'hydradb database'.")
app.add_typer(memories.app, name="memories", help="[dim](deprecated)[/dim] use 'hydradb ingest/list/delete'.")
app.add_typer(knowledge.app, name="knowledge", help="[dim](deprecated)[/dim] use 'hydradb ingest/verify/delete'.")
app.add_typer(recall.app, name="recall", help="[dim](deprecated)[/dim] use 'hydradb query'.")
app.add_typer(fetch.app, name="fetch", help="[dim](deprecated)[/dim] use 'hydradb inspect/list/relations'.")


if __name__ == "__main__":
    app()
