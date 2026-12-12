"""Canonical top-level commands (CONTRACT §3).

These are the names users should adopt: ``hydradb query | ingest | list |
inspect | delete | relations | verify | database … | doctor``. Every legacy
command remains available as a deprecated alias (see the other modules in this
package), and each alias resolves to the same ``_impl`` function these commands
call.
"""

from __future__ import annotations

import json
import sys

import typer
from rich.markup import escape
from rich.panel import Panel

from hydradb_cli.commands import _impl
from hydradb_cli.config import get_full_config
from hydradb_cli.output import console, make_kv_table, print_error, print_json, spinner
from hydradb_cli.utils.common import (
    mask_api_key,
    no_api_key_message,
    read_stdin_safe,
    read_stdin_to_eof,
    resolve_scope_flags,
)

database_app = typer.Typer(help="Manage [bold]databases[/bold] (create, delete, list, collections, stats, readiness).")


def _resolve_text_input(text: str | None) -> str:
    """Resolve memory/knowledge text from ``--text``, ``-`` (stdin), or a pipe."""
    if text == "-":
        # `-t -` is an explicit request for stdin, so wait for the writer to
        # finish however slow it is. A terminal has no piped input to wait for.
        if sys.stdin is None or sys.stdin.isatty():
            print_error(
                "--text - reads piped input, but stdin is a terminal. Pipe the text in "
                "(echo 'note' | hydradb ingest -t -) or pass it with --text 'note'."
            )
        text = read_stdin_to_eof()
        if not text:
            print_error("No input received from stdin.")
    if text is None:
        stdin_data = read_stdin_safe()
        if stdin_data:
            text = stdin_data
        else:
            print_error("No text provided. Use --text 'your text', or pipe it in with --text -.")
    if not text or not text.strip():
        print_error("Text cannot be empty or whitespace-only.")
    return text.strip()


def query(
    query_text: str = typer.Argument(metavar="QUERY", help="Search query."),
    kind: str | None = typer.Option(
        None, "--kind", help="Corpus to query: 'memory', 'knowledge', or 'all'. Omit to search both ('all')."
    ),
    operator: str | None = typer.Option(None, "--operator", help="Keyword operator: 'or', 'and', or 'phrase'."),
    max_results: int = typer.Option(10, "--max-results", "-n", help="Maximum number of results (1-50)."),
    mode: str | None = typer.Option(None, "--mode", "-m", help="Retrieval mode: 'fast' or 'thinking'."),
    alpha: float | None = typer.Option(None, "--alpha", help="Hybrid search alpha (0.0=keyword, 1.0=semantic)."),
    recency_bias: float | None = typer.Option(None, "--recency-bias", help="Preference for newer content (0.0-1.0)."),
    graph_context: bool | None = typer.Option(
        None, "--graph-context/--no-graph-context", help="Include knowledge graph relations."
    ),
    additional_context: str | None = typer.Option(None, "--context", help="Additional context to guide retrieval."),
    titles: list[str] | None = typer.Option(
        None,
        "--title",
        help="Exact document title to search inside; repeat for multiple titles.",
    ),
    acl: list[str] | None = typer.Option(
        None,
        "--acl",
        help="Principals to answer as, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). Restricts results to documents whose access list admits one of them. Omit to search everything the API key can reach.",
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Query knowledge or memories — the single retrieval entry point."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    _impl.do_query(
        query_text,
        kind=kind,
        operator=operator,
        max_results=max_results,
        mode=mode,
        alpha=alpha,
        recency_bias=recency_bias,
        graph_context=graph_context,
        additional_context=additional_context,
        titles=list(titles) if titles else None,
        acl=list(acl) if acl else None,
        tenant_id=tid,
        sub_tenant_id=stid,
    )


def feedback(
    request_id: str = typer.Argument(metavar="REQUEST_ID", help="The request id printed by 'hydradb query'."),
    feedback_text: str | None = typer.Option(
        None, "--feedback", "-f", help="What was right or wrong about the results."
    ),
    rating: str | None = typer.Option(None, "--rating", help="Overall verdict: 'positive', 'negative', or 'neutral'."),
    ground_truth_answer: str | None = typer.Option(
        None, "--ground-truth-answer", help="The answer the query SHOULD have produced."
    ),
    ground_truth_source_id: list[str] | None = typer.Option(
        None,
        "--ground-truth-source-id",
        help="A source id that should have been retrieved, repeatable. Scored as a retrieval judgement.",
    ),
    source: str | None = typer.Option(
        None, "--source", help="Who is reporting: 'user' (default) or 'agent' for scripted runs."
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Report whether a query's results were actually useful."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    _impl.do_feedback(
        request_id,
        feedback=feedback_text,
        rating=rating,
        ground_truth_answer=ground_truth_answer,
        ground_truth_source_ids=list(ground_truth_source_id) if ground_truth_source_id else None,
        source=source,
        tenant_id=tid,
        sub_tenant_id=stid,
    )


def ingest(
    files: list[str] | None = typer.Argument(None, help="Knowledge file path(s) to ingest."),
    kind: str | None = typer.Option(None, "--kind", help="Kind to ingest: 'memory' (default) or 'knowledge'."),
    text: str | None = typer.Option(None, "--text", "-t", help="Text to ingest. Use '-' to read from stdin."),
    title: str | None = typer.Option(None, "--title", help="Optional title."),
    source_id: str | None = typer.Option(None, "--source-id", help="Source identifier."),
    user_name: str | None = typer.Option(None, "--user-name", help="User name (memory only)."),
    infer: bool = typer.Option(
        True,
        "--infer/--no-infer",
        help="Extract insights from the text. --no-infer stores it verbatim. The knowledge graph is built in both cases.",
    ),
    markdown: bool = typer.Option(False, "--markdown", help="Treat text as markdown (memory only)."),
    upsert: bool = typer.Option(
        True,
        "--upsert/--no-upsert",
        help="Update existing items with the same source_id. A file's id comes from its path, so re-ingesting a file replaces it.",
    ),
    root: str | None = typer.Option(
        None,
        "--root",
        help="Directory that file paths are taken relative to, for each file's id and label. Default: the current directory.",
    ),
    acl: list[str] | None = typer.Option(
        None,
        "--acl",
        help="Principal allowed to see the item, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). Knowledge text only. Omit to leave the item unrestricted.",
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Ingest a memory, knowledge text, or knowledge file(s)."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    # Only `knowledge` is matched below; anything else used to fall through to
    # the memory path, so a typo like `--kind knowlegde` stored the text as a
    # memory and reported success. Reject it up front, the way delete does.
    # `is not None`, not truthiness: `--kind ""` (an unset shell variable) must
    # be rejected too, and only omitting the flag keeps the memory default.
    # Stays above the --acl check: a bad kind is not "knowledge", so that check
    # would blame --acl on a memory the user never asked for and hide the typo.
    if kind is not None and kind not in _impl.VALID_KINDS:
        print_error(f"--kind must be one of: {', '.join(sorted(_impl.VALID_KINDS))}. Got '{kind}'.")
    # The API takes an access list only on a knowledge text item. A memory has
    # no ACL field and drops one, and a file upload refuses it.
    if acl and (files or kind != "knowledge"):
        what = "a file" if files else "a memory"
        print_error(
            f"--acl cannot be set on {what} at ingest: the API takes no access list there. Ingest it, then run "
            "'hydradb update <id> --acl ...' with the id it prints. --acl at ingest is for --kind knowledge --text."
        )
    if files:
        # Files are always knowledge sources. Reject every option that would be
        # silently ignored rather than storing the file the wrong way. Only
        # --upsert applies to file ingest.
        if kind == "memory":
            print_error("File arguments are knowledge sources; --kind memory cannot be combined with files.")
        if text or title or source_id or user_name:
            print_error("--text/--title/--source-id/--user-name do not apply to file ingest; pass files only.")
        if markdown:
            print_error("--markdown does not apply to file ingest; pass files only.")
        if not infer:
            print_error("--infer/--no-infer does not apply to file ingest; pass files only.")
        _impl.do_ingest_knowledge_files(files, upsert=upsert, root=root, tenant_id=tid, sub_tenant_id=stid)
        return
    if root:
        print_error("--root applies to file ingest only; pass files with it.")
    if kind == "knowledge":
        if user_name:
            print_error("--user-name applies to memories only; it cannot be combined with --kind knowledge.")
        if markdown:
            print_error("--markdown applies to memories only; it cannot be combined with --kind knowledge.")
        _impl.do_ingest_knowledge_text(
            _resolve_text_input(text),
            title=title,
            source_id=source_id,
            infer=infer,
            upsert=upsert,
            acl=list(acl) if acl else None,
            tenant_id=tid,
            sub_tenant_id=stid,
        )
        return
    _impl.do_ingest_memory(
        _resolve_text_input(text),
        title=title,
        source_id=source_id,
        user_name=user_name,
        infer=infer,
        markdown=markdown,
        upsert=upsert,
        tenant_id=tid,
        sub_tenant_id=stid,
    )


def update(
    source_id: str = typer.Argument(
        metavar="ID", help="ID of the item to change (from 'hydradb list' or 'hydradb ingest')."
    ),
    acl: list[str] | None = typer.Option(
        None,
        "--acl",
        help="Principal allowed to see the item, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). Replaces the item's whole access list.",
    ),
    private: bool = typer.Option(False, "--private", help="Make the item visible to no principal."),
    public: bool = typer.Option(False, "--public", help="Make the item visible to every caller."),
    additional_metadata: str | None = typer.Option(
        None,
        "--additional-metadata",
        help='JSON object to merge into the item\'s additional metadata, e.g. \'{"team": "atlas"}\'.',
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(
        None, "--collection", help="Collection that holds the item. Found for you when it is the default."
    ),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Change who can see an item, or merge into its additional metadata."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    if sum((bool(acl), private, public)) > 1:
        print_error("Pass only one of --acl, --private and --public.")
    principals = list(acl) if acl else [] if private else ["__public__"] if public else None
    extra = None
    if additional_metadata is not None:
        try:
            extra = json.loads(additional_metadata)
        except json.JSONDecodeError as e:
            print_error(f"--additional-metadata is not valid JSON: {e}.")
        if not isinstance(extra, dict):
            print_error('--additional-metadata must be a JSON object, e.g. \'{"team": "atlas"}\'.')
    _impl.do_update(source_id, acl=principals, additional_metadata=extra, tenant_id=tid, sub_tenant_id=stid)


def list_items(
    kind: str | None = typer.Option(
        None, "--kind", help="Filter by kind: 'memory', 'knowledge', or 'all'. Omit to list both ('all')."
    ),
    page: int | None = typer.Option(None, "--page", help="Page number (1-indexed)."),
    page_size: int | None = typer.Option(None, "--page-size", help="Items per page (1-100)."),
    acl: list[str] | None = typer.Option(
        None,
        "--acl",
        help="Principals to answer as, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). Restricts results to documents whose access list admits one of them. Omit to search everything the API key can reach.",
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """List ingested sources and memories."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    _impl.do_list(
        kind=kind, page=page, page_size=page_size, acl=list(acl) if acl else None, tenant_id=tid, sub_tenant_id=stid
    )


def inspect(
    source_id: str = typer.Argument(help="Source ID to inspect."),
    mode: str = typer.Option("content", "--mode", help="Fetch mode: 'content', 'url', or 'both'."),
    acl: list[str] | None = typer.Option(
        None,
        "--acl",
        help="Principals to answer as, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). Restricts results to documents whose access list admits one of them. Omit to search everything the API key can reach.",
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Inspect a source's content by its ID."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    _impl.do_inspect(source_id, mode=mode, acl=list(acl) if acl else None, tenant_id=tid, sub_tenant_id=stid)


def delete(
    ids: list[str] = typer.Argument(help="One or more IDs to delete."),
    kind: str | None = typer.Option(
        None,
        "--kind",
        help="Kind to delete: 'memory' or 'knowledge'. Omit to find it from the ids; an id stored as both kinds needs --kind.",
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
    confirm: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Delete memories or knowledge sources by ID."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    clean_ids = [i.strip() for i in ids if i.strip()]
    if not clean_ids:
        print_error("At least one ID is required.")
    if not confirm:
        typer.confirm(f"Delete {len(clean_ids)} item(s)? This action is irreversible.", abort=True)
    _impl.do_delete(clean_ids, kind=kind, tenant_id=tid, sub_tenant_id=stid)


def relations(
    source_id: str = typer.Argument(help="Source ID to fetch graph relations for."),
    kind: str | None = typer.Option(
        None, "--kind", help="Corpus: 'memory', 'knowledge', or 'all'. Omit to check both ('all')."
    ),
    limit: int | None = typer.Option(None, "--limit", help="Maximum number of relations to return."),
    acl: list[str] | None = typer.Option(
        None,
        "--acl",
        help="Principals to answer as, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). Restricts results to documents whose access list admits one of them. Omit to search everything the API key can reach.",
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Fetch knowledge-graph relations for a source."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    _impl.do_relations(
        source_id, kind=kind, limit=limit, acl=list(acl) if acl else None, tenant_id=tid, sub_tenant_id=stid
    )


def subgraph(
    source_id: str = typer.Argument(help="Item ID to start from (from 'hydradb query' or 'hydradb list')."),
    kind: str | None = typer.Option(None, "--kind", help="Corpus: 'knowledge' (default) or 'memory'."),
    depth: int | None = typer.Option(None, "--depth", help="Hops to traverse (1–10; server default 5)."),
    max_sources: int | None = typer.Option(None, "--max-sources", help="Cap on members returned (server default 200)."),
    acl: list[str] | None = typer.Option(
        None,
        "--acl",
        help="Principals to answer as, repeatable (--acl alice@corp.com --acl 'group:google:eng@corp.com'). The subgraph contains only items those principals may see. Omit to search everything the API key can reach.",
    ),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Everything connected to one item: its thread, replies, parents, children, links."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    _impl.do_subgraph(
        source_id,
        kind=kind,
        depth=depth,
        max_sources=max_sources,
        acl=list(acl) if acl else None,
        tenant_id=tid,
        sub_tenant_id=stid,
    )


def verify(
    ids: list[str] = typer.Argument(help="One or more source IDs to check."),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if not specified."),
    collection: str | None = typer.Option(None, "--collection", help="Collection."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
) -> None:
    """Check per-source ingestion status (indexing progress)."""
    tid, stid = resolve_scope_flags(database, collection, tenant_id, sub_tenant_id)
    _impl.do_ingestion_status(ids, tenant_id=tid, sub_tenant_id=stid)


def doctor() -> None:
    """Check local config and API reachability."""
    cfg = get_full_config()
    api_key = cfg.get("api_key")

    reachable: bool | None = None
    detail = ""
    if api_key and cfg.get("tenant_id"):
        try:
            with spinner("Checking API reachability..."):
                _impl.get_wrapper().databases.readiness()
            reachable = True
        except Exception as e:  # noqa: BLE001 - doctor reports, never raises
            reachable = False
            detail = str(e)

    from hydradb_cli.output import get_output_format

    if get_output_format() == "json":
        safe = dict(cfg)
        if safe.get("api_key"):
            safe["api_key"] = mask_api_key(api_key)
        safe["reachable"] = reachable
        if not api_key:
            safe["next_steps"] = no_api_key_message()
        print_json(safe)
        if reachable is False:
            print_error(f"Health check failed: {detail}")
        return

    pairs: list[tuple[str, str]] = []
    pairs.append(
        (
            "API Key",
            f"{mask_api_key(api_key)} [dim]({cfg['api_key_source']})[/dim]" if api_key else "[dim]Not configured[/dim]",
        )
    )
    database = cfg.get("tenant_id")
    pairs.append(
        (
            "Database",
            # escape(): an env value such as "x[/red]" is text, not Rich markup.
            f"{escape(database)} [dim]({cfg['database_source']})[/dim]" if database else "[dim]Not configured[/dim]",
        )
    )
    if cfg.get("sub_tenant_id"):
        pairs.append(("Collection", cfg["sub_tenant_id"]))
    pairs.append(("Base URL", cfg["base_url"]))
    if reachable is True:
        pairs.append(("Reachable", "[green]yes[/green]"))
    elif reachable is False:
        pairs.append(("Reachable", f"[red]no[/red] [dim]({detail})[/dim]"))
    else:
        pairs.append(("Reachable", "[dim]not checked (configure API key + database)[/dim]"))

    console.print(
        Panel(make_kv_table(pairs), title="[bold cyan]/// Doctor[/bold cyan]", border_style="cyan", padding=(0, 1))
    )
    if not api_key:
        console.print(escape(no_api_key_message()))
    # A failed check must fail the command, so scripts and CI do not read a broken setup as healthy.
    if reachable is False:
        print_error(f"Health check failed: {detail}")


# ── database sub-commands ────────────────────────────────────────────────────


@database_app.command("create")
def database_create(
    database: str = typer.Argument(help="Unique database identifier."),
) -> None:
    """Create a new database."""
    _impl.do_database_create(database)


@database_app.command("delete")
def database_delete(
    database: str = typer.Argument(help="Database ID to delete."),
    confirm: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Delete a database and all its data. This action is irreversible."""
    if not confirm:
        typer.confirm(f"Delete database '{database}' and ALL its data?", abort=True)
    _impl.do_database_delete(database)


@database_app.command("list")
def database_list() -> None:
    """List all databases for the authenticated user."""
    _impl.do_database_list()


@database_app.command("collections")
def database_collections(
    tenant_id_arg: str | None = typer.Argument(None, metavar="DATABASE", help="Database. Uses default if omitted."),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if omitted."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
) -> None:
    """List collections for a database."""
    db, _ = resolve_scope_flags(database, None, tenant_id, None)
    _impl.do_database_collections(db or tenant_id_arg)


@database_app.command("delete-collection")
def database_delete_collection(
    collection_arg: str | None = typer.Argument(None, metavar="COLLECTION", help="Collection to delete."),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if omitted."),
    collection: str | None = typer.Option(None, "--collection", "-c", help="Collection to delete."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    sub_tenant_id: str | None = typer.Option(None, "--sub-tenant-id", hidden=True),
    confirm: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Delete one collection and all its data. The database is left intact.

    This action is irreversible: knowledge, memories, embeddings, graph nodes
    and stored objects for the collection are permanently removed. Sibling
    collections in the same database are untouched.
    """
    db, coll = resolve_scope_flags(database, collection or collection_arg, tenant_id, sub_tenant_id)
    target = coll or collection_arg
    if not (target or "").strip():
        print_error("Collection is required. Pass it as an argument or with --collection.")
    if not confirm:
        typer.confirm(
            f"Delete collection '{target}' and ALL its data? The database is kept.",
            abort=True,
        )
    _impl.do_database_delete_collection(db, target)


@database_app.command("stats")
def database_stats(
    tenant_id_arg: str | None = typer.Argument(None, metavar="DATABASE", help="Database. Uses default if omitted."),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if omitted."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
) -> None:
    """Show row-count statistics for a database."""
    db, _ = resolve_scope_flags(database, None, tenant_id, None)
    _impl.do_database_stats(db or tenant_id_arg)


@database_app.command("readiness")
def database_readiness(
    tenant_id_arg: str | None = typer.Argument(None, metavar="DATABASE", help="Database. Uses default if omitted."),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if omitted."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
    wait: bool = typer.Option(False, "--wait", help="Wait until the database is ready instead of checking once."),
    timeout: float = typer.Option(300.0, "--timeout", help="With --wait: give up after this many seconds."),
) -> None:
    """Check whether a database is provisioned and ready for ingestion.

    Exits 0 when ready and 3 when not ready (after --timeout with --wait).
    """
    db, _ = resolve_scope_flags(database, None, tenant_id, None)
    _impl.do_database_readiness(db or tenant_id_arg, wait=wait, timeout=timeout)


@database_app.command("monitor")
def database_monitor(
    tenant_id_arg: str | None = typer.Argument(None, metavar="DATABASE", help="Database. Uses default if omitted."),
    database: str | None = typer.Option(None, "--database", "-d", help="Database. Uses default if omitted."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", hidden=True),
) -> None:
    """Merged database stats + readiness."""
    db, _ = resolve_scope_flags(database, None, tenant_id, None)
    _impl.do_database_monitor(db or tenant_id_arg)
