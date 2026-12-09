"""Telemetry commands: status, disable, enable."""

import typer
from rich.markup import escape

from hydradb_cli import telemetry
from hydradb_cli.output import print_error, print_result

app = typer.Typer(help="Usage telemetry: what it sends, and turning it off or on.")


def _describe(status: dict) -> str:
    if status["enabled"]:
        line = "[green]✓[/green] Telemetry is on."
    else:
        line = f"[yellow]![/yellow] Telemetry is off: {escape(status['reason'])}."
    notice = "\n".join(f"  {part}" for part in escape(telemetry.NOTICE).splitlines())
    return f"{line}\n[dim]{notice}[/dim]"


def _save(enabled: bool) -> None:
    try:
        telemetry.set_enabled(enabled)
    except OSError as e:
        print_error(f"Could not save the telemetry setting: {e.strerror or e}", error_class="config_invalid")
    print_result(telemetry.status(), _describe)


@app.command()
def status() -> None:
    """Show whether telemetry is on, and why not when it is off.

    Examples:

        hydradb telemetry status

        hydradb telemetry status --output json
    """
    print_result(telemetry.status(), _describe)


@app.command()
def disable() -> None:
    """Stop sending usage events from this machine. Saved as ~/.hydradb/telemetry-disabled."""
    _save(False)


@app.command()
def enable() -> None:
    """Send usage events again. DO_NOT_TRACK=1 and HYDRADB_TELEMETRY=0 still turn them off."""
    _save(True)
