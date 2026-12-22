"""Output formatting for HydraDB CLI.

Supports two modes:
- human: Rich-formatted tables, panels, and styled text (default)
- json: Raw JSON for agent/script consumption
"""

import json
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

import typer
from rich.console import Console, RenderableType
from rich.markup import escape
from rich.table import Table
from rich.theme import Theme

_THEME = Theme(
    {
        "hydra.brand": "bold cyan",
        "hydra.success": "green",
        "hydra.error": "bold red",
        "hydra.warning": "yellow",
        "hydra.dim": "dim",
        "hydra.key": "cyan",
        "hydra.value": "white",
        "hydra.accent": "bold cyan",
    }
)

console = Console(theme=_THEME, highlight=False)
err_console = Console(stderr=True, theme=_THEME, highlight=False)

_output_format: str = "human"

BRAND = "[bold cyan]///[/bold cyan]"


_warned_deprecations: set[str] = set()


# Each API key this process uses, in every form an error text can quote it.
_hidden: set[str] = set()


def hide_secret(secret: str) -> None:
    """Remove ``secret`` from the error text printed after this call.

    The forms are the raw value and its ``repr``, bytes ``repr`` and JSON
    escapes. A value under 8 characters is skipped: it is not a real key, and
    it would match ordinary words.
    """
    if len(secret) >= 8:
        _hidden.update((secret, repr(secret)[1:-1], repr(secret.encode())[2:-1], json.dumps(secret)[1:-1]))


def redact(text: str) -> str:
    """``text`` with every hidden secret replaced by ``***``."""
    for secret in _hidden:
        text = text.replace(secret, "***")
    return text


# Response fields that quote the request, so a server can put the API key in them.
_ERROR_FIELDS = ("error", "error_message", "request_id")


def redact_errors(data: Any, inside: bool = False) -> Any:
    """``data`` with the hidden secrets removed from its error fields.

    A successful response can hold errors too, for example one for each item of
    an ingest. The other fields are the user's own content and stay as they are.
    """
    if isinstance(data, str):
        return redact(data) if inside else data
    if isinstance(data, list):
        return [redact_errors(item, inside) for item in data]
    if isinstance(data, dict):
        return {key: redact_errors(value, inside or key in _ERROR_FIELDS) for key, value in data.items()}
    return data


def set_output_format(fmt: str) -> None:
    global _output_format
    _output_format = fmt


def warn_deprecated(old: str, new: str) -> None:
    """Emit exactly one stderr warning naming the canonical replacement.

    Always goes to stderr (never stdout) so ``--output json`` stays clean, and
    is emitted at most once per process for a given (old, new) pair.
    """
    key = f"{old}=>{new}"
    if key in _warned_deprecations:
        return
    _warned_deprecations.add(key)
    err_console.print(f"[hydra.warning]warning:[/hydra.warning] '{old}' is deprecated; use '{new}' instead.")


def get_output_format() -> str:
    return _output_format


@contextmanager
def spinner(message: str):
    """Show a dots spinner during an operation. No-op in JSON mode or non-TTY."""
    if _output_format == "json" or not console.is_terminal:
        yield
    else:
        with console.status(f"[dim]{escape(message)}[/dim]", spinner="dots"):
            yield


def print_json(data: Any) -> None:
    """Print data as formatted JSON to stdout."""
    typer.echo(json.dumps(redact_errors(data), indent=2, default=str))


def print_success(message: str) -> None:
    """Print a success message with a checkmark in human mode."""
    if _output_format != "json":
        console.print(f"  [hydra.success]\u2713[/hydra.success] {escape(message)}")


def print_warning(message: str) -> None:
    """Print a warning message in human mode."""
    if _output_format != "json":
        console.print(f"  [hydra.warning]![/hydra.warning] {escape(message)}")


class CommandFailed(typer.Exit):
    """The exit :func:`print_error` raises, with a bounded class of the failure for telemetry."""

    def __init__(self, code: int, error_class: str, http_status: int | None = None):
        super().__init__(code=code)
        self.error_class = error_class
        self.http_status = http_status


def print_error(
    message: str,
    exit_code: int = 1,
    request_id: str | None = None,
    *,
    error_class: str = "command_error",
    http_status: int | None = None,
) -> None:
    """Print an error message to stderr and exit.

    In json mode the error is a JSON object, still on stderr, so stdout only
    ever carries a result and ``hydradb -o json ... | jq`` never parses an error.
    ``request_id`` is the API's id for the failed request: it is added as a
    ``request_id`` key in json mode and as a ``request id: ...`` line under the
    message in human mode, so the user has something to quote to support.
    The API key is removed from ``message``: a server or the HTTP client can quote it.
    """
    message = redact(message)
    request_id = redact(request_id) if request_id else None
    if _output_format == "json":
        payload: dict[str, Any] = {"success": False, "error": message}
        if request_id:
            payload["request_id"] = request_id
        typer.echo(json.dumps(payload), err=True)
    else:
        err_console.print(f"  [hydra.error]\u2717 Error:[/hydra.error] {escape(message)}")
        if request_id:
            # Own line, never wrapped, so the id copies whole.
            err_console.print(f"    [dim]request id: {escape(request_id)}[/dim]", soft_wrap=True)
    raise CommandFailed(exit_code, error_class, http_status)


def print_result(
    data: Any,
    human_formatter: Callable[[Any], str | RenderableType] | None = None,
) -> None:
    """Print API result — JSON in json mode, formatted in human mode.

    The human_formatter may return a plain string or any Rich renderable
    (Panel, Table, Text, Group, etc.).
    """
    if _output_format == "json":
        print_json(data)
    elif human_formatter:
        console.print(human_formatter(redact_errors(data)))
    else:
        print_json(data)


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    """Print a Rich table in human mode, or JSON array in json mode."""
    if _output_format == "json":
        items = [dict(zip(headers, row, strict=True)) for row in rows]
        print_json(items)
        return

    if not rows:
        console.print("  [dim]No results.[/dim]")
        return

    table = Table(
        show_header=True,
        header_style="bold cyan",
        border_style="dim",
        pad_edge=True,
        expand=False,
    )
    for h in headers:
        table.add_column(escape(str(h)))
    for row in rows:
        table.add_row(*[escape(str(c)) for c in row])
    console.print(table)


def make_table(
    *columns: str,
    rows: list[list[str]],
    title: str | None = None,
    border_style: str = "dim",
    keep_whole: tuple[str, ...] = (),
) -> Table:
    """Build a Rich Table without printing it — callers compose into panels etc.

    Cells, column headers, and the title are escaped, never parsed as markup. Every row this builds is API
    data — ids, titles, provider names, Cypher results — and a title like
    "[draft] Q3 plan" would otherwise be read as a style tag and vanish from
    the output. Callers that want styled text use a Panel or a plain string;
    `make_kv_table` deliberately keeps markup, and its callers rely on it.

    Columns named in ``keep_whole`` are never wrapped or cut: an id the user has
    to copy into another command is useless with a "…" in it. On a narrow
    terminal the other columns wrap instead.
    """
    table = Table(
        show_header=True,
        header_style="bold cyan",
        border_style=border_style,
        pad_edge=True,
        expand=False,
        title=escape(title) if title is not None else None,
        title_style="bold",
    )
    for i, col in enumerate(columns):
        if col in keep_whole:
            width = max([len(col), *(len(str(row[i])) for row in rows)])
            table.add_column(escape(col), no_wrap=True, min_width=width)
        else:
            table.add_column(escape(col))
    for row in rows:
        table.add_row(*[escape(str(c)) for c in row])
    return table


def make_kv_table(pairs: list[tuple[str, str]], title: str | None = None) -> Table:
    """Build a two-column key-value table."""
    table = Table(
        show_header=False,
        border_style="dim",
        pad_edge=True,
        expand=False,
        title=escape(title) if title is not None else None,
        title_style="bold",
    )
    table.add_column("Key", style="cyan", no_wrap=True)
    table.add_column("Value")
    for k, v in pairs:
        table.add_row(k, v)
    return table
