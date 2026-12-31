"""Shared command implementations.

Both the canonical commands (``hydradb query|ingest|list|inspect|delete|
relations|database|doctor``) and the deprecated aliases (``recall``, ``tenant``,
``memories``, ``knowledge``, ``fetch``, ``whoami``) call into these functions, so
an alias always resolves to exactly the same wrapper call as its canonical
command. Everything here talks to the hand-owned :class:`HydraDB` wrapper — never
to the SDK directly.
"""

from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from hydradb_cli.hydra import HydraDB, HydraDBClientError
from hydradb_cli.output import (
    err_console,
    get_output_format,
    make_kv_table,
    make_table,
    print_error,
    print_json,
    print_result,
    spinner,
)
from hydradb_cli.utils.common import (
    _extract_error_message,
    get_wrapper,
    handle_api_error,
    handle_network_error,
    require_tenant_id,
    resolve_acl,
    resolve_sub_tenant_id,
    validate_range,
)

VALID_MODES = {"fast", "thinking"}
VALID_OPERATORS = {"or", "and", "phrase"}
VALID_KINDS = {"knowledge", "memory"}
# Reads (`query`, `list`, `relations`) also take `all`, and it is their default:
# the docs promise both corpora when --kind is omitted, and a memory saved with
# the default `ingest` must come back from the default `query` and `list`.
READ_KINDS = VALID_KINDS | {"all"}
VALID_RATINGS = {"positive", "negative", "neutral"}
# Who is reporting. Validated locally for the same reason --rating is: the
# server rejects anything else, but only after a round trip, and a typo like
# "agnet" is worth catching before it costs one.
VALID_SOURCES = {"user", "agent"}
VALID_FETCH_MODES = {"content", "url", "both"}
# The exact status the API answers a database delete with while the cleanup
# runs in the background. Matched exactly: a substring match would read
# `not_scheduled` or `unscheduled` as scheduled.
_SCHEDULED_DELETE_STATUS = "deletion_scheduled"
# Explicit terminal deletion statuses. Together with a bare `success: true`,
# these are the only answers reported as a completed deletion; any other status
# is surfaced and exits 1.
_COMPLETED_DELETE_STATUSES = frozenset({"deleted", "dropped", "done", "completed"})

_STATUS_LABELS = {
    "queued": "queued",
    "processing": "processing",
    "indexed": "indexed",
    "completed": "indexed",
    "errored": "errored",
    "failed": "errored",
}

_STATUS_STYLES = {
    "queued": "yellow",
    "processing": "yellow",
    "indexed": "green",
    "errored": "red",
    "not found — source ID does not exist": "red",
}


def _execute(spinner_msg: str, call: Callable[[], Any]) -> Any:
    """Run a wrapper call under a spinner, translating errors to CLI exits."""
    try:
        with spinner(spinner_msg):
            return call()
    except HydraDBClientError as e:
        handle_api_error(e)
    except httpx.RequestError as e:
        handle_network_error(e)


def _read_kind(kind: str | None) -> str:
    """Validate a read's --kind; no --kind means both corpora (``all``)."""
    if kind is None:
        return "all"
    if kind not in READ_KINDS:
        print_error(f"--kind must be one of: {', '.join(sorted(READ_KINDS))}. Got '{kind}'.")
    return kind


# ── query ────────────────────────────────────────────────────────────────────


def _feedback_hint(r: dict) -> str:
    """The line that makes ``hydradb feedback`` reachable.

    Printed verbatim so it can be copied, and printed on an EMPTY result too:
    a query that found nothing is exactly the case most worth reporting, and
    it is the one where there are no chunk ids to fall back on.
    """
    request_id = r.get("request_id")
    if not request_id:
        return ""
    return f'\n[dim]request_id: {request_id}  ·  rate it: hydradb feedback {request_id} --feedback "..."[/dim]'


def _format_query_result(r: dict):
    chunks = r.get("chunks") or []
    if not chunks:
        return "[dim]No relevant results found.[/dim]" + _feedback_hint(r)

    panels: list[Any] = []
    for i, chunk in enumerate(chunks, 1):
        score = chunk.get("relevancy_score")
        score_str = f" • {score:.0%}" if score is not None else ""
        title_text = chunk.get("source_title", "")
        title_str = f" — {escape(str(title_text))}" if title_text else ""

        content = chunk.get("chunk_content", "") or ""
        preview = content[:300] + "..." if len(content) > 300 else content

        panels.append(
            Panel(
                escape(preview),
                title=f"[bold]{i}[/bold]{score_str}{title_str}",
                title_align="left",
                border_style="cyan",
                padding=(0, 1),
            )
        )

    graph = r.get("graph_context") or {}
    query_paths = graph.get("query_paths", []) if isinstance(graph, dict) else []
    if query_paths:
        panels.append(Text(f"  Graph: {len(query_paths)} entity path(s) found.", style="dim"))

    hint = _feedback_hint(r)
    if hint:
        panels.append(Text.from_markup(hint.lstrip("\n")))

    header = Text(f"  Found {len(chunks)} result(s)", style="bold")
    return Group(header, *panels)


def do_query(
    query: str,
    *,
    kind: str | None,
    operator: str | None = None,
    max_results: int = 10,
    mode: str | None = None,
    alpha: float | None = None,
    recency_bias: float | None = None,
    graph_context: bool | None = None,
    additional_context: str | None = None,
    titles: list[str] | None = None,
    acl: list[str] | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
    spinner_msg: str = "Searching...",
) -> None:
    if not query.strip():
        print_error("Query cannot be empty.")
    kind = _read_kind(kind)
    if mode and mode not in VALID_MODES:
        print_error(f"--mode must be one of: {', '.join(sorted(VALID_MODES))}. Got '{mode}'.")
    if operator and operator not in VALID_OPERATORS:
        print_error(f"--operator must be one of: {', '.join(sorted(VALID_OPERATORS))}. Got '{operator}'.")
    if alpha is not None:
        validate_range(alpha, "alpha", 0.0, 1.0)
    if recency_bias is not None:
        validate_range(recency_bias, "recency-bias", 0.0, 1.0)
    if max_results < 1 or max_results > 50:
        print_error(f"--max-results must be between 1 and 50, got {max_results}.")

    clean_titles: list[str] | None = None
    if titles:
        clean_titles = []
        seen_titles: set[str] = set()
        for value in titles:
            title = value.strip()
            if not title:
                print_error("--title cannot be empty or whitespace-only.")
            key = title.lower()
            if key not in seen_titles:
                seen_titles.add(key)
                clean_titles.append(title)
    acl = resolve_acl(acl)
    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    result = _execute(
        spinner_msg,
        lambda: wrapper.context.query(
            query=query,
            kind=kind,
            operator=operator,
            query_by="text" if operator else None,
            max_results=max_results,
            mode=mode,
            alpha=alpha,
            recency_bias=recency_bias,
            graph_context=graph_context,
            additional_context=additional_context,
            titles=clean_titles,
            acl=acl,
            database=tid,
            collection=stid,
        ),
    )
    print_result(result, _format_query_result)


# ── feedback ─────────────────────────────────────────────────────────────────


def _format_feedback_result(r: dict):
    # `recorded: false` means accepted but not durably stored. Reporting that
    # as success would tell someone their evaluation run was captured when it
    # was not.
    if r.get("recorded") is False:
        return Panel(
            "[yellow]![/yellow] Feedback accepted but NOT durably stored.\n"
            "[dim]The server answered without recording it; treat this run as uncaptured.[/dim]",
            border_style="yellow",
            padding=(0, 1),
        )

    lines = [f"[green]✓[/green] Feedback recorded for request {r.get('request_id', '(unknown)')}"]
    if r.get("feedback_id"):
        lines.append(f"[cyan]Feedback ID:[/cyan] {r['feedback_id']}")
    if r.get("created_at"):
        lines.append(f"[dim]{r['created_at']}[/dim]")
    return Panel("\n".join(lines), border_style="green", padding=(0, 1))


def do_feedback(
    request_id: str,
    *,
    feedback: str | None = None,
    rating: str | None = None,
    ground_truth_answer: str | None = None,
    ground_truth_source_ids: list[str] | None = None,
    source: str | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    if rating and rating not in VALID_RATINGS:
        print_error(f"--rating must be one of: {', '.join(sorted(VALID_RATINGS))}. Got '{rating}'.")
    if source and source not in VALID_SOURCES:
        print_error(f"--source must be one of: {', '.join(sorted(VALID_SOURCES))}. Got '{source}'.")
    if not request_id.strip():
        print_error("REQUEST_ID cannot be empty. Run 'hydradb query' and use the request id it prints.")
    # The wrapper guards this too, for anyone importing it as a library. But it
    # reports a refusal as HydraDBClientError(0, ...), and status 0 is this
    # codebase's marker for a TRANSPORT failure (errors.py uses it only for
    # connect/timeout), which `handle_api_error` renders as "Connection error:".
    # Caught here instead, the way --rating and --kind are, so a local refusal
    # reads as one rather than blaming the network.
    if not any((value or "").strip() for value in [feedback, ground_truth_answer, *(ground_truth_source_ids or [])]):
        print_error(
            "feedback needs something to record: pass --feedback, --ground-truth-answer, or --ground-truth-source-id."
        )

    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    result = _execute(
        "Recording feedback...",
        lambda: wrapper.feedback.submit(
            request_id=request_id,
            feedback=feedback,
            rating=rating,
            ground_truth_answer=ground_truth_answer,
            ground_truth_source_ids=ground_truth_source_ids,
            source=source,
            database=tid,
            collection=stid,
        ),
    )
    print_result(result, _format_feedback_result)


# ── ingest ───────────────────────────────────────────────────────────────────

# Item statuses that mean the API did not store the item. File ingest treats
# the same two as a failed row (see ``do_ingest_knowledge_files``).
_REJECTED_ITEM_STATUSES = {"failed", "errored"}


def _positive_count(value: object) -> int:
    """A failure count from a JSON body, or 0 when the field is absent or not a count."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def _item_error_text(item: dict) -> str | None:
    """The item's error when the server sent one.

    ``error: null`` and a blank string are how a queued accept says there is
    nothing wrong with the item, so those are not errors.
    """
    error = item.get("error")
    if isinstance(error, str):
        text = error.strip()
        return text or None
    if error:
        return str(error)
    return None


def _item_is_rejected(item: dict) -> bool:
    status = str(item.get("status", "")).lower()
    if status in _REJECTED_ITEM_STATUSES:
        return True
    return _item_error_text(item) is not None


def _rejected_ingest_items(result: object) -> list[dict]:
    """Items the server did not store: a failed status, or an error with no status."""
    if not isinstance(result, dict):
        return []
    results = result.get("results")
    if not isinstance(results, list):
        return []
    return [item for item in results if isinstance(item, dict) and _item_is_rejected(item)]


def _ingest_reports_failure(result: object) -> bool:
    """True when an HTTP-success body still reports a rejected memory or text item.

    The API can set ``failed_count`` without repeating every item, mark an item
    ``status: failed`` when the count is omitted, put the reason only in
    ``error``, or set ``success`` to false with neither of those. Any one of
    them means the write did not fully succeed.
    """
    if not isinstance(result, dict):
        return False
    if result.get("success") is False:
        return True
    if _positive_count(result.get("failed_count", 0)):
        return True
    return bool(_rejected_ingest_items(result))


def _reported_failed_count(result: dict) -> int:
    return max(_positive_count(result.get("failed_count", 0)), len(_rejected_ingest_items(result)))


def _non_object_label(result: object) -> str:
    if result is None:
        return "null"
    if isinstance(result, list):
        return "a list"
    if isinstance(result, str):
        return "a string"
    if isinstance(result, bool):
        return "a boolean"
    if isinstance(result, (int, float)):
        return "a number"
    return f"a {type(result).__name__}"


def _exit_if_ingest_rejected(result: object, *, kind: str) -> None:
    """Exit 1 after the result is already on stdout.

    Same contract as file ingest: JSON mode keeps the server body on stdout,
    and the reason goes to stderr, so a pipeline checking ``$?`` cannot treat
    a rejected write as a success.
    """
    if not isinstance(result, dict):
        # A list or other non-object cannot be formatted, and it is not a
        # stored write. Say so instead of raising AttributeError in human mode.
        reason = f"response was {_non_object_label(result)}, not an object"
    elif not _ingest_reports_failure(result):
        return
    else:
        reasons: list[str] = []
        for item in _rejected_ingest_items(result):
            sid = item.get("source_id") or item.get("id") or "item"
            error = _item_error_text(item)
            status = str(item.get("status") or "failed")
            reasons.append(f"{sid}: {error}" if error else f"{sid}: status={status}")
        # ``message`` is not a failure reason. A real accept body uses it for the
        # "uploaded successfully … poll indexing_status" note, including the word
        # "errored", so copying it to stderr would report a rejection as a success.
        failed_count = _positive_count(result.get("failed_count", 0))
        if failed_count > len(reasons):
            reasons.append(f"{failed_count} {kind} item(s) failed")
        if not reasons and result.get("success") is False:
            reasons.append("the server reported success: false")
        if not reasons:
            reasons.append(f"{failed_count} {kind} item(s) failed")
        reason = "; ".join(reasons)
    # soft_wrap keeps the server's reason on one line, the way request ids are
    # printed: a wrapped "upsert is / false" is not something a script can match.
    err_console.print(
        "  [hydra.error]\u2717[/hydra.error] " + escape(f"{kind} ingest failed: {reason}"),
        soft_wrap=True,
    )
    raise typer.Exit(code=1)


def _present_ingest(result: object, formatter: Callable[[dict], Panel], *, kind: str) -> None:
    """Show the body, then exit 1 when it reports a rejection or is not an object.

    Human mode never calls the formatter on a non-object: that formatter reads
    dict fields and would raise AttributeError. JSON mode still prints the body.
    """
    if isinstance(result, dict):
        print_result(result, formatter)
    elif get_output_format() == "json":
        print_json(result)
    _exit_if_ingest_rejected(result, kind=kind)


def _format_ingest_memory(r: dict, text: str):
    success_count = r.get("success_count", 0)
    failed_count = _reported_failed_count(r)
    preview = text[:80] + "..." if len(text) > 80 else text

    failed = _ingest_reports_failure(r)
    status = "green" if not failed else "yellow"
    mark = "✓" if not failed else "!"
    # A partial write still stored something. success: false, or a zero success
    # count, did not, so the headline must not say the memory was added.
    stored_some = _positive_count(success_count) and r.get("success") is not False
    detail = f" ({failed_count} failed)" if failed_count else ""
    if failed and not stored_some:
        headline = f"[{status}]{mark}[/{status}] Memory was not stored{detail}"
    else:
        headline = f"[{status}]{mark}[/{status}] Memory added ({success_count} success, {failed_count} failed)"
    lines = [headline, f'[dim]"{escape(preview)}"[/dim]']
    results = r.get("results")
    if not isinstance(results, list):
        return Panel("\n".join(lines), border_style=status, padding=(0, 1))
    for item in results:
        if not isinstance(item, dict):
            continue
        # v2 returns `id`; keep `source_id` as a fallback so neither renders "unknown".
        sid = item.get("source_id") or item.get("id", "unknown")
        item_status = item.get("status", "unknown")
        error = _item_error_text(item)
        lines.append(f"[cyan]Source ID:[/cyan] {escape(str(sid))} [dim]({escape(str(item_status))})[/dim]")
        if error:
            lines.append(f"[red]Error:[/red] {escape(error)}")
    return Panel("\n".join(lines), border_style=status, padding=(0, 1))


def do_ingest_memory(
    text: str,
    *,
    title: str | None = None,
    source_id: str | None = None,
    user_name: str | None = None,
    infer: bool = True,
    markdown: bool = False,
    upsert: bool = True,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    result = _execute(
        "Adding memory...",
        lambda: wrapper.context.ingest(
            kind="memory",
            text=text,
            title=title,
            source_id=source_id,
            user_name=user_name,
            infer=infer,
            is_markdown=markdown,
            upsert=upsert,
            database=tid,
            collection=stid,
        ),
    )
    _present_ingest(result, lambda r: _format_ingest_memory(r, text), kind="memory")


def do_ingest_knowledge_text(
    text: str,
    *,
    title: str | None = None,
    source_id: str | None = None,
    infer: bool = True,
    upsert: bool | None = None,
    acl: list[str] | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    result = _execute(
        "Uploading text...",
        lambda: wrapper.context.ingest(
            kind="knowledge",
            text=text,
            title=title,
            source_id=source_id,
            infer=infer,
            upsert=upsert,
            acl=acl,
            database=tid,
            collection=stid,
        ),
    )

    def fmt(r: dict):
        preview = text[:80] + "..." if len(text) > 80 else text
        failed = _ingest_reports_failure(r)
        shown = escape(preview)
        database = escape(str(tid))
        if failed:
            count = _reported_failed_count(r)
            detail = f" ({count} failed)" if count else ""
            lines = [
                f"[yellow]![/yellow] Knowledge source rejected for database [bold]{database}[/bold]{detail}",
                f'[dim]"{shown}"[/dim]',
            ]
            border = "yellow"
        else:
            lines = [
                f"[green]✓[/green] Knowledge source uploaded to database [bold]{database}[/bold]",
                f'[dim]"{shown}"[/dim]',
            ]
            border = "green"
        results = r.get("results")
        if not isinstance(results, list):
            return Panel("\n".join(lines), border_style=border, padding=(0, 1))
        for item in results:
            if not isinstance(item, dict):
                continue
            sid = item.get("source_id") or item.get("id", "unknown")
            line = f"[cyan]Source ID:[/cyan] {escape(str(sid))}"
            item_status = item.get("status")
            if item_status:
                line += f" [dim]({escape(str(item_status))})[/dim]"
            lines.append(line)
            error = _item_error_text(item)
            if error:
                lines.append(f"[red]Error:[/red] {escape(error)}")
        return Panel("\n".join(lines), border_style=border, padding=(0, 1))

    _present_ingest(result, fmt, kind="knowledge")


def _human_status(raw: str, error_code: str | None = None) -> str:
    label = _STATUS_LABELS.get(raw.lower(), raw)
    if label == "errored" and error_code:
        if error_code == "FILE_NOT_FOUND":
            return "not found — source ID does not exist"
        return f"errored ({error_code})"
    return label


def _status_style(label: str) -> str:
    for key, style in _STATUS_STYLES.items():
        if key in label:
            return style
    return "white"


# How much of a file is read to decide whether it is UTF-8 text.
_SNIFF_BYTES = 8192
# The API caps a file's additional_metadata at 1 KiB of compact JSON.
_MAX_PATH_METADATA_BYTES = 900


def _looks_like_utf8_text(path: Path) -> bool:
    """True when the start of ``path`` decodes as UTF-8 and has no NUL byte."""
    with path.open("rb") as fh:
        head = fh.read(_SNIFF_BYTES)
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as e:
        # A multi-byte character cut at the end of the sample is still text.
        # Only "unexpected end of data" is a cut; an invalid byte is binary.
        return len(head) == _SNIFF_BYTES and e.reason == "unexpected end of data"
    return True


def guess_content_type(path: Path) -> str:
    """The part Content-Type for a file upload.

    The extension decides first. A file without a known extension (Dockerfile,
    LICENSE, Makefile) is sent as ``text/plain`` when it is UTF-8 text: the API
    reads the part's Content-Type when the name has no extension, and refused
    these as ``application/octet-stream`` before.
    """
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed:
        return guessed
    return "text/plain" if _looks_like_utf8_text(path) else "application/octet-stream"


def file_identity(path: Path, root: Path) -> tuple[str, str]:
    """``(label, key)`` for a file: what the user sees, and what its id is made from.

    Inside ``root`` both are the POSIX path relative to it, so ``docs/a.md`` and
    ``blog/a.md`` stay apart and the same file keeps the same id from run to run.
    Outside ``root`` the label is the file name (an absolute path would send the
    local directory layout to the server) and the key is the absolute path.

    The folder part of the path is resolved (so ``link/../notes.md`` names the
    file the OS will open), but the file name itself is not: ``current.md``
    keeps its id when the symlink is pointed at a new target, so a re-ingest
    replaces the earlier upload.

    The id covers the path inside the root, not the root itself, so the same
    checkout gets the same ids on a laptop and in CI. Two projects that share a
    collection therefore need different collections, or a common ``--root``.
    """
    plain = path.parent.resolve() / path.name
    try:
        rel = plain.relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name, plain.as_posix()
    return rel, rel


def file_source_id(key: str) -> str:
    """A stable source id for a file, made from its path and not its content.

    The server's own id for an upload is a hash of the content, so an edited
    file got a new id and the old copy stayed searchable. A path-based id makes a
    re-ingest replace the earlier version (``--upsert``, the default) or be
    refused (``--no-upsert``).
    """
    return hashlib.sha256(f"hydradb-cli:file:{key}".encode()).hexdigest()[:32]


def _skip_reason(path: Path) -> str | None:
    """Why ``path`` cannot be uploaded, or None when it can."""
    try:
        if not path.exists():
            return "file not found"
        if path.is_dir():
            return "is a directory"
        if not path.is_file():
            return "not a regular file"
        if path.stat().st_size == 0:
            return "file is empty"
        with path.open("rb"):
            pass
    except OSError as e:
        return f"cannot read: {e.strerror or e}"
    return None


def _existing_ids(wrapper: HydraDB, ids: list[str], database: str, collection: str | None) -> set[str] | None:
    """The ids from ``ids`` that are already stored, or None when that cannot be told.

    Only used to label each file "new" or "updated", so a failed lookup does not
    stop the upload.
    """
    found: set[str] = set()
    try:
        for i in range(0, len(ids), 100):
            batch = ids[i : i + 100]
            listed = wrapper.context.list(
                kind="knowledge", ids=batch, page_size=100, database=database, collection=collection
            )
            for row in (listed.get("sources") or []) if isinstance(listed, dict) else []:
                if isinstance(row, dict) and row.get("id") in batch:
                    found.add(row["id"])
    except (HydraDBClientError, httpx.RequestError):
        return None
    return found


def _api_error_message(e: HydraDBClientError) -> str:
    return f"HTTP {e.status_code}: {_extract_error_message(e.detail)}"


# Errors that would fail every file the same way: stop instead of repeating them.
# 402 is a billing refusal (PLAN_LIMITED, DAILY_*, FREE_PLAN_DEPRECATED): the
# whole workspace is refused, so sending each file again alone never helps.
_FATAL_UPLOAD_STATUSES = {0, 401, 402, 403, 429}

# Files are sent several to a request (OSS-162). The API takes up to 1000 items
# and 50 MiB per file in one request, and caps the whole multipart body at
# 51 MiB. The free plan also refuses more than 10 MiB of file bytes in one
# request (413, "split the batch"). So a batch holds at most 20 files and
# 10 MiB; a larger file goes alone, and the API rules on it.
_BATCH_MAX_FILES = 20
_BATCH_MAX_BYTES = 10 * 1024 * 1024


def _upload_batches(planned: list[tuple[dict[str, Any], Path, str]]) -> list[list[tuple[dict[str, Any], Path, str]]]:
    """Group the planned files, in order, into batches within the limits above."""
    batches: list[list[tuple[dict[str, Any], Path, str]]] = []
    current: list[tuple[dict[str, Any], Path, str]] = []
    size = 0
    for entry in planned:
        try:
            n = entry[1].stat().st_size
        except OSError:
            n = 0
        if current and (len(current) >= _BATCH_MAX_FILES or size + n > _BATCH_MAX_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append(entry)
        size += n
    if current:
        batches.append(current)
    return batches


def _upload_metadata(row: dict[str, Any], key: str) -> dict[str, Any]:
    """The ``document_metadata`` item for one file: its id, and its path when that fits."""
    metadata: dict[str, Any] = {"id": row["id"]}
    if row["file"] == key and len(json.dumps({"path": key}).encode()) <= _MAX_PATH_METADATA_BYTES:
        metadata["additional_metadata"] = {"path": key}
    return metadata


def _upload_batch(
    wrapper: HydraDB,
    batch: list[tuple[dict[str, Any], Path, str]],
    *,
    upsert: bool,
    database: str,
    collection: str | None,
    label: str,
) -> None:
    """Send ``batch`` as one request and write each file's outcome into its row.

    A file that cannot be read is skipped and the rest are sent. The files of a
    batch of more than one are read before the request (at most
    ``_BATCH_MAX_BYTES``), so a read error belongs to one file only. A file sent
    alone is streamed, as it may be large. When the API refuses the whole
    request with a 4xx, nothing was stored, so each file is sent again on its
    own to find the one it refused. After a 5xx the outcome is unknown, so
    nothing is sent again and each file of the batch fails.
    """
    with ExitStack() as stack:
        sent: list[tuple[dict[str, Any], Path, str]] = []
        documents = []
        for row, p, key in batch:
            try:
                content: Any = p.read_bytes() if len(batch) > 1 else stack.enter_context(p.open("rb"))
                content_type = guess_content_type(p)
            except OSError as e:
                row.update(status="skipped", error=f"cannot read: {e.strerror or e}", error_code=None)
                continue
            sent.append((row, p, key))
            documents.append((row["file"], content, content_type))
        if not sent:
            return
        try:
            with spinner(label):
                result = wrapper.context.ingest(
                    kind="knowledge",
                    documents=documents,
                    document_metadata=json.dumps([_upload_metadata(row, key) for row, _, key in sent]),
                    upsert=upsert,
                    database=database,
                    collection=collection,
                )
        except HydraDBClientError as e:
            if e.status_code in _FATAL_UPLOAD_STATUSES:
                handle_api_error(e)
            if len(sent) > 1 and 400 <= e.status_code < 500:
                stack.close()
                for i, entry in enumerate(sent, 1):
                    _upload_batch(
                        wrapper,
                        [entry],
                        upsert=upsert,
                        database=database,
                        collection=collection,
                        label=f"{label} (one at a time: {i}/{len(sent)})",
                    )
                return
            for row, _, _ in sent:
                row.update(status="failed", error=_api_error_message(e), error_code=None)
                if e.request_id:
                    row["request_id"] = e.request_id
            return
        except OSError as e:
            for row, _, _ in sent:
                row.update(status="skipped", error=f"cannot read: {e.strerror or e}", error_code=None)
            return

    if not (isinstance(result, dict) and isinstance(result.get("results"), list)):
        # An explicit failure without per-file results rejects the whole batch.
        # Do not guess which files were accepted or use the queued fallback.
        if isinstance(result, dict) and (
            result.get("success") is False or _positive_count(result.get("failed_count", 0))
        ):
            for row, _, _ in sent:
                row.update(
                    status="failed",
                    error="the API reported a failed upload without per-file results",
                    error_code=None,
                )
            return
        # A neutral 2xx answer with no per-file results: the API took the request
        # and names no file it refused, as a one-file upload was read before.
        for row, _, _ in sent:
            row.setdefault("status", "queued")
        return
    for row, item in zip(sent, _match_results(result, [row["id"] for row, _, _ in sent]), strict=True):
        if item is None:
            # The answer does not say what became of this file: do not call it stored.
            row[0].update(status="failed", error="the API's answer has no result for this file", error_code=None)
            continue
        row[0].update({k: v for k, v in item.items() if k not in row[0] or v is not None})
        row[0].setdefault("status", "queued")


def _match_results(result: Any, ids: list[str]) -> list[dict[str, Any] | None]:
    """The API's result item for each sent file id, in the order of ``ids``.

    A result is matched by its ``id`` (the CLI sends each file's id), and each
    result is used once. When the results left over are exactly as many as the
    files left over, those are matched by position. Any other file gets None.
    """
    items = [i for i in (result.get("results") or []) if isinstance(i, dict)] if isinstance(result, dict) else []
    unused = list(items)
    out: list[dict[str, Any] | None] = []
    for sid in ids:
        item = next((i for i in unused if i.get("id") == sid), None)
        if item is not None:
            unused.remove(item)
        out.append(item)
    missing = [n for n, item in enumerate(out) if item is None]
    if len(missing) == len(unused):
        for n, item in zip(missing, unused, strict=True):
            out[n] = item
    return out


def do_ingest_knowledge_files(
    files: list[str],
    *,
    upsert: bool = False,
    root: str | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    """Upload files as knowledge sources, several files to a request.

    A file that cannot be read is skipped with a reason, and a file the API
    refuses is reported, while the rest of the files go on. Each file keeps its
    own row and result. The exit code is 1 when any file was skipped or failed.
    """
    if not files:
        print_error("At least one file path is required.")
    root_path = Path(root) if root else Path.cwd()
    if not root_path.is_dir():
        print_error(f"--root is not a directory: {root}")

    rows: list[dict[str, Any]] = []
    planned: list[tuple[dict[str, Any], Path, str]] = []
    seen: set[str] = set()
    for fp in files:
        p = Path(fp)
        reason = _skip_reason(p)
        if reason is None:
            label, key = file_identity(p, root_path)
            sid = file_source_id(key)
            if sid in seen:
                reason = "listed more than once"
        if reason is not None:
            rows.append({"file": fp, "id": None, "status": "skipped", "error": reason, "error_code": None})
            continue
        seen.add(sid)
        row: dict[str, Any] = {"file": label, "id": sid}
        rows.append(row)
        planned.append((row, p, key))

    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)

    if planned:
        wrapper = get_wrapper()
        with spinner("Checking which files are already stored..."):
            existing = _existing_ids(wrapper, [r["id"] for r, _, _ in planned], tid, stid)
        done = 0
        for batch in _upload_batches(planned):
            first, last = done + 1, done + len(batch)
            span = f"{first}" if first == last else f"{first}-{last}"
            try:
                _upload_batch(
                    wrapper,
                    batch,
                    upsert=upsert,
                    database=tid,
                    collection=stid,
                    label=f"Uploading {span} of {len(planned)} file(s)",
                )
            except httpx.RequestError as e:
                handle_network_error(e)
                return
            done = last
        for row, _, _ in planned:
            if row.get("status") not in ("failed", "errored", "skipped") and existing is not None:
                row["action"] = "updated" if row["id"] in existing else "new"

    for r in rows:
        # A refused or skipped file was not stored by this run: offer no id for it.
        if r.get("status") in ("failed", "errored", "skipped"):
            r["id"] = None
    failed = sum(1 for r in rows if r.get("status") in ("failed", "errored"))
    skipped = sum(1 for r in rows if r.get("status") == "skipped")
    summary = {
        "success_count": len(rows) - failed - skipped,
        "failed_count": failed,
        "skipped_count": skipped,
        "results": rows,
    }

    def fmt(r: dict):
        table = Table(show_header=True, header_style="bold cyan", border_style="dim", pad_edge=True, expand=False)
        table.add_column("File", overflow="fold")
        table.add_column("Source ID", no_wrap=True)
        table.add_column("Result", overflow="fold")
        for item in r["results"]:
            status = item.get("status") or "processing"
            if status == "skipped":
                result_text = f"[red]skipped[/red] [dim]({escape(item.get('error') or '')})[/dim]"
            else:
                label = _human_status(status)
                style = _status_style(label)
                result_text = f"[{style}]{label}[/{style}]"
                if item.get("action"):
                    result_text = f"{item['action']}, {result_text}"
                if item.get("error"):
                    result_text += f" [red]({escape(item['error'])})[/red]"
                if item.get("request_id"):
                    result_text += f" [dim]request id: {escape(item['request_id'])}[/dim]"
            table.add_row(escape(item["file"]), item.get("id") or "[dim]-[/dim]", result_text)
        ok = r["success_count"]
        border = "green" if ok == len(r["results"]) else "yellow" if ok else "red"
        return Panel(
            table,
            title=f"[bold cyan]/// Uploaded {ok} of {len(r['results'])} file(s) to '{escape(tid)}'[/bold cyan]",
            subtitle="[dim]Run 'hydradb verify <id>' to check processing status[/dim]",
            border_style=border,
            padding=(0, 1),
        )

    print_result(summary, fmt)
    if failed or skipped:
        parts = [f"{n} {what}" for n, what in ((failed, "failed"), (skipped, "skipped")) if n]
        err_console.print(
            f"  [hydra.error]\u2717[/hydra.error] {' and '.join(parts)} of {len(rows)} file(s); "
            "the others were uploaded."
            if summary["success_count"]
            else f"  [hydra.error]\u2717[/hydra.error] No file was uploaded ({' and '.join(parts)})."
        )
        raise typer.Exit(code=1)


# ── update ───────────────────────────────────────────────────────────────────


def _stored_collection(wrapper: HydraDB, source_id: str, database: str) -> str:
    """The collection ``source_id`` is stored in when it is in the default collection, read from its listed row.

    ``PATCH /context/{id}/metadata`` needs the collection named, where every other
    route falls back to the default, whose name the API generates.
    """
    listed = _execute(
        "Finding the item's collection...",
        lambda: wrapper.context.list(kind="all", ids=[source_id], database=database),
    )
    rows = (listed.get("sources") or []) if isinstance(listed, dict) else []
    collection = next((r.get("collection") for r in rows if isinstance(r, dict) and r.get("id") == source_id), None)
    if not collection:
        print_error(
            f"'{source_id}' is not in the default collection of database '{database}'. Pass the collection "
            "that holds it with --collection ('hydradb database collections' lists them). Nothing was updated."
        )
    return collection


def do_update(
    source_id: str,
    *,
    acl: list[str] | None = None,
    additional_metadata: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    if not source_id.strip():
        print_error("ID cannot be empty.")
    if acl is None and not additional_metadata:
        print_error("Nothing to update: pass --acl, --private, --public or --additional-metadata.")

    tid = require_tenant_id(tenant_id)
    wrapper = get_wrapper()
    stid = resolve_sub_tenant_id(sub_tenant_id) or _stored_collection(wrapper, source_id, tid)

    result = _execute(
        "Updating...",
        lambda: wrapper.context.update(
            id=source_id,
            acl=acl,
            additional_metadata=additional_metadata or None,
            database=tid,
            collection=stid,
        ),
    )
    if result.get("updated") is not True:
        print_error(f"HydraDB did not confirm an update for '{source_id}'.")

    def fmt(r: dict):
        lines = [f"[green]✓[/green] Updated [bold]{escape(source_id)}[/bold] in collection {escape(stid)}"]
        if r.get("acl_updated"):
            lines.append(f"[cyan]Access list:[/cyan] {escape(', '.join(acl or [])) or 'private (no principal)'}")
        keys = r.get("additional_metadata_keys") or []
        if keys:
            lines.append(f"[cyan]Additional metadata:[/cyan] {escape(', '.join(keys))}")
        return Panel("\n".join(lines), border_style="green", padding=(0, 1))

    print_result(result, fmt)


# ── list ─────────────────────────────────────────────────────────────────────


def do_list(
    *,
    kind: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
    acl: list[str] | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
    spinner_msg: str = "Fetching sources...",
) -> None:
    kind = _read_kind(kind)
    if page is not None and page < 1:
        print_error(f"--page must be at least 1, got {page}.")
    if page_size is not None and (page_size < 1 or page_size > 100):
        print_error(f"--page-size must be between 1 and 100, got {page_size}.")

    acl = resolve_acl(acl)
    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    result = _execute(
        spinner_msg,
        lambda: wrapper.context.list(
            kind=kind,
            page=page,
            page_size=page_size,
            acl=acl,
            database=tid,
            collection=stid,
        ),
    )

    def fmt(r: dict):
        items = r.get("sources") or r.get("user_memories") or []
        if not items:
            return "[dim]No sources found.[/dim]"
        rows = []
        for i, item in enumerate(items, 1):
            sid = item.get("id") or item.get("memory_id") or item.get("source_id") or "unknown"
            title = item.get("title") or item.get("memory_content") or item.get("content") or item.get("text") or ""
            title = title[:100] + "..." if len(title) > 100 else title
            rows.append([str(i), sid, title, item.get("type", "")])
        table = make_table(
            "#", "ID", "Title", "Type", rows=rows, title=f"Found {len(items)} item(s)", keep_whole=("#", "ID", "Type")
        )

        parts: list[Any] = [table]
        footer_parts = []
        total = r.get("total")
        pagination = r.get("pagination") or {}
        if total is not None:
            footer_parts.append(f"Total: {total}")
        if isinstance(pagination, dict) and pagination.get("has_next"):
            current = pagination.get("page", 1)
            footer_parts.append(f"Next page: --page {current + 1}")
        if footer_parts:
            parts.append(Text("  " + "  |  ".join(footer_parts), style="dim"))
        hidden = sum(1 for item in items if item.get("metadata") or item.get("additional_metadata"))
        if hidden:
            parts.append(Text(f"  {hidden} item(s) have metadata hidden here; -o json shows it.", style="dim"))
        return Group(*parts)

    print_result(result, fmt)


# ── inspect ──────────────────────────────────────────────────────────────────


def do_inspect(
    source_id: str,
    *,
    mode: str = "content",
    acl: list[str] | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    if not source_id.strip():
        print_error("Source ID cannot be empty.")
    if mode not in VALID_FETCH_MODES:
        print_error(f"--mode must be one of: {', '.join(sorted(VALID_FETCH_MODES))}. Got '{mode}'.")

    acl = resolve_acl(acl)
    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    try:
        with spinner("Fetching content..."):
            result = wrapper.context.inspect(id=source_id, mode=mode, acl=acl, database=tid, collection=stid)
    except HydraDBClientError as e:
        hint = "The source may be in a different collection; pass --collection." if e.status_code == 404 else None
        handle_api_error(e, hint)
        return
    except httpx.RequestError as e:
        handle_network_error(e)
        return

    def fmt(r: dict):
        content_text = r.get("content", "")
        content_b64 = r.get("content_base64", "")
        url = r.get("presigned_url", "")
        content_type = r.get("content_type", "")
        size = r.get("size_bytes")

        meta_parts = [f"[cyan]Source:[/cyan] {source_id}"]
        if content_type:
            meta_parts.append(f"[cyan]Type:[/cyan] {content_type}")
        if size is not None:
            meta_parts.append(f"[cyan]Size:[/cyan] {size} bytes")
        if url:
            meta_parts.append(f"[cyan]URL:[/cyan] {url}")
        meta = "\n".join(meta_parts)

        if content_text:
            body = f"{meta}\n\n{content_text}"
        elif content_b64:
            body = f"{meta}\n\n[dim](Binary content, {len(content_b64)} chars base64-encoded)[/dim]"
        else:
            body = meta
        return Panel(body, title="[bold cyan]/// Source Content[/bold cyan]", border_style="cyan", padding=(0, 1))

    print_result(result, fmt)


# ── delete ───────────────────────────────────────────────────────────────────


def _ids_text(ids) -> str:
    """Join ids as plain text for an error message.

    ``print_error`` is the output boundary: it escapes the whole message for
    Rich in human mode and writes it unchanged in JSON. Escaping the ids here
    as well prints ``notes\\[draft]`` on stderr.
    """
    return ", ".join(ids)


def _kind_holding(wrapper: HydraDB, ids: list[str], database: str, collection: str | None) -> str:
    """The one corpus that holds ``ids``, for a delete without --kind.

    ``ingest`` picks the kind from the input (text is a memory, a file is
    knowledge), so ``delete`` finds it from the ids instead of guessing one
    default for both. It deletes only what it can place: an id stored as both
    kinds, or ids split across the two, stop with nothing deleted, because the
    API's ``type=all`` delete would remove both copies.
    """
    found: dict[str, set[str]] = {}
    wanted = set(ids)
    for corpus in ("knowledge", "memory"):
        hits: set[str] = set()
        for start in range(0, len(ids), 100):
            batch = ids[start : start + 100]
            listed = _execute(
                "Finding the items...",
                lambda corpus=corpus, batch=batch: wrapper.context.list(
                    kind=corpus, ids=batch, page_size=100, database=database, collection=collection
                ),
            )
            rows = (
                ((listed.get("sources") or []) + (listed.get("user_memories") or []))
                if isinstance(listed, dict)
                else []
            )
            hits.update(r.get("id") or r.get("memory_id") or r.get("source_id") for r in rows if isinstance(r, dict))
        found[corpus] = hits & wanted
    knowledge, memory = found["knowledge"], found["memory"]
    both = knowledge & memory
    if both:
        print_error(
            f"{_ids_text(sorted(both))}: stored both as a knowledge source and as a memory. "
            "Pass --kind knowledge or --kind memory to choose one. Nothing was deleted."
        )
    if knowledge and memory:
        print_error(
            f"These ids are knowledge sources ({_ids_text(sorted(knowledge))}) and memories "
            f"({_ids_text(sorted(memory))}). Delete each kind with its own --kind. Nothing was deleted."
        )
    if not knowledge and not memory:
        # The lookup lists indexed items only; one still being ingested may be missing.
        print_error(
            f"Nothing deleted: no knowledge source or memory has the id {_ids_text(ids)}. "
            "An item that is still being ingested may not be listed yet: pass --kind to delete it anyway."
        )
    return "knowledge" if knowledge else "memory"


def do_delete(
    ids: list[str],
    *,
    kind: str | None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    clean_ids = [i.strip() for i in ids if i.strip()]
    if not clean_ids:
        print_error("IDs cannot be empty.")
    if kind is not None and kind not in VALID_KINDS:
        print_error(f"--kind must be one of: {', '.join(sorted(VALID_KINDS))}. Got '{kind}'.")

    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()
    if kind is None:
        kind = _kind_holding(wrapper, clean_ids, tid, stid)

    result = _execute(
        "Deleting...",
        lambda: wrapper.context.delete(ids=clean_ids, kind=kind, database=tid, collection=stid),
    )

    noun = "memories" if kind == "memory" else "knowledge source(s)"
    # v2 returns HTTP 200 with {success:false, deleted_count:0} when nothing
    # matched — that is a no-op, not a success. Surface it as an error (non-zero
    # exit, and `{"success":false,"error":…}` in json mode) rather than claiming
    # a deletion that never happened.
    # The API answers a no-op delete with HTTP 200, so no error carries the
    # request id; the wrapper keeps it from the envelope.
    request_id = getattr(wrapper, "last_request_id", None)
    request_id = request_id if isinstance(request_id, str) else None

    # Every check below reads the answer as evidence. A non-dict answer proves
    # nothing, and `_unwrap` passes a null envelope through as {}.
    if not isinstance(result, dict):
        print_error(
            "HydraDB did not confirm the delete. Nothing is confirmed deleted; check with `hydradb list`.",
            request_id=request_id,
        )
    if result.get("success") is False:
        other = "knowledge" if kind == "memory" else "memory"
        print_error(
            f"Nothing deleted: no matching {noun} for {_ids_text(clean_ids)}. "
            f"If it is a {'knowledge source' if other == 'knowledge' else 'memory'}, pass --kind {other}, "
            "or omit --kind to find it.",
            request_id=request_id,
        )

    # The API also answers success:true when only SOME ids matched. The truth is
    # per id in `results`, so count from there, not from the ids that were sent.
    per_id = [r for r in (result.get("results") or []) if isinstance(r, dict) and r.get("id")]
    count = result.get("deleted_count")
    if count is not None:
        # Python's bool is an int, so `deleted_count: true` would count as one
        # deletion and `false` as zero. A count outside 0..len(clean_ids) is
        # impossible too: the API cannot have deleted more ids than were sent.
        valid_count = isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= len(clean_ids)
        if not valid_count:
            print_error(
                f"HydraDB did not confirm the delete: the API's deleted_count ({count!r}) is not a valid "
                f"count of the {len(clean_ids)} id(s) sent. Nothing is confirmed deleted; "
                "check with `hydradb list`.",
                request_id=request_id,
            )
    if per_id:
        missed = [r["id"] for r in per_id if r.get("deleted") is not True]
        deleted = len(per_id) - len(missed)
    else:
        missed = []
        deleted = count

    if deleted is None:
        # `success: true` is the API's whole answer: confirm it, but do not
        # invent a count from the ids that were sent.
        if result.get("success") is not True:
            print_error(
                "HydraDB did not confirm the delete. Nothing is confirmed deleted; check with `hydradb list`.",
                request_id=request_id,
            )
        print_result(result, lambda r: "[green]✓[/green] Delete confirmed; the API did not report a count.")
        return

    # Without per-id results a short count is still a partial delete.
    partial = bool(missed) or deleted < len(clean_ids)

    print_result(
        result,
        lambda r: (
            f"[green]✓[/green] Deleted {deleted} {noun} from database [bold]{escape(tid)}[/bold]."
            if not partial
            else f"[yellow]![/yellow] Deleted {deleted} of {len(clean_ids)} {noun} from database "
            f"[bold]{escape(tid)}[/bold]."
        ),
    )
    if partial:
        detail = _ids_text(missed) if missed else "the API did not say which ids"
        # The partial result is on stdout; the error goes to stderr in the
        # output mode's own shape, request id included.
        print_error(f"Not found or not deleted: {detail}", request_id=request_id)


# ── relations ────────────────────────────────────────────────────────────────


def do_relations(
    source_id: str,
    *,
    kind: str | None = None,
    limit: int | None = None,
    acl: list[str] | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    if not source_id.strip():
        print_error("Source ID cannot be empty.")
    kind = _read_kind(kind)
    if limit is not None and limit < 1:
        print_error(f"--limit must be at least 1, got {limit}.")

    acl = resolve_acl(acl)
    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    def fetch(corpus: str) -> dict:
        return _execute(
            "Fetching graph relations...",
            lambda: wrapper.context.relations(
                id=source_id, kind=corpus, limit=limit, acl=acl, database=tid, collection=stid
            ),
        )

    # The relations endpoint reads one corpus per call, and its own `type=all`
    # reads knowledge only. So "both" is knowledge first, then memory when the
    # id has no knowledge relations: an id is a knowledge source or a memory.
    if kind == "all":
        result = fetch("knowledge")
        # `auxiliary_relations` (structural links, such as source -> comment) count too.
        if not (isinstance(result, dict) and (result.get("relations") or result.get("auxiliary_relations"))):
            result = fetch("memory")
    else:
        result = fetch(kind)

    def fmt(r: dict):
        relations_list = r.get("relations") or []
        if not relations_list:
            return f"[dim]No graph relations found for source '{escape(source_id)}'.[/dim]"
        rows = []
        for rel in relations_list:
            src = (rel.get("source") or {}).get("name", "?")
            tgt = (rel.get("target") or {}).get("name", "?")
            for evidence in rel.get("relations", []) or []:
                pred = evidence.get("canonical_predicate", "related to")
                rows.append([src, pred, tgt])
            if not (rel.get("relations")):
                rows.append([src, "related to", tgt])
        # Title on a Panel, not on the Table: a Rich table title wraps to the
        # table's own width, and these three columns are narrow enough that any
        # ordinary source ID breaks mid-token. Same shape as the database
        # subcommands and `inspect`.
        return Panel(
            make_table("Subject", "Predicate", "Object", rows=rows),
            title=f"[bold cyan]/// Relations: {escape(source_id)}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)


# ── connected subgraph ───────────────────────────────────────────────────────


def do_subgraph(
    source_id: str,
    *,
    kind: str | None = None,
    depth: int | None = None,
    max_sources: int | None = None,
    acl: list[str] | None = None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    if not source_id.strip():
        print_error("Item ID cannot be empty.")
    if kind and kind not in VALID_KINDS:
        print_error(f"--kind must be one of: {', '.join(sorted(VALID_KINDS))}. Got '{kind}'.")
    if depth is not None and not 1 <= depth <= 10:
        print_error(f"--depth must be between 1 and 10, got {depth}.")
    if max_sources is not None and max_sources < 1:
        print_error(f"--max-sources must be at least 1, got {max_sources}.")

    acl = resolve_acl(acl)
    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    result = _execute(
        "Traversing the connected subgraph...",
        lambda: wrapper.context.subgraph(
            id=source_id, kind=kind, depth=depth, max_sources=max_sources, acl=acl, database=tid, collection=stid
        ),
    )

    def fmt(r: dict):
        members = r.get("sources") or []
        if not members:
            # An unknown id is an answer, not an error: the server says so with
            # an empty member list rather than a 404, and this says the same.
            return f"[dim]No item '{escape(source_id)}' in this collection, so there is no subgraph to show.[/dim]"
        hops = r.get("max_depth_reached") or 0

        # discovered_relation is the MECHANISM (same_thread, parent, child, or
        # a relates_to type); discovered_via is the member this one was
        # reached FROM — another row's id, so the table is also a tree. The
        # parent id is shortened here because it has its own row in full.
        def short(i: str) -> str:
            return i[:12] + "…" if len(i) > 14 else i

        rows = []
        for m in sorted(members, key=lambda m: (m.get("depth", 0), m.get("source_id", ""))):
            d = m.get("depth", 0)
            if d == 0:
                reached = "start"
            else:
                reached = m.get("discovered_relation") or "linked"
                if m.get("discovered_via"):
                    reached += f" ← {short(m['discovered_via'])}"
            what = " ".join(x for x in (m.get("app_provider"), m.get("app_kind")) if x)
            rows.append(
                [str(d), m.get("source_id", "?"), m.get("title") or m.get("app_external_id") or "", what, reached]
            )
        n = len(members)
        # One member means "nothing links to this" only when the traversal ran
        # to completion. Clipped at --max-sources, one row is just where we
        # stopped looking, and calling a connected item isolated is a wrong
        # answer rather than a terse one.
        if n == 1 and not r.get("is_truncated"):
            headline = f"{escape(source_id)} stands alone: nothing in the graph links to it yet."
        else:
            headline = f"{n} item{'' if n == 1 else 's'} connected through {hops} hop{'' if hops == 1 else 's'}"
            if r.get("is_truncated"):
                headline += "  [yellow](clipped at --max-sources; the subgraph continues)[/yellow]"
        footer = (
            f"{len(r.get('relations') or [])} relation(s) among them · "
            f"{len(r.get('auxiliary_relations') or [])} structural link(s) around them"
            + ("  [yellow](structural links clipped)[/yellow]" if r.get("auxiliary_truncated") else "")
        )
        table = make_table("Depth", "Item", "Title", "Kind", "Reached by", rows=rows)
        # Title on a Panel, not on the Table, for the same reason as
        # `relations`: a table title wraps to the table's width and breaks an
        # ordinary id mid-token.
        return Panel(
            Group(headline, table, footer),
            title=f"[bold cyan]/// Subgraph: {escape(source_id)}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)


# ── ingestion status (verify) ────────────────────────────────────────────────


def do_ingestion_status(
    ids: list[str],
    *,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    clean_ids = [i.strip() for i in ids if i.strip()]
    if not clean_ids:
        print_error("At least one source ID is required.")

    tid = require_tenant_id(tenant_id)
    stid = resolve_sub_tenant_id(sub_tenant_id)
    wrapper = get_wrapper()

    result = _execute(
        "Verifying processing status...",
        lambda: wrapper.context.ingestion_status(ids=clean_ids, database=tid, collection=stid),
    )

    def fmt(r: dict):
        table = Table(
            show_header=True,
            header_style="bold cyan",
            border_style="dim",
            pad_edge=True,
            expand=False,
            title=f"Processing status for {len(clean_ids)} source(s)",
            title_style="bold",
        )
        statuses = r.get("statuses", r.get("results", []))
        ids = [str(i.get("file_id") or i.get("id") or "") for i in statuses] if isinstance(statuses, list) else []
        id_width = max((len(i) for i in ids), default=0)
        table.add_column("Source ID", no_wrap=True, min_width=max(id_width, len("Source ID")))
        table.add_column("Status")
        if isinstance(statuses, list):
            for item in statuses:
                fid = item.get("file_id") or item.get("id", "unknown")
                raw_status = item.get("indexing_status") or item.get("status", "unknown")
                label = _human_status(raw_status, item.get("error_code"))
                table.add_row(fid, f"[{_status_style(label)}]{label}[/{_status_style(label)}]")
        return table

    print_result(result, fmt)


# ── database group ───────────────────────────────────────────────────────────


def do_database_create(database: str) -> None:
    if not database.strip():
        print_error("Database ID cannot be empty.")

    # is_embeddings_tenant is deliberately not passed. The API treats it as an
    # internal flag: it provisions a raw-embeddings collection *instead of* the
    # knowledge and memory collections, so the resulting database cannot be used
    # by any other command in this CLI (see CHANGELOG 'Removed').
    wrapper = get_wrapper()
    result = _execute(
        "Creating database...",
        lambda: wrapper.databases.create(database=database),
    )
    print_result(result, lambda r: f"[green]✓[/green] Database [bold]{database}[/bold] created successfully.")


def do_database_delete(database: str) -> None:
    if not database.strip():
        print_error("Database ID cannot be empty.")
    wrapper = get_wrapper()
    result = _execute("Deleting database...", lambda: wrapper.databases.delete(database=database))

    # A 2xx does not confirm a drop: `_unwrap` turns a null data payload into {}
    # and an unparseable 2xx body passes through as-is. Only an explicit answer
    # is reported as a deletion.
    if not isinstance(result, dict) or not result or result.get("success") is False or result.get("error") is not None:
        print_error(
            f"HydraDB did not confirm the delete of database '{database}'. "
            "Nothing is confirmed deleted; check with `hydradb database list`."
        )

    status = result.get("status")
    # Deletion is asynchronous: the API schedules the cleanup and answers
    # before it runs (202, status "deletion_scheduled"). Say that rather than
    # claiming a completion we cannot observe, the way the collection delete
    # does. The match is exact so `not_scheduled` or `unscheduled` cannot read
    # as scheduled.
    scheduled = isinstance(status, str) and status == _SCHEDULED_DELETE_STATUS
    if scheduled:
        completed = False
    elif isinstance(status, str) and status in _COMPLETED_DELETE_STATUSES:
        completed = True
    elif status is None or status == "":
        completed = result.get("success") is True
    else:
        # A status that we do not recognise is never folded into success:
        # `{"success": true, "status": "pending"}` is unfinished, not deleted.
        completed = False
    if not scheduled and not completed:
        detail = f" (status: {status})" if status not in (None, "") else ""
        print_error(
            f"HydraDB did not confirm the delete of database '{database}'{detail}. "
            "Nothing is confirmed deleted; check with `hydradb database list`."
        )

    def fmt(r: dict):
        headline = (
            f"Database [bold]{escape(database)}[/bold] scheduled for deletion."
            if scheduled
            else f"Database [bold]{escape(database)}[/bold] deleted."
        )
        lines = [f"[green]✓[/green] {headline}"]
        if r.get("message"):
            lines.append(f"[dim]{escape(str(r['message']))}[/dim]")
        if scheduled:
            lines.append("[dim]Cleanup runs in the background.[/dim]")
        return "\n".join(lines)

    print_result(result, fmt)


def do_database_list() -> None:
    wrapper = get_wrapper()
    result = _execute("Listing databases...", lambda: wrapper.databases.list())

    def fmt(r: dict):
        ids = r.get("databases") or r.get("tenant_ids") or []
        # The API names the key's workspace. The dashboard can be on another
        # workspace of the same user, so say which one this list is from.
        ws = r.get("workspace") or {}
        ws_label = ws.get("name") or ws.get("id")
        where = f" in workspace {escape(ws_label)}" if ws_label else ""
        if not ids:
            return f"[dim]No databases found{where}.[/dim]"
        # Title goes on the panel, not the table: a Table title wraps to the
        # table's own width (see do_database_collections).
        return Panel(
            make_table("Database ID", rows=[[i] for i in ids]),
            title=f"[bold cyan]Found {len(ids)} database(s){where}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)


def do_database_delete_collection(database: str | None, collection: str) -> None:
    """Delete one collection, leaving the parent database and its siblings intact."""
    tid = require_tenant_id(database)
    if not (collection or "").strip():
        print_error("Collection ID cannot be empty.")
    wrapper = get_wrapper()
    result = _execute(
        "Deleting collection...",
        lambda: wrapper.databases.delete_collection(database=tid, collection=collection),
    )

    def fmt(_r: dict):
        # Deletion is asynchronous: the API accepts and purges in the background.
        # Say that rather than reporting a completion we cannot observe — the
        # collection stays fenced (404) until every store is purged, and there
        # is no completion endpoint to poll.
        return (
            f"[green]✓[/green] Collection [bold]{collection}[/bold] in database "
            f"[bold]{tid}[/bold] scheduled for deletion.\n"
            "[dim]Cleanup runs in the background. The collection rejects reads and writes "
            "until it finishes; re-run this command to retry a cleanup that failed.[/dim]"
        )

    print_result(result, fmt)


def do_database_collections(tenant_id: str | None = None) -> None:
    tid = require_tenant_id(tenant_id)
    wrapper = get_wrapper()
    result = _execute("Listing collections...", lambda: wrapper.databases.collections(database=tid))

    def fmt(r: dict):
        ids = r.get("collections") or r.get("sub_tenant_ids") or []
        if not ids:
            return f"[dim]No collections found for database '{escape(tid)}'.[/dim]"
        # Title goes on the panel, not the table: a Table title is wrapped to the
        # table's own width, which mangles longer database names. The sibling
        # `database` subcommands all use this panel shape.
        return Panel(
            make_table("Collection ID", rows=[[i] for i in ids]),
            title=f"[bold cyan]/// Collections: {escape(tid)}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)


def do_database_stats(tenant_id: str | None = None) -> None:
    tid = require_tenant_id(tenant_id)
    wrapper = get_wrapper()
    result = _execute("Fetching database stats...", lambda: wrapper.databases.stats(database=tid))

    def fmt(r: dict):
        pairs = [(k, str(v)) for k, v in r.items() if k not in ("tenant_id", "database")]
        return Panel(
            make_kv_table(pairs),
            title=f"[bold cyan]/// Database: {escape(tid)}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)


def _ready(r: Any) -> bool:
    infra = r.get("infra") if isinstance(r, dict) else None
    return isinstance(infra, dict) and infra.get("ready_for_ingestion") is True


# Exit code for "the database answered, and it is not ready". Distinct from 1
# (an error) so a script can tell "wait longer" from "something is wrong".
EXIT_NOT_READY = 3


def do_database_readiness(
    tenant_id: str | None = None, *, wait: bool = False, timeout: float = 300.0, interval: float = 5.0
) -> None:
    tid = require_tenant_id(tenant_id)
    if not (math.isfinite(timeout) and timeout > 0):
        print_error(f"--timeout must be a positive number of seconds, got {timeout:g}.")
    wrapper = get_wrapper()
    # The budget starts before the first request, and no request starts after
    # it runs out. A request already in flight can still take up to
    # HYDRADB_TIMEOUT_SECONDS; that is the per-request limit, set separately.
    deadline = time.monotonic() + timeout
    result = _execute("Checking readiness...", lambda: wrapper.databases.readiness(database=tid))
    if wait and not _ready(result):
        with spinner(f"Waiting for '{tid}' to be ready (up to {timeout:g}s)..."):
            while not _ready(result):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # When the next interval would reach the deadline, poll once more
                # shortly before it instead of sleeping the budget away.
                final = remaining <= interval
                time.sleep(remaining - min(1.0, remaining / 2) if final else interval)
                if time.monotonic() >= deadline:
                    break  # the sleep overran the budget: start no request after it
                try:
                    result = wrapper.databases.readiness(database=tid)
                except HydraDBClientError as e:
                    handle_api_error(e)
                except httpx.RequestError as e:
                    handle_network_error(e)
                if final:
                    break

    def fmt(r: dict):
        infra = r.get("infra") or {}
        pairs = [(k, str(v)) for k, v in (infra.items() if isinstance(infra, dict) else [])]
        header = "[green]ready[/green]" if _ready(r) else "[yellow]not ready[/yellow]"
        return Panel(
            make_kv_table(pairs) if pairs else header,
            title=f"[bold cyan]/// Readiness: {escape(tid)} — {header}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)
    if not _ready(result):
        why = f"at the last check within the {timeout:g}s --timeout" if wait else "yet; pass --wait to wait for it"
        err_console.print(f"  [hydra.warning]![/hydra.warning] Database '{escape(tid)}' is not ready {why}.")
        raise typer.Exit(code=EXIT_NOT_READY)


def do_database_monitor(tenant_id: str | None = None) -> None:
    """Merged façade over stats + readiness, preserved behind ``monitor``."""
    tid = require_tenant_id(tenant_id)
    wrapper = get_wrapper()

    def _call() -> dict:
        return {
            "database": tid,
            "stats": wrapper.databases.stats(database=tid),
            "readiness": wrapper.databases.readiness(database=tid),
        }

    result = _execute("Fetching database stats...", _call)

    def fmt(r: dict):
        stats = r.get("stats") or {}
        readiness = r.get("readiness") or {}
        infra = readiness.get("infra") or {}
        ready = infra.get("ready_for_ingestion") if isinstance(infra, dict) else None
        pairs = [(k, str(v)) for k, v in stats.items() if k not in ("tenant_id", "database")]
        pairs.append(("ready_for_ingestion", str(ready)))
        return Panel(
            make_kv_table(pairs),
            title=f"[bold cyan]/// Database: {escape(tid)}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)
