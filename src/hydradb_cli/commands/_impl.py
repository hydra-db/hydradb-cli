"""Shared command implementations.

Both the canonical commands (``hydradb query|ingest|list|inspect|delete|
relations|database|doctor``) and the deprecated aliases (``recall``, ``tenant``,
``memories``, ``knowledge``, ``fetch``, ``whoami``) call into these functions, so
an alias always resolves to exactly the same wrapper call as its canonical
command. Everything here talks to the hand-owned :class:`HydraDB` wrapper — never
to the SDK directly.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date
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
from hydradb_cli.hydra.client import LAYOUT_SPLIT, LAYOUT_UNIFIED
from hydradb_cli.output import (
    console,
    emit_scope_notice,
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
    get_wrapper,
    handle_api_error,
    handle_network_error,
    require_tenant_id,
    resolve_context_scope,
    resolve_sub_tenant_id,
    validate_range,
)

VALID_MODES = {"fast", "thinking"}
VALID_OPERATORS = {"or", "and", "phrase"}
VALID_KINDS = {"knowledge", "memory"}
VALID_RATINGS = {"positive", "negative", "neutral"}
# Who is reporting. Validated locally for the same reason --rating is: the
# server rejects anything else, but only after a round trip, and a typo like
# "agnet" is worth catching before it costs one.
VALID_SOURCES = {"user", "agent"}
VALID_FETCH_MODES = {"content", "url", "both"}
# Unified ingest (PRO-1618): the context_category labels and conversation roles
# the server accepts. Validated locally for the same reason --rating is.
VALID_CATEGORIES = {"auto", "user_preference", "business_knowledge", "decision_trace"}
VALID_ROLES = {"user", "assistant", "system"}
# happened_at is a calendar date, YYYY-MM-DD only: no time, no zone.
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# The server's per-item caps on a unified ingest (hydradb-application#1657),
# checked locally so an item it would refuse is named before the round trip.
UNIFIED_MAX_TEXT_BYTES = 1 << 20
UNIFIED_MAX_TITLE_BYTES = 1024
UNIFIED_MAX_INSTRUCTIONS_CHARS = 4000
UNIFIED_MAX_CONTEXT_ID_CHARS = 100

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


# ── storage layout (PRO-1618) ────────────────────────────────────────────────


#: The layout probe could not answer (network, timeout, or any HTTP failure
#: but 401). The command then goes out in the split shape, which is what every
#: database predating PRO-1618 takes and what the CLI sent before layouts
#: existed, and is redone in the unified shape if the database refuses it as
#: unified.
LAYOUT_UNKNOWN = "unknown"


def _layout(wrapper: Any, database: str) -> str:
    """``unified``, ``split`` or ``unknown`` for ``database``.

    One memoised ``GET /databases`` probe per wrapper. A successful probe that
    does not list ``database`` reads as split, which is what every
    pre-PRO-1618 database is. A failed probe reads as unknown, with a warning
    on stderr, except 401: a rejected key fails the command's own call too, so
    that one is reported. A key may be allowed the command yet refused
    ``GET /databases`` (403, 404), and that must not cost it the command.
    Compared by value so a mocked wrapper (whose ``layout`` returns a
    MagicMock) reads as split. Every command branches on THIS, never on a
    request flag: a unified database never receives ``type``, and a split one
    keeps every existing call as is.
    """
    try:
        return LAYOUT_UNIFIED if wrapper.databases.layout(database) == LAYOUT_UNIFIED else LAYOUT_SPLIT
    except HydraDBClientError as e:
        if e.status_code == 401:
            handle_api_error(e)
        reason = f"HTTP {e.status_code}" if e.status_code else "no response"
    except httpx.RequestError as e:
        reason = type(e).__name__
    err_console.print(
        f"  [hydra.warning]![/hydra.warning] Could not check whether '{escape(database)}' is split or unified "
        f"({escape(reason)}); sending the split request, and redoing it as unified if the database says it is."
    )
    return LAYOUT_UNKNOWN


def _is_unified(wrapper: Any, database: str) -> bool:
    """Whether ``database`` is known to be unified (see :func:`_layout`)."""
    return _layout(wrapper, database) == LAYOUT_UNIFIED


def database_layout(tenant_id: str | None) -> tuple[str, str]:
    """The database a command is about to touch and its layout: ``unified``, ``split`` or ``unknown``."""
    tid = require_tenant_id(tenant_id)
    return tid, _layout(get_wrapper(), tid)


def _refused_as_unified(e: HydraDBClientError) -> bool:
    """The server's answer to a split-shaped call on a unified database.

    Either a refusal (400 ``CORPUS_TYPE_UNSUPPORTED``; the SDK path keeps only
    the message, so that is matched too) or, for a type-less query, a 200
    carrying the unified body, which the SDK's split response model cannot
    parse."""
    detail = e.detail or ""
    if e.status_code == 400:
        return "CORPUS_TYPE_UNSUPPORTED" in detail or "is not valid on a unified database" in detail
    return e.status_code == 200 and "llm_prompt" in detail


def _execute_or_unified(
    spinner_msg: str,
    call: Callable[[], Any],
    layout: str,
    database: str,
    on_unified: Callable[[], None],
) -> Any:
    """:func:`_execute`, except that when the layout is unknown and the
    database refuses the split call as unified, ``on_unified`` runs instead
    (it redoes the command in the unified shape, or explains why it cannot)
    and :data:`UNIFIED_DONE` is returned. With a known layout this is exactly
    :func:`_execute`."""
    if layout != LAYOUT_UNKNOWN:
        return _execute(spinner_msg, call)
    try:
        with spinner(spinner_msg):
            return call()
    except HydraDBClientError as e:
        if not _refused_as_unified(e):
            handle_api_error(e)
    except httpx.RequestError as e:
        handle_network_error(e)
    err_console.print(f"  [dim]'{escape(database)}' is unified; redoing the request in the unified shape.[/dim]")
    on_unified()
    return UNIFIED_DONE


#: Returned by :func:`_execute_or_unified` when the unified redo ran.
UNIFIED_DONE = object()


def _refuse_kind_on_unified(kind: str | None, database: str) -> None:
    """A unified database has one corpus, so there is no kind to select.

    The server refuses ``knowledge``/``memory`` there and the contract says
    never to send ``type`` at all. Refused locally, naming the rule, rather
    than silently swapped for something the user did not ask for.
    """
    if kind:
        print_error(
            f"Database '{database}' is unified: it has one corpus, so a kind ('{kind}') cannot be selected. "
            "Re-run without --kind or --type."
        )


def _refuse_split_write_on_unified(wrapper: Any, database: str, layout: str | None, what: str) -> str:
    """The split ingest shapes (``memories``/``app_knowledge``/``documents``
    with ``type``) are refused by a unified database. Probed here unless the
    caller already resolved the layout, so the deprecated aliases are covered.
    Returns the layout (``split`` or ``unknown``) the write goes out under."""
    resolved = layout if layout is not None else _layout(wrapper, database)
    if resolved == LAYOUT_UNIFIED:
        _refuse_split_write(database, what)
    return resolved


def _refuse_split_write(database: str, what: str) -> None:
    print_error(
        f"Database '{database}' is unified: {what}. "
        "Use 'hydradb ingest --text ...' or 'hydradb ingest --conversation-file ...' (no --kind)."
    )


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


def _is_unified_query_body(r: dict) -> bool:
    """Validate renderer field shapes and distinguish V2 from unified bodies.

    Both bodies can carry a string ``llm_prompt``. Only chunk fields and
    object-versus-array graph/relation fields distinguish the wire shapes.
    """
    if not isinstance(r, dict) or not isinstance(r.get("chunks"), list):
        print_error("Malformed query response: expected an object with a chunks array.")
    if r.get("llm_prompt") is not None and not isinstance(r["llm_prompt"], str):
        print_error("Malformed query response: llm_prompt must be a string.")
    unified = False
    v2 = False
    for key in ("graph", "forceful_relations"):
        value = r.get(key)
        if value is None:
            continue
        if isinstance(value, dict):
            v2 = True
        elif isinstance(value, list) and all(isinstance(item, dict) for item in value):
            unified = True
        else:
            print_error(f"Malformed query response: {key} must be an object or an array of objects.")
    if r.get("graph_context") is not None:
        if not isinstance(r["graph_context"], dict):
            print_error("Malformed query response: graph_context must be an object.")
        v2 = True
    for i, chunk in enumerate(r["chunks"]):
        if not isinstance(chunk, dict):
            print_error(f"Malformed query response: chunks[{i}] must be an object.")
        if not {"content", "context_id", "chunk_content"} & chunk.keys():
            print_error(f"Malformed query response: chunks[{i}] has no recognized content fields.")
        unified = unified or "content" in chunk or "context_id" in chunk
        v2 = v2 or "chunk_content" in chunk
        for key in ("content", "chunk_content"):
            if chunk.get(key) is not None and not isinstance(chunk[key], str):
                print_error(f"Malformed query response: chunks[{i}].{key} must be a string.")
        for key in ("score", "relevancy_score"):
            value = chunk.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
                print_error(f"Malformed query response: chunks[{i}].{key} must be a number.")
    if unified and v2:
        print_error("Malformed query response: mixed unified and V2 field shapes.")
    return unified


def _preview(text: str, limit: int) -> str:
    return text[:limit] + "..." if len(text) > limit else text


def _pct(score: Any) -> str:
    return f"{score:.0%}" if isinstance(score, (int, float)) and not isinstance(score, bool) else ""


def _unified_chunk_panel(chunk: dict, label: str) -> Panel:
    """One ``chunks[]`` item: context_id, score, content, enrichment and
    enrichment_kind, temporal facts. ``enrichment`` is a plain string and
    ``enrichment_kind`` its sibling (the declared context_category); either
    can be absent, and a kind with no enrichment is still shown. Content and
    enrichment are shown whole, never trimmed (the unified answer is not
    compacted anywhere). Content is API data, so it is rendered as plain Text
    and never parsed as markup."""
    score = _pct(chunk.get("score"))
    score_str = f" • {score}" if score else ""
    context_id = chunk.get("context_id") or ""
    id_str = f" • {escape(str(context_id))}" if context_id else ""
    body: list[Any] = [Text(chunk.get("content") or "")]
    enrichment = chunk.get("enrichment")
    enrichment = enrichment if isinstance(enrichment, str) else ""
    kind = chunk.get("enrichment_kind")
    kind = kind if isinstance(kind, str) else ""
    if enrichment or kind:
        head = f"enrichment ({kind})" if kind else "enrichment"
        body.append(Text.assemble((f"{head}: " if enrichment else head, "dim"), enrichment))
    for fact in chunk.get("temporal") or []:
        if isinstance(fact, dict):
            span = " to ".join(str(x) for x in (fact.get("start_date"), fact.get("end_date")) if x)
            body.append(
                Text.assemble(("temporal: ", "dim"), fact.get("content") or "", (f" [{span}]" if span else "", "dim"))
            )
    return Panel(
        Group(*body),
        title=f"[bold]{label}[/bold]{score_str}{id_str}",
        title_align="left",
        border_style="cyan",
        padding=(0, 1),
    )


#: ``graph[].origin`` (PRO-1618): which retrieval lane found a path.
#: ``query_path`` was grown from the entities in the query; ``chunk_relation``
#: is the neighbourhood of a chunk that ranked.
_ORIGIN_QUERY_PATH = "query_path"
_ORIGIN_CHUNK_RELATION = "chunk_relation"


def _list_field(r: dict, key: str) -> list:
    """``r[key]`` when it is a list, else ``[]``. The unified keys are read by
    type, never by presence: a split body has a ``graph`` and a
    ``forceful_relations`` too, but as objects."""
    value = r.get(key)
    return value if isinstance(value, list) else []


def _chunk_labels(chunks: list, forceful: list) -> dict[str, tuple[str, str]]:
    """``chunk_id -> (label, context_id)`` for every chunk the body returned:
    ``1``, ``2``... for ``chunks[]`` and ``R1``, ``R2``... for
    ``forceful_relations[].chunk``, the labels ``llm_prompt`` cites them by.
    First write wins, as on the server: a chunk that is both a result and a
    forceful relation is cited as the result. This is how a graph hop is tied
    to its chunk and context: by ``relation.chunk_id``, never by parsing it."""
    labels: dict[str, tuple[str, str]] = {}
    entries = [(str(i), chunk) for i, chunk in enumerate(chunks, 1)]
    entries += [(f"R{i}", rel.get("chunk") or {}) for i, rel in enumerate(forceful, 1)]
    for label, chunk in entries:
        chunk_id = chunk.get("chunk_id")
        if chunk_id and chunk_id not in labels:
            labels[chunk_id] = (label, chunk.get("context_id") or "")
    return labels


def _hop_chunk(triplet: dict, labels: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    return labels.get((triplet.get("relation") or {}).get("chunk_id") or "")


def _hop_line(triplet: dict, labels: dict[str, tuple[str, str]], *, cite: bool) -> str:
    src = (triplet.get("source") or {}).get("name") or "?"
    predicate = (triplet.get("relation") or {}).get("predicate") or "related to"
    tgt = (triplet.get("target") or {}).get("name") or "?"
    line = f"{src} -> {predicate} -> {tgt}"
    hit = _hop_chunk(triplet, labels) if cite else None
    return f"{line} [{hit[0]}]" if hit else line


def _graph_panels(graph: list, labels: dict[str, tuple[str, str]]) -> list[Panel]:
    """``graph[]`` grouped by ``origin``, the way the split body kept
    ``query_paths`` and ``chunk_relations`` apart.

    Query paths are listed with each hop citing the returned chunk it was
    extracted from, when there is one. Chunk relations are listed under the
    chunk they hang under: every hop's ``relation.chunk_id`` is that chunk.
    A path with no known origin is still shown, in a group of its own, rather
    than guessed into one. ``P`` labels are positions in ``graph[]``, which is
    what ``llm_prompt`` numbers paths by.
    """
    query_rows: list[list[str]] = []
    chunk_rows: list[list[str]] = []
    other_rows: list[list[str]] = []
    for i, path in enumerate(graph, 1):
        if not isinstance(path, dict):
            continue
        triplets = [t for t in path.get("triplets") or [] if isinstance(t, dict)]
        summary = path.get("path_summary") or ""
        origin = path.get("origin")
        if origin == _ORIGIN_CHUNK_RELATION:
            under: list[str] = []
            for triplet in triplets:
                hit = _hop_chunk(triplet, labels)
                cell = f"[{hit[0]}] {hit[1]}".rstrip() if hit else ""
                if cell and cell not in under:
                    under.append(cell)
            hops = "\n".join(_hop_line(t, labels, cite=False) for t in triplets)
            chunk_rows.append([f"P{i}", "\n".join(under), summary, hops])
            continue
        hops = "\n".join(_hop_line(t, labels, cite=True) for t in triplets)
        (query_rows if origin == _ORIGIN_QUERY_PATH else other_rows).append([f"P{i}", summary, hops])

    groups = (
        (query_rows, "query path(s)", ("#", "Path", "Triplets")),
        (chunk_rows, "chunk relation path(s)", ("#", "Chunk", "Path", "Triplets")),
        (other_rows, "path(s) with no known origin", ("#", "Path", "Triplets")),
    )
    return [
        Panel(
            make_table(*columns, rows=rows),
            title=f"[bold cyan]/// Graph: {len(rows)} {what}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )
        for rows, what, columns in groups
        if rows
    ]


def _forceful_relations_panel(forceful: list) -> Panel:
    """``forceful_relations[]``: chunks in the result because the caller
    declared a relation at ingest, with the declared edge (``via``) that
    pulled each one in. ``R`` labels match ``llm_prompt``'s."""
    rows = []
    for i, rel in enumerate(forceful, 1):
        via = rel.get("via") or {}
        chunk = rel.get("chunk") or {}
        rows.append(
            [
                f"R{i}",
                via.get("from") or "",
                via.get("to") or chunk.get("context_id") or "",
                _pct(chunk.get("score")),
                chunk.get("content") or "",
            ]
        )
    return Panel(
        make_table("#", "From", "To", "Score", "Content", rows=rows),
        title=f"[bold cyan]/// Forceful relations: {len(forceful)} chunk(s)[/bold cyan]",
        border_style="cyan",
        padding=(0, 1),
    )


def _format_unified_query_result(r: dict, request_id: str | None = None):
    """The unified structured response (PRO-1618) for a person: ``chunks[]`` as
    panels, ``graph[]`` as path tables grouped by ``origin``,
    ``forceful_relations[]`` as a table of what declared relations pulled in
    (no section when there are none), and the feedback hint. ``llm_prompt`` is
    not shown here: ``--llm`` prints it verbatim."""
    chunks = _list_field(r, "chunks")
    graph = _list_field(r, "graph")
    forceful = [f for f in _list_field(r, "forceful_relations") if isinstance(f, dict)]
    hint = _feedback_hint({"request_id": request_id}) if request_id else ""
    if not chunks and not graph and not forceful:
        return "[dim]No relevant results found.[/dim]" + hint

    parts: list[Any] = [Text(f"  Found {len(chunks)} result(s)", style="bold")]
    for i, chunk in enumerate(chunks, 1):
        parts.append(_unified_chunk_panel(chunk, str(i)))

    parts.extend(_graph_panels(graph, _chunk_labels(chunks, forceful)))

    if forceful:
        parts.append(_forceful_relations_panel(forceful))

    if hint:
        parts.append(Text.from_markup(hint.lstrip("\n")))
    return Group(*parts)


def _print_unified_query(body: dict, request_id: str | None, *, llm: bool) -> None:
    """Print the actual response shape returned for a physical unified database.
    ``--llm`` is the server-built prompt on plain
    stdout (not Rich, which would re-wrap it at the terminal width and read
    bracketed fragments as markup), with the feedback hint on stderr so the
    prompt can be piped; otherwise the structured rendering."""
    unified = _is_unified_query_body(body)
    if get_output_format() == "json":
        if request_id:
            if "request_id" not in body:
                body = {**body, "request_id": request_id}
            elif body["request_id"] != request_id:
                body = {"data": body, "request_id": request_id}
        print_json(body)
        return
    request_id = request_id or body.get("request_id")
    emit_scope_notice()
    if llm:
        prompt = body.get("llm_prompt")
        if not isinstance(prompt, str):
            print_error("Malformed query response: --llm requires a string llm_prompt.")
        typer.echo(prompt)
        if request_id:
            err_console.print(_feedback_hint({"request_id": request_id}).lstrip("\n"))
        return
    console.print(_format_unified_query_result(body, request_id) if unified else _format_query_result(body, request_id))


def _format_query_result(r: dict, request_id: str | None = None):
    unified = _is_unified_query_body(r)
    request_id = request_id if request_id is not None else r.get("request_id")
    if unified:
        # A unified body reached the split path (a server that does not list a
        # database's layout still answers a type-less query on a unified one
        # in the unified shape). Render it as what it is.
        return _format_unified_query_result(r, request_id)
    hint = _feedback_hint({"request_id": request_id})
    chunks = list(r.get("chunks") or [])
    linked_map = r.get("additional_graph_context")
    if not isinstance(linked_map, dict):
        linked_map = r.get("additional_context")
    linked: list[dict] = []
    if isinstance(linked_map, dict):
        for value in linked_map.values():
            if isinstance(value, list):
                linked.extend(chunk for chunk in value if isinstance(chunk, dict))
            elif isinstance(value, dict):
                linked.append(value)
    if not chunks and not linked:
        return "[dim]No relevant results found.[/dim]" + hint

    def chunk_panel(chunk: dict, label: str, border_style: str) -> Panel:
        title_text = chunk.get("source_title", "")
        title_str = f" — {title_text}" if title_text else ""
        content = chunk.get("chunk_content", "") or ""
        preview = content[:300] + "..." if len(content) > 300 else content
        return Panel(
            preview,
            title=f"{label}{title_str}",
            title_align="left",
            border_style=border_style,
            padding=(0, 1),
        )

    panels: list[Any] = []
    for i, chunk in enumerate(chunks, 1):
        score = chunk.get("relevancy_score")
        score_str = f" • {score:.0%}" if score is not None else ""
        panels.append(chunk_panel(chunk, f"[bold]{i}[/bold]{score_str}", "cyan"))
    # Linked chunks reached the response through graph links from the ranked
    # results, not by ranking, so their scores are not comparable to the ranks.
    panels.extend(chunk_panel(chunk, "[dim]linked[/dim]", "dim") for chunk in linked)

    graph = r.get("graph_context") or {}
    query_paths = graph.get("query_paths", []) if isinstance(graph, dict) else []
    if query_paths:
        panels.append(Text(f"  Graph: {len(query_paths)} entity path(s) found.", style="dim"))

    if hint:
        panels.append(Text.from_markup(hint.lstrip("\n")))

    linked_note = f", plus {len(linked)} linked chunk(s)" if linked else ""
    header = Text(f"  Found {len(chunks)} result(s){linked_note}", style="bold")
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
    additional_graph_context: str | None = None,
    query_explicit_relations: bool | None = None,
    query_forceful_relations: bool | None = None,
    titles: list[str] | None = None,
    acl: list[str] | None = None,
    follow_forceful_relations: bool | None = None,
    llm: bool = False,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
    spinner_msg: str = "Searching...",
    kind_implied: bool = False,
) -> None:
    """``kind_implied`` marks a kind the command picked (the deprecated
    ``recall`` aliases), not one the user typed: a unified database has no
    kinds, so it is dropped there instead of refused."""
    if not query.strip():
        print_error("Query cannot be empty.")
    if kind is not None and kind not in VALID_KINDS | {"all"}:
        print_error(f"--type/--kind must be one of: all, knowledge, memory. Got '{kind}'.")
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
    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    wrapper = get_wrapper()
    controls = {
        key: value
        for key, value in {
            "query_explicit_relations": query_explicit_relations,
            "query_forceful_relations": query_forceful_relations,
            "additional_graph_context": additional_graph_context,
        }.items()
        if value is not None
    }

    def run_unified() -> None:
        _refuse_kind_on_unified(None if kind_implied else kind, tid)
        outcome = _execute(
            spinner_msg,
            lambda: wrapper.context.query_unified(
                query=query,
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
                follow_forceful_relations=follow_forceful_relations,
                **controls,
                database=tid,
                collection=stid,
            ),
        )
        body, request_id = outcome if isinstance(outcome, tuple) else (outcome, None)
        _print_unified_query(body, request_id, llm=llm)

    layout = _layout(wrapper, tid)
    if layout == LAYOUT_UNIFIED:
        run_unified()
        return

    if llm and layout == LAYOUT_SPLIT:
        print_error(f"--llm applies to unified databases only; '{tid}' is a split database and has no llm_prompt.")
    if layout == LAYOUT_UNKNOWN and llm:
        # Only a unified database takes these, so the request goes out unified.
        run_unified()
        return

    result = _execute_or_unified(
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
            **controls,
            **(
                {"follow_forceful_relations": follow_forceful_relations}
                if follow_forceful_relations is not None
                else {}
            ),
            titles=clean_titles,
            acl=acl,
            database=tid,
            collection=stid,
        ),
        layout,
        tid,
        run_unified,
    )
    if result is UNIFIED_DONE:
        return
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

    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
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


def _format_ingest_memory(r: dict, text: str):
    success_count = r.get("success_count", 0)
    failed_count = r.get("failed_count", 0)
    preview = text[:80] + "..." if len(text) > 80 else text

    status = "green" if failed_count == 0 else "yellow"
    mark = "✓" if failed_count == 0 else "!"
    lines = [
        f"[{status}]{mark}[/{status}] Memory added ({success_count} success, {failed_count} failed)",
        f'[dim]"{preview}"[/dim]',
    ]
    for item in r.get("results", []):
        # v2 returns `id`; keep `source_id` as a fallback so neither renders "unknown".
        sid = item.get("source_id") or item.get("id", "unknown")
        item_status = item.get("status", "unknown")
        error = item.get("error")
        lines.append(f"[cyan]Source ID:[/cyan] {sid} [dim]({item_status})[/dim]")
        if error:
            lines.append(f"[red]Error:[/red] {error}")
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
    layout: str | None = None,
    on_unified: Callable[[], None] | None = None,
) -> None:
    """``on_unified`` redoes the write in the unified shape when the layout
    was unknown and the database turned out to be unified; without one, the
    refusal is explained instead."""
    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    wrapper = get_wrapper()
    what = "a memory (kind) cannot be written to it"
    layout = _refuse_split_write_on_unified(wrapper, tid, layout, what)

    result = _execute_or_unified(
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
        layout,
        tid,
        on_unified or (lambda: _refuse_split_write(tid, what)),
    )
    if result is UNIFIED_DONE:
        return
    print_result(result, lambda r: _format_ingest_memory(r, text))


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
    layout: str | None = None,
    on_unified: Callable[[], None] | None = None,
) -> None:
    """``on_unified``: see :func:`do_ingest_memory`."""
    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    wrapper = get_wrapper()
    what = "knowledge text (kind) cannot be written to it"
    layout = _refuse_split_write_on_unified(wrapper, tid, layout, what)

    result = _execute_or_unified(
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
        layout,
        tid,
        on_unified or (lambda: _refuse_split_write(tid, what)),
    )
    if result is UNIFIED_DONE:
        return

    def fmt(r: dict):
        preview = text[:80] + "..." if len(text) > 80 else text
        lines = [
            f"[green]✓[/green] Knowledge source uploaded to database [bold]{tid}[/bold]",
            f'[dim]"{preview}"[/dim]',
        ]
        for item in r.get("results", []):
            sid = item.get("source_id") or item.get("id", "unknown")
            lines.append(f"[cyan]Source ID:[/cyan] {sid}")
        return Panel("\n".join(lines), border_style="green", padding=(0, 1))

    print_result(result, fmt)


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


def do_ingest_knowledge_files(
    files: list[str],
    *,
    upsert: bool = False,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
    layout: str | None = None,
) -> None:
    if not files:
        print_error("At least one file path is required.")

    documents = []
    opened = []
    try:
        for fp in files:
            p = Path(fp)
            if not p.exists() or not p.is_file():
                print_error(f"File not found: {fp}")
            if p.stat().st_size == 0:
                print_error(f"File is empty: {fp}")
            fh = p.open("rb")
            opened.append(fh)
            documents.append((p.name, fh, None))

        tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
        wrapper = get_wrapper()
        what = "files are not accepted (text or a conversation only). Extract the text first"
        layout = _refuse_split_write_on_unified(wrapper, tid, layout, what)

        result = _execute_or_unified(
            f"Uploading {len(files)} file(s)...",
            lambda: wrapper.context.ingest_many(
                kind="knowledge",
                documents=documents,
                upsert=upsert,
                database=tid,
                collection=stid,
            ),
            layout,
            tid,
            lambda: _refuse_split_write(tid, what),
        )
    finally:
        for fh in opened:
            fh.close()

    def fmt(r: dict):
        table = Table(show_header=True, header_style="bold cyan", border_style="dim", pad_edge=True, expand=False)
        table.add_column("Source ID")
        table.add_column("Status")
        for item in r.get("results", []):
            sid = item.get("source_id") or item.get("id", "unknown")
            status = _human_status(item.get("status", "processing"))
            style = _status_style(status)
            error = item.get("error")
            status_display = f"[{style}]{status}[/{style}]"
            if error:
                status_display += f" [red]({error})[/red]"
            table.add_row(sid, status_display)
        return Panel(
            table,
            title=f"[bold cyan]/// Uploaded {len(files)} file(s) to '{tid}'[/bold cyan]",
            subtitle="[dim]Run 'hydradb verify' to check processing status[/dim]",
            border_style="green",
            padding=(0, 1),
        )

    print_result(result, fmt)


# ── ingest (unified databases, PRO-1618) ─────────────────────────────────────


def _load_conversation(path: str) -> list[dict[str, Any]]:
    """Read ``--conversation-file``: a JSON list of ``{role, content}``
    turns (the speaker's name is the item's ``user_name``, from --user-name). Every turn is checked here so a bad one is named by index locally
    rather than as ``context[0]`` after a round trip."""
    p = Path(path)
    if not p.is_file():
        print_error(f"Conversation file not found: {path}")
    try:
        turns = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print_error(f"--conversation-file must be a JSON list of {{role, content}} turns: {exc}")
    if not isinstance(turns, list) or not turns:
        print_error("--conversation-file must be a non-empty JSON list of {role, content} turns.")
    clean: list[dict[str, Any]] = []
    for i, turn in enumerate(turns):
        if not isinstance(turn, dict):
            print_error(f"conversation[{i}] must be an object with role and content.")
        role = turn.get("role")
        if not isinstance(role, str) or role not in VALID_ROLES:
            print_error(f"conversation[{i}].role must be one of: {', '.join(sorted(VALID_ROLES))}. Got {role!r}.")
        content = turn.get("content")
        if not isinstance(content, str) or not content.strip():
            print_error(f"conversation[{i}].content must be a non-empty string.")
        if "name" in turn:
            print_error(
                f"conversation[{i}] has a name: a turn is only {{role, content}}. "
                "Pass the user's name once with --user-name instead."
            )
        unknown = sorted(set(turn) - {"role", "content"})
        if unknown:
            print_error(
                f"conversation[{i}] has unknown field(s): {', '.join(unknown)}. Only role and content are accepted."
            )
        clean.append({"role": role, "content": content})
    return clean


def _parse_json_object(raw: str | None, flag: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        print_error(f"{flag} must be a JSON object: {exc}")
    if not isinstance(parsed, dict):
        print_error(f'{flag} must be a JSON object, for example \'{{"team": "support"}}\'.')
    return parsed


def build_context_item(
    *,
    text: str | None = None,
    conversation: list[dict[str, Any]] | None = None,
    context_id: str | None = None,
    title: str | None = None,
    user_name: str | None = None,
    enrich: bool = True,
    instructions: str | None = None,
    happened_at: str | None = None,
    attributes: dict[str, Any] | None = None,
    custom_attributes: dict[str, Any] | None = None,
    category: str | None = None,
    forceful_relations: list[str] | None = None,
    acl: list[str] | None = None,
    upsert: bool = True,
) -> dict[str, Any]:
    """One ``context[]`` item in the contract's exact field names (PRO-1618).

    Exactly one of ``text`` or ``conversation``. Optional fields are omitted
    when unset, never sent as null; ``enrich`` and ``upsert`` are always sent
    because the CLI always has a value for them.
    """
    if (text is None) == (conversation is None):
        print_error("Pass exactly one of --text or --conversation-file.")
    item: dict[str, Any] = {}
    if context_id:
        if len(context_id) > UNIFIED_MAX_CONTEXT_ID_CHARS or "," in context_id:
            print_error(f"--context-id must be at most {UNIFIED_MAX_CONTEXT_ID_CHARS} characters with no commas.")
        item["context_id"] = context_id
    if title:
        if len(title.encode("utf-8")) > UNIFIED_MAX_TITLE_BYTES:
            print_error(f"--title must be at most {UNIFIED_MAX_TITLE_BYTES} bytes.")
        item["title"] = title
    if text is not None:
        item["text"] = text
    else:
        item["conversation"] = conversation
    body = text if text is not None else "".join(turn["content"] for turn in conversation or [])
    if len(body.encode("utf-8")) > UNIFIED_MAX_TEXT_BYTES:
        print_error(
            f"The item is {len(body.encode('utf-8')):,} bytes of text; a unified database takes at most "
            f"{UNIFIED_MAX_TEXT_BYTES:,} per item. Split it into several items."
        )
    if user_name is not None:
        if not user_name.strip():
            print_error("--user-name cannot be empty or whitespace-only.")
        item["user_name"] = user_name
    item["enrich"] = bool(enrich)
    item["upsert"] = bool(upsert)
    if instructions is not None:
        if len(instructions) > UNIFIED_MAX_INSTRUCTIONS_CHARS:
            print_error(f"--instructions must be at most {UNIFIED_MAX_INSTRUCTIONS_CHARS} characters.")
        item["instructions"] = instructions
    if happened_at:
        try:
            valid = bool(_DATE_RE.match(happened_at)) and date.fromisoformat(happened_at) is not None
        except ValueError:
            valid = False
        if not valid:
            print_error(f"--happened-at must be a calendar date in YYYY-MM-DD form, got '{happened_at}'.")
        item["happened_at"] = happened_at
    if attributes is not None:
        item["attributes"] = attributes
    if custom_attributes is not None:
        item["custom_attributes"] = custom_attributes
    if category:
        if category not in VALID_CATEGORIES:
            print_error(f"--category must be one of: {', '.join(sorted(VALID_CATEGORIES))}. Got '{category}'.")
        item["context_category"] = category
    if forceful_relations:
        ids: list[str] = []
        for value in forceful_relations:
            candidate = (value or "").strip()
            if not candidate:
                print_error("--forceful-relation cannot be empty or whitespace-only.")
            if candidate not in ids:
                ids.append(candidate)
        item["forceful_relations"] = {"context_ids": ids}
    if acl is not None:
        item["acl"] = list(acl)
    return item


def _format_ingest_unified(r: dict, item: dict[str, Any]):
    success_count = r.get("success_count", 0)
    failed_count = r.get("failed_count", 0)
    ok = failed_count == 0
    status = "green" if ok else "yellow"
    mark = "✓" if ok else "!"
    if "conversation" in item:
        preview = f"conversation, {len(item['conversation'])} turn(s)"
    else:
        preview = f'"{_preview(item.get("text") or "", 80)}"'
    lines = [
        f"[{status}]{mark}[/{status}] Context queued ({success_count} success, {failed_count} failed)",
        f"[dim]{escape(preview)}[/dim]",
    ]
    for res in r.get("results", []) or []:
        # The 202 names the item's context_id `id`; older servers said `source_id`.
        cid = res.get("id") or res.get("context_id") or res.get("source_id") or "unknown"
        lines.append(f"[cyan]Context ID:[/cyan] {escape(str(cid))} [dim]({res.get('status', 'unknown')})[/dim]")
        if res.get("error"):
            code = f" ({res['error_code']})" if res.get("error_code") else ""
            lines.append(f"[red]Error:[/red] {escape(str(res['error']))}{escape(code)}")
    lines.append("[dim]Poll with 'hydradb verify <context id>'.[/dim]")
    return Panel("\n".join(lines), border_style=status, padding=(0, 1))


def do_ingest_unified(
    *,
    text: str | None = None,
    conversation_file: str | None = None,
    context_id: str | None = None,
    title: str | None = None,
    user_name: str | None = None,
    enrich: bool = True,
    instructions: str | None = None,
    happened_at: str | None = None,
    attributes: str | None = None,
    custom_attributes: str | None = None,
    category: str | None = None,
    forceful_relations: list[str] | None = None,
    acl: list[str] | None = None,
    upsert: bool = True,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
) -> None:
    """Ingest one context item into a UNIFIED database: a JSON ``POST
    /context/ingest`` with the ``context`` list, no ``type``, no multipart."""
    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    if conversation_file and text is not None:
        print_error("Pass exactly one of --text or --conversation-file.")
    conversation = _load_conversation(conversation_file) if conversation_file else None
    item = build_context_item(
        text=text,
        conversation=conversation,
        context_id=context_id,
        title=title,
        user_name=user_name,
        enrich=enrich,
        instructions=instructions,
        happened_at=happened_at,
        attributes=_parse_json_object(attributes, "--attributes"),
        custom_attributes=_parse_json_object(custom_attributes, "--custom-attributes"),
        category=category,
        forceful_relations=forceful_relations,
        acl=acl,
        upsert=upsert,
    )
    wrapper = get_wrapper()

    result = _execute(
        "Ingesting context...",
        lambda: wrapper.context.ingest_context([item], database=tid, collection=stid),
    )
    print_result(result, lambda r: _format_ingest_unified(r, item))
    # A 202 only means accepted: the per-item verdicts are in the body, and a
    # failure among them is a failed ingest. The panel above already printed
    # the server's own error for the row; the exit code is what says the
    # command did not succeed.
    failed_rows = [
        r
        for r in (result.get("results") or [])
        if isinstance(r, dict) and (r.get("error") or r.get("status") in ("failed", "errored"))
    ]
    if (result.get("failed_count") or 0) > 0 or failed_rows:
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
    if acl is None and additional_metadata is None:
        print_error("Nothing to update: pass --acl, --private, --public or --additional-metadata.")

    tid = require_tenant_id(tenant_id)
    wrapper = get_wrapper()
    stid = resolve_sub_tenant_id(sub_tenant_id) or _stored_collection(wrapper, source_id, tid)

    result = _execute(
        "Updating...",
        lambda: wrapper.context.update(
            id=source_id,
            acl=acl,
            additional_metadata=additional_metadata,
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
    kind_implied: bool = False,
) -> None:
    """``kind_implied``: see :func:`do_query`."""
    if kind and kind not in VALID_KINDS:
        print_error(f"--kind must be one of: {', '.join(sorted(VALID_KINDS))}. Got '{kind}'.")
    if page is not None and page < 1:
        print_error(f"--page must be at least 1, got {page}.")
    if page_size is not None and (page_size < 1 or page_size > 100):
        print_error(f"--page-size must be between 1 and 100, got {page_size}.")

    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    wrapper = get_wrapper()
    layout = _layout(wrapper, tid)

    def listing(list_kind: str | None) -> Callable[[], Any]:
        return lambda: wrapper.context.list(
            kind=list_kind, page=page, page_size=page_size, acl=acl, database=tid, collection=stid
        )

    unified_result: list[Any] = []

    def run_unified() -> None:
        # One corpus: no kind is selected and none is sent.
        _refuse_kind_on_unified(None if kind_implied else kind, tid)
        unified_result.append(_execute(spinner_msg, listing(None)))

    if layout == LAYOUT_UNIFIED:
        run_unified()
        result = unified_result[0]
    else:
        result = _execute_or_unified(spinner_msg, listing(kind), layout, tid, run_unified)
        if result is UNIFIED_DONE:
            result = unified_result[0]
    # A unified database has one corpus, so a per-item kind would only mislead.
    show_type = not unified_result

    def fmt(r: dict):
        items = r.get("sources") or r.get("user_memories") or []
        if not items:
            return "[dim]No sources found.[/dim]"
        rows = []
        for i, item in enumerate(items, 1):
            sid = item.get("id") or item.get("memory_id") or item.get("source_id") or "unknown"
            title = item.get("title") or item.get("memory_content") or item.get("content") or item.get("text") or ""
            title = title[:100] + "..." if len(title) > 100 else title
            rows.append([str(i), sid, title, item.get("type", "")] if show_type else [str(i), sid, title])
        columns = ("#", "ID", "Title", "Type") if show_type else ("#", "ID", "Title")
        table = make_table(*columns, rows=rows, title=f"Found {len(items)} item(s)")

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

    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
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


def do_delete(
    ids: list[str],
    *,
    kind: str | None,
    tenant_id: str | None = None,
    sub_tenant_id: str | None = None,
    kind_implied: bool = False,
) -> None:
    """``kind_implied``: see :func:`do_query`."""
    clean_ids = [i.strip() for i in ids if i.strip()]
    if not clean_ids:
        print_error("IDs cannot be empty.")
    if kind is not None and kind not in VALID_KINDS:
        print_error(f"--kind must be one of: {', '.join(sorted(VALID_KINDS))}. Got '{kind}'.")

    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    wrapper = get_wrapper()
    layout = _layout(wrapper, tid)
    unified_result: list[Any] = []

    def run_unified() -> None:
        # One corpus: no kind is selected and none is sent.
        _refuse_kind_on_unified(None if kind_implied else kind, tid)
        unified_result.append(
            _execute(
                "Deleting...", lambda: wrapper.context.delete(ids=clean_ids, kind=None, database=tid, collection=stid)
            )
        )

    if layout == LAYOUT_UNIFIED:
        run_unified()
        result, noun = unified_result[0], "item(s)"
    else:
        # The split default, unchanged: a delete without --kind is a knowledge delete.
        split_kind = kind or "knowledge"
        noun = "memory" if split_kind == "memory" else "knowledge source(s)"
        result = _execute_or_unified(
            "Deleting...",
            lambda: wrapper.context.delete(ids=clean_ids, kind=split_kind, database=tid, collection=stid),
            layout,
            tid,
            run_unified,
        )
        if result is UNIFIED_DONE:
            result, noun = unified_result[0], "item(s)"

    # v2 returns HTTP 200 with {success:false, deleted_count:0} when nothing
    # matched — that is a no-op, not a success. Surface it as an error (non-zero
    # exit, and `{"success":false,"error":…}` in json mode) rather than claiming
    # a deletion that never happened.
    if result.get("success") is False:
        print_error(f"Nothing deleted: no matching {noun} for {', '.join(clean_ids)}.")

    print_result(
        result, lambda r: f"[green]✓[/green] Deleted {len(clean_ids)} {noun} from database [bold]{tid}[/bold]."
    )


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
    if kind and kind not in VALID_KINDS:
        print_error(f"--kind must be one of: {', '.join(sorted(VALID_KINDS))}. Got '{kind}'.")
    if limit is not None and limit < 1:
        print_error(f"--limit must be at least 1, got {limit}.")

    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    wrapper = get_wrapper()
    if _is_unified(wrapper, tid):
        # One corpus: no kind is selected and none is sent.
        _refuse_kind_on_unified(kind, tid)

    result = _execute(
        "Fetching graph relations...",
        lambda: wrapper.context.relations(id=source_id, kind=kind, limit=limit, acl=acl, database=tid, collection=stid),
    )

    def fmt(r: dict):
        relations_list = r.get("relations") or []
        if not relations_list:
            return f"[dim]No graph relations found for source '{source_id}'.[/dim]"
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
            title=f"[bold cyan]/// Relations: {source_id}[/bold cyan]",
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

    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
    wrapper = get_wrapper()
    if _is_unified(wrapper, tid):
        # One corpus: no kind is selected and none is sent.
        _refuse_kind_on_unified(kind, tid)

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

    tid, stid = resolve_context_scope(tenant_id, sub_tenant_id)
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
        table.add_column("Source ID")
        table.add_column("Status")
        statuses = r.get("statuses", r.get("results", []))
        if isinstance(statuses, list):
            for item in statuses:
                fid = item.get("file_id") or item.get("id", "unknown")
                raw_status = item.get("indexing_status") or item.get("status", "unknown")
                label = _human_status(raw_status, item.get("error_code"))
                table.add_row(fid, f"[{_status_style(label)}]{label}[/{_status_style(label)}]")
        return table

    print_result(result, fmt)


# ── database group ───────────────────────────────────────────────────────────


def do_database_create(database: str, layout: str | None = None) -> None:
    if not database.strip():
        print_error("Database ID cannot be empty.")
    if layout and layout not in (LAYOUT_SPLIT, LAYOUT_UNIFIED):
        print_error(f"--type must be '{LAYOUT_SPLIT}' or '{LAYOUT_UNIFIED}'. Got '{layout}'.")

    # is_embeddings_tenant is deliberately not passed. The API treats it as an
    # internal flag: it provisions a raw-embeddings collection *instead of* the
    # knowledge and memory collections, so the resulting database cannot be used
    # by any other command in this CLI (see CHANGELOG 'Removed').
    wrapper = get_wrapper()
    result = _execute(
        "Creating database...",
        lambda: wrapper.databases.create(database=database, layout=layout),
    )
    if layout == LAYOUT_UNIFIED:
        suffix = " (unified: one corpus, no --kind on later commands)"
    elif layout == LAYOUT_SPLIT:
        suffix = " (split: knowledge and memory, selected by --kind)"
    else:
        # No --type: the server picks, and current servers pick unified.
        suffix = " (the server's default layout; 'hydradb database list' shows which)"
    print_result(result, lambda r: f"[green]✓[/green] Database [bold]{database}[/bold] created successfully.{suffix}")


def do_database_delete(database: str) -> None:
    if not database.strip():
        print_error("Database ID cannot be empty.")
    wrapper = get_wrapper()
    result = _execute("Deleting database...", lambda: wrapper.databases.delete(database=database))
    print_result(result, lambda r: f"[green]✓[/green] Database [bold]{database}[/bold] deleted.")


def do_database_list() -> None:
    wrapper = get_wrapper()
    result = _execute("Listing databases...", lambda: wrapper.databases.list())

    def fmt(r: dict):
        ids = r.get("databases") or r.get("tenant_ids") or []
        if not ids:
            return "[dim]No databases found.[/dim]"
        # `details[]` (PRO-1618) carries each database's storage layout; a
        # server that omits it has only split databases.
        layouts = {row.get("database"): row.get("type") for row in (r.get("details") or []) if isinstance(row, dict)}
        rows = [[i, LAYOUT_UNIFIED if layouts.get(i) == LAYOUT_UNIFIED else LAYOUT_SPLIT] for i in ids]
        return make_table("Database ID", "Type", rows=rows, title=f"Found {len(ids)} database(s)")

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
            return f"[dim]No collections found for database '{tid}'.[/dim]"
        # Title goes on the panel, not the table: a Table title is wrapped to the
        # table's own width, which mangles longer database names. The sibling
        # `database` subcommands all use this panel shape.
        return Panel(
            make_table("Collection ID", rows=[[i] for i in ids]),
            title=f"[bold cyan]/// Collections: {tid}[/bold cyan]",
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
            title=f"[bold cyan]/// Database: {tid}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)


def do_database_readiness(tenant_id: str | None = None) -> None:
    tid = require_tenant_id(tenant_id)
    wrapper = get_wrapper()
    result = _execute("Checking readiness...", lambda: wrapper.databases.readiness(database=tid))

    def fmt(r: dict):
        infra = r.get("infra") or {}
        ready = infra.get("ready_for_ingestion") if isinstance(infra, dict) else None
        pairs = [(k, str(v)) for k, v in (infra.items() if isinstance(infra, dict) else [])]
        header = "[green]ready[/green]" if ready else "[yellow]not ready[/yellow]"
        return Panel(
            make_kv_table(pairs) if pairs else header,
            title=f"[bold cyan]/// Readiness: {tid} — {header}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)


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
            title=f"[bold cyan]/// Database: {tid}[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )

    print_result(result, fmt)
