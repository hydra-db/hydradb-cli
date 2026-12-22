"""Graph (BYOG) commands — Cypher over graph collections you own.

``hydradb graph query|collections|load``, plus ``graph database`` and
``graph collection`` for lifecycle management.

This is HydraDB's **graph database** offering, distinct from the memory and
knowledge corpora the other commands address. Nothing crosses between them:
``hydradb query`` cannot see graph data, and ``hydradb graph query`` cannot see
memories. See https://docs.hydradb.com/essentials/v2/graph-collections-byog
"""

from __future__ import annotations

import json
import math
from itertools import groupby
from pathlib import Path
from typing import Any

import typer

from hydradb_cli.cypher import (
    COLLECTION_PATTERN,
    CYPHER_IDENTIFIER,
    MAX_BODY_BYTES,
    body_size,
    rows_to_table,
)
from hydradb_cli.hydra import HydraDBClientError
from hydradb_cli.output import (
    console,
    get_output_format,
    make_table,
    print_error,
    print_json,
    print_success,
    print_warning,
    spinner,
)
from hydradb_cli.utils.common import get_wrapper, handle_api_error

app = typer.Typer(
    help=(
        "[bold]Graph[/bold] (BYOG) — Cypher over graph collections you own.\n\n"
        "Nodes use integer ids, and writes use a small set of Cypher shapes. "
        "See 'hydradb graph query --help'.\n\n"
        "A separate store from memories and knowledge: 'hydradb query' cannot see graph "
        "data, and 'hydradb graph query' cannot see memories."
    ),
    no_args_is_help=True,
)

database_app = typer.Typer(help="Manage [bold]graph databases[/bold].", no_args_is_help=True)
collection_app = typer.Typer(help="Manage [bold]graph collections[/bold].", no_args_is_help=True)
app.add_typer(database_app, name="database")
app.add_typer(collection_app, name="collection")


def _execute(message: str, call):
    """Run a wrapper call under a spinner, translating errors to CLI exits."""
    try:
        with spinner(message):
            return call()
    except HydraDBClientError as e:
        handle_api_error(e)


def _validate_collection(collection: str | None) -> None:
    """Reject an invalid collection name locally, naming the rule.

    The server answers with a bare 400; stating the charset here is the
    difference between a fixable message and a guess.
    """
    if collection is None:
        return
    if not COLLECTION_PATTERN.match(collection):
        print_error(
            f"Invalid collection name '{collection}'. Collection names must match "
            "[A-Za-z0-9][A-Za-z0-9_-]{0,63} — start with a letter or digit, then letters, "
            "digits, underscores or hyphens, up to 64 characters."
        )


def _parse_params(param: list[str] | None, params_json: str | None) -> dict[str, Any]:
    """Build the Cypher parameter map from ``--param k=v`` and/or ``--params-json``.

    Both forms are supported because they serve different callers: ``--param``
    is what a human types, ``--params-json`` is what a script pipes. Values from
    ``--param`` are parsed as JSON when they parse, so ``--param n=3`` is the
    number 3 and ``--param n=Alice`` is the string — without that, every value
    would be a string and numeric comparisons in Cypher would silently match
    nothing.
    """
    params: dict[str, Any] = {}

    if params_json:
        try:
            loaded = json.loads(params_json)
        except json.JSONDecodeError as e:
            print_error(f"--params-json is not valid JSON: {e}")
        if not isinstance(loaded, dict):
            print_error('--params-json must be a JSON object, e.g. \'{"name": "Alice"}\'.')
        params.update(loaded)

    for item in param or []:
        if "=" not in item:
            print_error(f"--param must be key=value, got '{item}'.")
        key, _, raw = item.partition("=")
        key = key.strip()
        if not key:
            print_error(f"--param needs a key before '=', got '{item}'.")
        try:
            params[key] = json.loads(raw)
        except json.JSONDecodeError:
            params[key] = raw

    return params


def _print_rows(rows: list[dict], *, database: str, collection: str) -> None:
    if get_output_format() == "json":
        # The rows verbatim — a jq contract from day one. Deliberately not
        # wrapped in a status envelope: `hydradb graph query ... | jq '.[0].name'`
        # is the obvious thing to type, and it should work.
        print_json(rows)
        return

    if not rows:
        # Zero rows means one of two things and this does not guess which: a
        # read that matched nothing, or a write with no RETURN clause. Naming
        # both keeps a user from re-running a write that already committed
        # because the result "looked empty".
        console.print(
            f"  [dim]0 rows from {database}/{collection}. For a read that means nothing "
            "matched; for a write with no RETURN clause the write has been applied.[/dim]"
        )
        return

    headers, cells = rows_to_table(rows)
    console.print(make_table(*headers, rows=cells))
    console.print(f"  [dim]{len(rows)} row(s) from {database}/{collection}[/dim]")


@app.command(name="query")
def query(
    cypher: str = typer.Argument(metavar="CYPHER", help="The Cypher query to run."),
    param: list[str] | None = typer.Option(
        None, "--param", "-p", help="Query parameter as key=value. Repeatable. Values parse as JSON when they can."
    ),
    params_json: str | None = typer.Option(None, "--params-json", help="Query parameters as a JSON object."),
    database: str | None = typer.Option(None, "--database", "-d", help="Graph database. Uses the default if unset."),
    collection: str | None = typer.Option(None, "--collection", "-c", help="Graph collection."),
) -> None:
    """Run a Cypher query against a graph collection.

    Pass user data through --param rather than building it into the query
    string: parameters are bound safely and keep query plans cacheable.

    Your query is sent verbatim. The server refuses a query it does not
    support with a 400 error, before it changes anything.

    Writes: every node needs an integer id property. Use one-hop edge
    patterns, such as CREATE (:Person {id: 1})-[:KNOWS]->(:Person {id: 2}).
    Upsert nodes with UNWIND $rows AS row MERGE (n {id: row.id})
    SET n:Person, n.name = row.name (one label, set with SET). A node without
    an integer id, CREATE ... RETURN, SET n = $map, SET n += $map and FOREACH
    are refused.

    Reads: nodes(), relationships(), startNode(), endNode(), shortestPath and
    untyped relationships such as (a)--(b) are refused.
    """
    _validate_collection(collection)

    params = _parse_params(param, params_json)
    wrapper = get_wrapper()

    # Measure the body the transport actually sends: `database` and
    # `collection` ride along with the query, so leaving them out lets a payload
    # sitting just under the cap pass locally and be rejected remotely with a
    # 413 — after the whole thing has been uploaded, which is the outcome this
    # check exists to avoid.
    payload = {
        "database": database or wrapper.default_database or "",
        "collection": collection or wrapper.default_graph_collection,
        "query": cypher,
        "params": params,
    }
    if body_size(payload) > MAX_BODY_BYTES:
        print_error(
            f"This request is {body_size(payload) // 1024} KiB, over HydraDB's "
            f"{MAX_BODY_BYTES // 1024} KiB limit. Split it into batches — "
            "'hydradb graph load' chunks a JSON file automatically."
        )

    rows = _execute(
        "Running query...",
        lambda: wrapper.graph.query(query=cypher, params=params, database=database, collection=collection),
    )

    _print_rows(
        rows,
        database=database or wrapper.default_database or "",
        collection=collection or wrapper.default_graph_collection,
    )


@app.command(name="collections")
def collections(
    database: str | None = typer.Option(None, "--database", "-d", help="Graph database. Uses the default if unset."),
) -> None:
    """List the graph collections in a graph database.

    Each collection is an independent graph. A collection is created by its
    first write, so a name missing here has never been written to.
    """
    wrapper = get_wrapper()
    names = _execute("Listing collections...", lambda: wrapper.graph.collections(database=database))

    if get_output_format() == "json":
        print_json({"database": database or wrapper.default_database, "collections": names})
        return

    if not names:
        console.print(
            f"  [dim]No graph collections in {database or wrapper.default_database} yet. "
            "Collections are created by their first write.[/dim]"
        )
        return

    console.print(make_table("Collection", rows=[[name] for name in names]))


def _unsupported_value(value: Any) -> str:
    """Describe a row value that every graph engine refuses or changes, or return ''.

    Every engine refuses an object and a value that is not a finite number,
    and stores an integer outside the 64-bit range as a different number.
    Anything else is sent: the previous engine stores null and lists, which
    the newer engine refuses itself.
    """
    if isinstance(value, dict):
        return "a JSON object"
    if isinstance(value, float) and not math.isfinite(value):
        return "not a finite number"
    if isinstance(value, int) and not -(2**63) <= value < 2**63:
        return "an integer outside the 64-bit range"
    return ""


def _is_whole_number_id(value: Any) -> bool:
    """Whether the newer graph engine accepts the value as a node id."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _group_by_fields(rows: list[dict], key: str) -> list[list[int]]:
    """Group the row indexes so that all rows of a group have the same fields.

    One query sets the same properties on every row it gets, and a property
    that a row does not have is null there, which removes the stored value.

    The last row for a node wins, so a row never joins a group that is sent
    before the group of an earlier row for the same node.
    """
    groups: list[list[int]] = []
    newest: dict[frozenset[str], int] = {}  # fields -> the last group with these fields
    sent_in: dict[Any, int] = {}  # node id -> the group of its latest row
    for i, row in enumerate(rows):
        fields = frozenset(row) - {"id"}
        # A list is a valid id on the previous engine and cannot be a dict key.
        # All list ids share one entry, which only keeps more of the file order.
        node = None if isinstance(row[key], list) else row[key]
        group = newest.get(fields, -1)
        if group < sent_in.get(node, 0):
            group = newest[fields] = len(groups)
            groups.append([])
        groups[group].append(i)
        sent_in[node] = group
    return groups


def _split_over_cap(batch: list[int], sizes: list[int], room: int, chunk: int) -> list[list[int]]:
    """Split a batch that is over the request cap only because of the grouping.

    Grouping can put the wide rows of several file chunks in one batch. A cut
    goes only between file chunks, so a file whose own chunks fit always loads.
    The caller refuses a file chunk that is too large alone.
    """
    parts: list[list[int]] = [[]]
    used = 0
    for _, rows in groupby(batch, key=lambda i: i // chunk):
        piece = list(rows)
        size = sum(sizes[i] for i in piece)
        if parts[-1] and used + size > room:
            parts.append([])
            used = 0
        parts[-1] += piece
        used += size
    return parts


def _whole_number_hint(rows: list[dict], batch: list[int], key: str, loaded: int) -> str | None:
    """Explain a refused batch whose --key values are not all whole numbers."""
    not_whole = [i for i in batch if not _is_whole_number_id(rows[i][key])]
    if not not_whole:
        return None
    shown = ", ".join(str(i) for i in not_whole[:5])
    hint = (
        f"This graph engine needs whole-number ids: every '{key}' value must be a non-negative "
        f"integer. Other values at row index: {shown}{' ...' if len(not_whole) > 5 else ''}."
    )
    if loaded:
        hint += f" {loaded} row(s) were loaded before this batch."
    return hint


@app.command(name="load")
def load(
    file: Path = typer.Argument(help="JSON file: an array of row objects."),
    label: str = typer.Option(..., "--label", "-l", help="Node label to set, e.g. Person. One label per node."),
    key: str = typer.Option(
        ..., "--key", "-k", help="Property that becomes the node id. Must be unique per row. Use whole numbers."
    ),
    chunk: int = typer.Option(500, "--chunk", min=1, help="Rows per request."),
    database: str | None = typer.Option(None, "--database", "-d", help="Graph database. Uses the default if unset."),
    collection: str | None = typer.Option(None, "--collection", "-c", help="Graph collection."),
) -> None:
    """Bulk-load rows from a JSON file into a graph collection.

    Chunks the file into batches that fit inside the 256 KiB request cap and
    the 30s write budget. Each row becomes one node. The --key value becomes
    the node id. The newer graph engine needs it to be a non-negative integer,
    and refuses the load otherwise. The load MERGEs on that id, so you can run
    a load again after it fails part-way.

    A row changes only the fields that it has. Other properties of the node
    stay as they are. Rows with different fields go in separate requests.

    No value may be an object, a NaN or infinity, or an integer outside the
    64-bit range. The command checks the whole file before it sends a row.
    """
    _validate_collection(collection)

    if not file.exists():
        print_error(f"File not found: {file}")
    if not file.is_file():
        # A directory would otherwise fail on read with a message about the
        # directory, not about what the caller asked for.
        print_error(f"Not a regular file: {file}")
    try:
        # UTF-8 explicitly: the file holds JSON, and the locale encoding on a
        # non-UTF-8 machine would turn a valid file into a decode error (or,
        # worse, decode it to the wrong characters).
        rows = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print_error(f"{file} is not valid JSON: {e}")
    except UnicodeDecodeError as e:
        print_error(f"{file} is not UTF-8 text: {e}. Nothing was loaded.")
    except OSError as e:
        print_error(f"Could not read {file}: {e.strerror or e}. Nothing was loaded.")
    if not isinstance(rows, list):
        print_error(f"{file} must contain a JSON array of row objects.")
    if not rows:
        print_error(f"{file} contains no rows.")

    missing = [i for i, row in enumerate(rows) if not isinstance(row, dict) or row.get(key) is None]
    if missing:
        shown = ", ".join(str(i) for i in missing[:5])
        print_error(
            f"Every row must be an object with a non-null value for the merge key '{key}'. "
            f"Missing at row index: {shown}{' ...' if len(missing) > 5 else ''}. Nothing was loaded."
        )

    # Both the label and the merge key are interpolated into the query text —
    # Cypher can bind neither as a parameter — so both must be bare identifiers.
    # This is deliberately NOT COLLECTION_PATTERN: that allows hyphens, which
    # are legal in a collection name and illegal in an identifier, so
    # `--label my-label` passed validation and then failed server-side with
    # "Invalid input '-': expected a label" — a confusing error that reads as a
    # problem with the file rather than with the flag.
    if not CYPHER_IDENTIFIER.match(label):
        print_error(
            f"Invalid label '{label}'. A Cypher label must be letters, digits and underscores "
            "only, starting with a letter or underscore."
        )
    if not CYPHER_IDENTIFIER.match(key):
        print_error(
            f"Invalid merge key '{key}'. A Cypher property name must be letters, digits and "
            "underscores only, starting with a letter or underscore."
        )

    for i, row in enumerate(rows):
        for name, value in row.items():
            problem = _unsupported_value(value)
            if problem:
                print_error(
                    f"Row index {i}, field '{name}': the value is {problem}, which no graph engine "
                    "stores as sent. Flatten an object, or store it as a JSON string. Nothing was loaded."
                )

    # The node id comes from --key. A separate `id` field in the file is not
    # loaded, so say so when it disagrees with the key.
    if key != "id":
        # type() as well as value: in Python True == 1, but they are different ids.
        differs = [
            i
            for i, row in enumerate(rows)
            if "id" in row and (type(row["id"]) is not type(row[key]) or row["id"] != row[key])
        ]
        if differs:
            shown = ", ".join(str(i) for i in differs[:5])
            message = (
                f"Row index {shown}{' ...' if len(differs) > 5 else ''}: the 'id' field differs from "
                f"'{key}'. The node id is the '{key}' value. The 'id' field is not loaded."
            )
            if get_output_format() == "json":
                # JSON mode keeps stdout for the result; the warning goes to stderr.
                typer.echo(f"warning: {message}", err=True)
            else:
                print_warning(message)

    # Every property name is written into the query text, so each one must be
    # a bare identifier, like the label and the key.
    properties: list[str] = [name for name in dict.fromkeys(f for row in rows for f in row) if name != "id"]
    bad = [name for name in properties if not CYPHER_IDENTIFIER.match(name)]
    if bad:
        print_error(
            f"Invalid property name(s): {', '.join(bad[:5])}. A Cypher property name must be "
            "letters, digits and underscores only, starting with a letter or underscore. Nothing was loaded."
        )

    wrapper = get_wrapper()
    separator = len(", ")
    sizes = [body_size(row) + separator for row in rows]
    # The node upsert shape HydraDB accepts: MERGE on the integer id with no
    # label, then set exactly one label and each property by name. HydraDB
    # refuses a label inside MERGE and `SET n += row`.
    batches: list[tuple[str, list[int]]] = []
    oversized = 0
    for group in _group_by_fields(rows, key):
        assignments = "".join(f", n.{name} = row.{name}" for name in properties if name in rows[group[0]])
        cypher = f"UNWIND $rows AS row MERGE (n {{id: row.{key}}}) SET n:{label}{assignments}"
        empty_request = {
            "database": database or wrapper.default_database or "",
            "collection": collection or wrapper.default_graph_collection,
            "query": cypher,
            "params": {"rows": []},
        }
        # The last row has no separator after it.
        room = MAX_BODY_BYTES - body_size(empty_request) + separator
        # Check each file chunk before the group is cut into batches: a cut can
        # go through a file chunk and hide that its rows are over the cap. When
        # every file chunk fits, every batch below fits too.
        oversized += sum(sum(sizes[i] for i in piece) > room for _, piece in groupby(group, key=lambda i: i // chunk))
        for i in range(0, len(group), chunk):
            batches += [(cypher, part) for part in _split_over_cap(group[i : i + chunk], sizes, room, chunk)]

    if oversized:
        print_error(
            f"{oversized} batch(es) exceed the {MAX_BODY_BYTES // 1024} KiB request cap at "
            f"--chunk {chunk}. Nothing was loaded — re-run with a smaller --chunk."
        )

    loaded = 0
    for index, (cypher, batch) in enumerate(batches, 1):
        try:
            with spinner(f"Loading batch {index}/{len(batches)}..."):
                wrapper.graph.query(
                    query=cypher,
                    params={"rows": [rows[r] for r in batch]},
                    database=database,
                    collection=collection,
                )
        except HydraDBClientError as e:
            handle_api_error(e, hint=_whole_number_hint(rows, batch, key, loaded) if e.status_code == 400 else None)
        loaded += len(batch)

    if get_output_format() == "json":
        print_json({"loaded": loaded, "batches": len(batches), "label": label, "key": key})
        return
    print_success(f"Loaded {loaded} row(s) as (:{label}) in {len(batches)} batch(es), merging on '{key}'.")


@database_app.command(name="create")
def database_create(
    database: str = typer.Argument(help="Name of the graph database to create."),
) -> None:
    """Create a graph database. Ready immediately — there is no provisioning wait."""
    wrapper = get_wrapper()
    result = _execute("Creating graph database...", lambda: wrapper.graph.create_database(database=database))

    if get_output_format() == "json":
        print_json(result)
        return
    print_success(
        f"Created graph database '{database}' (status: {result.get('status', 'ready')}). "
        "Collections are created by their first write."
    )


@database_app.command(name="delete")
def database_delete(
    database: str = typer.Argument(help="Name of the graph database to drop."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Drop a graph database and every collection in it. Irreversible."""
    if not yes:
        typer.confirm(
            f"Drop graph database '{database}' and ALL its collections? This cannot be undone.",
            abort=True,
        )

    wrapper = get_wrapper()
    result = _execute("Dropping graph database...", lambda: wrapper.graph.drop_database(database=database))

    if get_output_format() == "json":
        print_json(result)
        return

    dropped = result.get("deleted_collections") or []
    listed = f" Collections removed: {', '.join(dropped)}." if dropped else ""
    if result.get("deleted") is False:
        # A real, different outcome: the database predates BYOG, so only its
        # graph collections went. Reporting a full drop would tell the user
        # something is gone that is still there.
        print_warning(
            f"Dropped the graph collections in '{database}', but NOT the database itself — "
            f"it was created through the standard database API, so remove it with "
            f"'hydradb database delete'.{listed}"
        )
        return
    print_success(f"Dropped graph database '{database}' and everything in it.{listed}")


@collection_app.command(name="delete")
def collection_delete(
    collection: str = typer.Argument(help="Name of the graph collection to drop."),
    database: str | None = typer.Option(None, "--database", "-d", help="Graph database. Uses the default if unset."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Drop one graph collection and all its data. Irreversible.

    The collection leaves the list when the delete succeeds. A very large
    collection can need a retry: the command fails, and the next run continues
    where it stopped. The storage is retained. Do not write to the collection
    while the delete runs: a write at the same time can survive the delete.
    """
    _validate_collection(collection)
    if not yes:
        typer.confirm(f"Drop graph collection '{collection}' and all its data? This cannot be undone.", abort=True)

    wrapper = get_wrapper()
    _execute(
        "Dropping graph collection...",
        lambda: wrapper.graph.drop_collection(collection=collection, database=database),
    )

    if get_output_format() == "json":
        print_json({"database": database or wrapper.default_database, "collection": collection, "dropped": True})
        return
    print_success(
        f"Dropped graph collection '{collection}'. This call is idempotent, so it also "
        "succeeds when the collection did not exist."
    )
