"""Integration tests for the ``hydradb graph`` (BYOG) commands.

Commands reach the graph endpoints through ``wrapper.graph``; these patch the
``get_wrapper`` seam the graph module imports, so no HTTP happens. The guards
that matter most are the ones that stop a request being made at all, so most of
these assert on what was NOT called.
"""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

import hydradb_cli.config
import hydradb_cli.output
from hydradb_cli.config import save_config
from hydradb_cli.cypher import MAX_BODY_BYTES, body_size
from hydradb_cli.hydra import HydraDB, HydraDBClientError
from hydradb_cli.main import app

runner = CliRunner()

_HYDRA_ENV_VARS = (
    "HYDRADB_API_KEY",
    "HYDRADB_DATABASE",
    "HYDRADB_COLLECTION",
    "HYDRADB_ACL",
    "HYDRADB_GRAPH_COLLECTION",
    "HYDRADB_BASE_URL",
    "HYDRADB_OUTPUT",
    "HYDRADB_TENANT_ID",
    "HYDRADB_SUB_TENANT_ID",
    "HYDRA_DB_API_KEY",
    "HYDRA_DB_TENANT_ID",
    "HYDRA_DB_SUB_TENANT_ID",
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_WIDE = {"COLUMNS": "200", "TERM": "dumb", "NO_COLOR": "1"}


@pytest.fixture(autouse=True)
def clean_config(tmp_path, monkeypatch):
    config_dir = tmp_path / ".hydradb"
    monkeypatch.setattr("hydradb_cli.config.CONFIG_DIR", config_dir)
    monkeypatch.setattr("hydradb_cli.config.CONFIG_FILE", config_dir / "config.json")
    for var in _HYDRA_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    hydradb_cli.output._warned_deprecations.clear()
    hydradb_cli.config._warned_env_aliases.clear()
    yield


def _auth():
    save_config(api_key="test-key-abcdef1234567890", tenant_id="t1")


def _wrapper(rows=None, collections=None, drop_database=None):
    w = MagicMock()
    w.default_database = "t1"
    w.default_graph_collection = "default"
    w.graph.query.return_value = rows if rows is not None else []
    w.graph.collections.return_value = collections if collections is not None else []
    w.graph.create_database.return_value = {"database": "g1", "status": "ready"}
    w.graph.drop_collection.return_value = {}
    w.graph.drop_database.return_value = (
        drop_database if drop_database is not None else {"deleted": True, "deleted_collections": ["c1"]}
    )
    return w


def _patch(w):
    return patch("hydradb_cli.commands.graph.get_wrapper", return_value=w)


def _text(result) -> str:
    return re.sub(r"\s+", " ", _ANSI_RE.sub("", result.output))


# ── the client does not judge the query ─────────────────────────────────────


def test_a_write_is_sent_like_any_other_query():
    _auth()
    w = _wrapper(rows=[])
    with _patch(w):
        result = runner.invoke(app, ["graph", "query", "CREATE (n:Person)"], env=_WIDE)

    assert result.exit_code == 0
    w.graph.query.assert_called_once()


def test_a_rejected_construct_is_sent_to_the_server_verbatim():
    """The server rejects these before executing anything, and says why.

    Verified live: a query mixing CREATE with a procedure call left the node
    count unchanged. Pre-judging it here would only duplicate that ruling, and
    could refuse a query HydraDB would have run.
    """
    _auth()
    w = _wrapper(rows=[])
    with _patch(w):
        result = runner.invoke(app, ["graph", "query", "CALL db.labels()"], env=_WIDE)

    assert result.exit_code == 0
    assert w.graph.query.call_args.kwargs["query"] == "CALL db.labels()"


def test_there_is_no_read_only_flag():
    """Read-only would require classifying Cypher client-side — a heuristic.

    Offering it invites trust in a guarantee it cannot make.
    """
    result = runner.invoke(app, ["graph", "query", "--help"], env=_WIDE)
    assert "--read-only" not in _text(result)


def test_invalid_collection_name_is_rejected_before_the_network():
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "query", "MATCH (n) RETURN n", "--collection", "bad name"], env=_WIDE)

    assert result.exit_code == 1
    # The rule is named, not just the rejection.
    assert "A-Za-z0-9" in _text(result)
    w.graph.query.assert_not_called()


# ── parameters ───────────────────────────────────────────────────────────────


def test_params_parse_as_json_when_they_can():
    """`--param n=3` must be the number 3, not the string "3".

    Without this, every value would be a string and a numeric comparison in
    Cypher would silently match nothing.
    """
    _auth()
    w = _wrapper(rows=[])
    with _patch(w):
        runner.invoke(
            app,
            [
                "graph",
                "query",
                "MATCH (n) WHERE n.age = $age AND n.name = $name RETURN n",
                "--param",
                "age=3",
                "--param",
                "name=Alice",
            ],
            env=_WIDE,
        )

    params = w.graph.query.call_args.kwargs["params"]
    assert params == {"age": 3, "name": "Alice"}


def test_params_json_is_merged():
    _auth()
    w = _wrapper(rows=[])
    with _patch(w):
        runner.invoke(
            app,
            ["graph", "query", "MATCH (n) RETURN n", "--params-json", '{"a": 1, "b": [1,2]}'],
            env=_WIDE,
        )

    assert w.graph.query.call_args.kwargs["params"] == {"a": 1, "b": [1, 2]}


def test_malformed_params_json_is_rejected():
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "query", "MATCH (n) RETURN n", "--params-json", "{oops"], env=_WIDE)

    assert result.exit_code == 1
    w.graph.query.assert_not_called()


def test_param_without_equals_is_rejected():
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "query", "MATCH (n) RETURN n", "--param", "oops"], env=_WIDE)

    assert result.exit_code == 1
    w.graph.query.assert_not_called()


# ── output ───────────────────────────────────────────────────────────────────


def test_json_output_is_the_rows_verbatim():
    """`hydradb graph query ... | jq '.[0].name'` should just work."""
    _auth()
    w = _wrapper(rows=[{"name": "Alice"}, {"name": "Bob"}])
    with _patch(w):
        result = runner.invoke(app, ["--output", "json", "graph", "query", "MATCH (n) RETURN n"], env=_WIDE)

    assert result.exit_code == 0
    assert json.loads(result.output) == [{"name": "Alice"}, {"name": "Bob"}]


def test_nodes_render_readably_in_human_output():
    _auth()
    w = _wrapper(rows=[{"p": {"id": 0, "labels": ["Person"], "name": "Alice"}}])
    with _patch(w):
        result = runner.invoke(app, ["graph", "query", "MATCH (p) RETURN p"], env=_WIDE)

    assert "(:Person {name: Alice})" in _text(result)


def test_an_empty_result_names_both_readings_rather_than_guessing():
    """Zero rows is a read that matched nothing OR a write with no RETURN.

    Telling them apart would mean lexing the Cypher, which this client no
    longer does. Naming both is enough to stop a user re-running a committed
    write because the result looked empty.
    """
    _auth()
    w = _wrapper(rows=[])
    with _patch(w):
        result = runner.invoke(app, ["graph", "query", "MATCH (n:Person) SET n.seen = true"], env=_WIDE)

    assert result.exit_code == 0
    text = _text(result)
    assert "0 rows" in text
    assert "nothing matched" in text
    assert "has been applied" in text


# ── collections and lifecycle ────────────────────────────────────────────────


def test_collections_lists_names():
    _auth()
    w = _wrapper(collections=["contacts", "orgs"])
    with _patch(w):
        result = runner.invoke(app, ["graph", "collections"], env=_WIDE)

    assert "contacts" in _text(result)
    assert "orgs" in _text(result)


def test_no_collections_explains_that_writes_create_them():
    _auth()
    w = _wrapper(collections=[])
    with _patch(w):
        result = runner.invoke(app, ["graph", "collections"], env=_WIDE)

    assert "first write" in _text(result)


def test_database_create_reports_readiness():
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "database", "create", "g1"], env=_WIDE)

    assert result.exit_code == 0
    w.graph.create_database.assert_called_once_with(database="g1")


def test_database_delete_requires_confirmation():
    _auth()
    w = _wrapper()
    with _patch(w):
        # Empty stdin means the confirm prompt is declined.
        result = runner.invoke(app, ["graph", "database", "delete", "g1"], input="\n", env=_WIDE)

    assert result.exit_code != 0
    w.graph.drop_database.assert_not_called()


def test_database_delete_proceeds_with_yes():
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "database", "delete", "g1", "--yes"], env=_WIDE)

    assert result.exit_code == 0
    w.graph.drop_database.assert_called_once_with(database="g1")


def test_partial_drop_is_not_reported_as_a_full_one():
    """`deleted: False` means only the collections went — the database remains.

    Reporting a full drop would tell the user something is gone that is not.
    """
    _auth()
    w = _wrapper(drop_database={"deleted": False, "deleted_collections": ["contacts"]})
    with _patch(w):
        result = runner.invoke(app, ["graph", "database", "delete", "g1", "--yes"], env=_WIDE)

    text = _text(result)
    assert "NOT the database itself" in text
    assert "contacts" in text


def test_collection_delete_requires_confirmation():
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "collection", "delete", "c1"], input="\n", env=_WIDE)

    assert result.exit_code != 0
    w.graph.drop_collection.assert_not_called()


# ── bulk load ────────────────────────────────────────────────────────────────


def test_load_chunks_and_merges(tmp_path):
    _auth()
    rows = [{"ext_id": i, "name": f"U{i}"} for i in range(250)]
    path = tmp_path / "rows.json"
    path.write_text(json.dumps(rows))

    w = _wrapper(rows=[])
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "Person", "--key", "ext_id", "--chunk", "100"],
            env=_WIDE,
        )

    assert result.exit_code == 0
    assert w.graph.query.call_count == 3  # 100 + 100 + 50
    # MERGE on the integer id with no label, then SET one label and each
    # property: the only node upsert shape HydraDB accepts. Re-runnable.
    assert w.graph.query.call_args.kwargs["query"] == (
        "UNWIND $rows AS row MERGE (n {id: row.ext_id}) SET n:Person, n.ext_id = row.ext_id, n.name = row.name"
    )


def _load(tmp_path, rows, key="ext_id", error=None, chunk=500):
    """Run `graph load` on rows with a mocked wrapper; return (result, wrapper).

    ``error`` is raised by the wrapper's query call, as the API refusing it.
    """
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps(rows))
    w = _wrapper()
    if error is not None:
        w.graph.query.side_effect = error
    args = ["graph", "load", str(path), "--label", "Person", "--key", key, "--chunk", str(chunk)]
    with _patch(w):
        result = runner.invoke(app, args, env=_WIDE)
    return result, w


@pytest.mark.parametrize("value", ["L7", 7.5, True, -5, ["a"]])
def test_load_sends_a_merge_key_that_is_not_a_whole_number(tmp_path, value):
    """The previous graph engine stores these as ids, so the API decides, not the CLI."""
    result, w = _load(tmp_path, [{"ext_id": 1}, {"ext_id": value}])

    assert result.exit_code == 0, result.output
    assert w.graph.query.call_args.kwargs["params"] == {"rows": [{"ext_id": 1}, {"ext_id": value}]}


_STAGING_REFUSAL = (
    "query failed: run the query engine Cypher: Neo.ClientError.Statement.InvalidSyntax "
    "(OpenCypher query is not supported yet: UNWIND row 0 field ext_id must be a non-negative integer)"
)


def test_load_hints_at_whole_number_ids_when_the_api_refuses_a_string_key(tmp_path):
    result, w = _load(
        tmp_path, [{"ext_id": "L1"}, {"ext_id": 2}, {"ext_id": "L3"}], error=HydraDBClientError(400, _STAGING_REFUSAL)
    )

    assert result.exit_code == 1
    text = _text(result)
    assert "HTTP 400" in text
    assert "field ext_id must be a non-negative integer" in text
    assert "This graph engine needs whole-number ids" in text
    assert "Other values at row index: 0, 2." in text
    assert "were loaded" not in text
    w.graph.query.assert_called_once()


def test_load_hint_names_the_rows_loaded_before_the_refused_batch(tmp_path):
    rows = [{"ext_id": 1}, {"ext_id": 2}, {"ext_id": "L3"}]
    error = HydraDBClientError(400, _STAGING_REFUSAL)
    result, w = _load(tmp_path, rows, chunk=2, error=[[], error])

    assert result.exit_code == 1
    text = _text(result)
    assert "Other values at row index: 2." in text
    assert "2 row(s) were loaded before this batch." in text
    assert w.graph.query.call_count == 2


def test_load_gives_no_id_hint_when_every_key_is_a_whole_number(tmp_path):
    result, _ = _load(tmp_path, [{"ext_id": 1}], error=HydraDBClientError(400, "UNWIND row 0 field x must be scalar"))

    assert result.exit_code == 1
    assert "must be scalar" in _text(result)
    assert "whole-number" not in _text(result)


def test_load_gives_no_id_hint_on_an_error_that_is_not_a_refusal(tmp_path):
    result, _ = _load(tmp_path, [{"ext_id": "L1"}], error=HydraDBClientError(500, "internal error"))

    assert result.exit_code == 1
    assert "HTTP 500" in _text(result)
    assert "whole-number" not in _text(result)


def _sent(w):
    """Each request of a load, as (query, rows)."""
    return [(c.kwargs["query"], c.kwargs["params"]["rows"]) for c in w.graph.query.call_args_list]


_ANN = {"ext_id": 1, "email": "ann@new.com"}
_BOB = {"ext_id": 2, "age": 31}
_UPSERT = "UNWIND $rows AS row MERGE (n {id: row.ext_id}) SET n:Person, n.ext_id = row.ext_id"


@pytest.mark.parametrize("chunk", [1, 500])
@pytest.mark.parametrize("reverse", [False, True])
def test_load_sets_only_the_fields_that_a_row_has(tmp_path, reverse, chunk):
    """A field that the query sets and a row does not have is null, and null removes the stored property."""
    want = [(f"{_UPSERT}, n.email = row.email", [_ANN]), (f"{_UPSERT}, n.age = row.age", [_BOB])]
    if reverse:
        want.reverse()
    result, w = _load(tmp_path, [rows[0] for _, rows in want], chunk=chunk)

    assert result.exit_code == 0, result.output
    assert _sent(w) == want
    assert "Loaded 2 row(s) as (:Person) in 2 batch(es)" in _text(result)


def test_load_builds_each_query_from_its_own_fields_only(tmp_path):
    """When every row has its own field, a scan of all the file's fields for each query is quadratic."""
    lookups = 0

    class Row(dict):
        def __contains__(self, name):
            nonlocal lookups
            lookups += 1
            return super().__contains__(name)

    rows = [Row({"ext_id": i, f"f{i}": i}) for i in range(300)]
    with patch("hydradb_cli.commands.graph.json.loads", return_value=rows):
        result, w = _load(tmp_path, rows)

    assert result.exit_code == 0, result.output
    assert _sent(w) == [(f"{_UPSERT}, n.f{i} = row.f{i}", [row]) for i, row in enumerate(rows)]
    assert lookups <= 5 * len(rows)


@pytest.mark.parametrize("key", ["ext_id", "id"])
def test_load_sets_the_fields_of_a_group_in_the_order_of_its_first_row(tmp_path, key):
    """The `id` field is never set, and a custom key is stored as a property too."""
    rows = [{key: 1, "a": 1}, {"c": 2, key: 2, "id": 2, "b": 2}, {"b": 3, "c": 3, key: 3}]
    result, w = _load(tmp_path, rows, key=key)

    assert result.exit_code == 0, result.output
    start = f"UNWIND $rows AS row MERGE (n {{id: row.{key}}}) SET n:Person"
    stored_key = "" if key == "id" else ", n.ext_id = row.ext_id"
    assert _sent(w) == [
        (f"{start}{stored_key}, n.a = row.a", [rows[0]]),
        (f"{start}, n.c = row.c{stored_key}, n.b = row.b", [rows[1], rows[2]]),
    ]


def test_load_checks_the_field_names_of_every_row_before_sending_any(tmp_path):
    """A field name goes into the query text, also when only the last row has it."""
    result, w = _load(tmp_path, [{"ext_id": 1, "a": 1}, {"ext_id": 2, "a": 1}, {"ext_id": 3, "a b": 1}])

    assert result.exit_code == 1
    assert "Invalid property name(s): a b." in _text(result)
    w.graph.query.assert_not_called()


def test_load_keeps_a_null_that_is_written_in_the_file(tmp_path):
    """An explicit null still removes that property, and only from its own row."""
    rows = [{"ext_id": 1, "age": None}, {"ext_id": 2, "email": "b"}, {"ext_id": 3, "age": 5}]
    result, w = _load(tmp_path, rows)

    assert result.exit_code == 0, result.output
    assert _sent(w) == [
        (f"{_UPSERT}, n.age = row.age", [rows[0], rows[2]]),
        (f"{_UPSERT}, n.email = row.email", [rows[1]]),
    ]


def test_load_puts_rows_with_the_same_fields_in_one_request(tmp_path):
    """Field order and a separate `id` field, which is not loaded, do not split a request."""
    rows = [{"ext_id": 1, "a": 1, "b": 1}, {"ext_id": 2, "a": 2}, {"b": 3, "a": 3, "ext_id": 3, "id": 3}]
    result, w = _load(tmp_path, rows)

    assert result.exit_code == 0, result.output
    assert [sent for _, sent in _sent(w)] == [[rows[0], rows[2]], [rows[1]]]


@pytest.mark.parametrize("node", [1, "a", ["a"]])
def test_load_sends_rows_for_the_same_node_in_file_order(tmp_path, node):
    """The last row for a node wins, so a later row must not join an earlier request."""
    rows = [{"ext_id": node, "a": 1}, {"ext_id": node, "a": 2, "b": 2}, {"ext_id": node, "a": 3}]
    result, w = _load(tmp_path, rows)

    assert result.exit_code == 0, result.output
    assert [sent for _, sent in _sent(w)] == [[rows[0]], [rows[1]], [rows[2]]]


def test_load_hint_names_file_rows_when_the_fields_differ(tmp_path):
    """Requests do not follow file order here, so the hint must not say "the first N rows"."""
    rows = [{"ext_id": 1, "a": 1}, {"ext_id": "L2", "b": 1}, {"ext_id": 3, "a": 1}]
    result, _ = _load(tmp_path, rows, error=[[], HydraDBClientError(400, _STAGING_REFUSAL)])

    assert result.exit_code == 1
    text = _text(result)
    assert "Other values at row index: 1." in text
    assert "2 row(s) were loaded before this batch." in text


@pytest.mark.parametrize("value", [None, ["x", "y"]])
def test_load_sends_a_null_or_list_value(tmp_path, value):
    """The previous engine stores both; the newer engine refuses them itself."""
    result, w = _load(tmp_path, [{"ext_id": 1, "tags": value}])

    assert result.exit_code == 0, result.output
    w.graph.query.assert_called_once()


@pytest.mark.parametrize(
    ("value", "kind"),
    [({"a": 1}, "a JSON object"), (2**63, "64-bit range"), (float("nan"), "not a finite number")],
)
def test_load_rejects_a_value_every_engine_refuses_or_changes(tmp_path, value, kind):
    """Every engine refuses an object and NaN, and stores a wider integer as another number."""
    result, w = _load(tmp_path, [{"ext_id": 1, "tags": "a"}, {"ext_id": 2, "tags": value}])

    assert result.exit_code == 1
    text = _text(result)
    assert "Row index 1" in text
    assert "'tags'" in text
    assert kind in text
    w.graph.query.assert_not_called()


def test_load_accepts_every_supported_value_type(tmp_path):
    result, w = _load(tmp_path, [{"ext_id": 1, "name": "A", "ok": True, "score": 1.5, "n": -3}])

    assert result.exit_code == 0
    w.graph.query.assert_called_once()


def test_load_warns_when_an_id_field_differs_from_the_key(tmp_path):
    """The node id comes from --key; a different `id` field is not loaded."""
    result, w = _load(tmp_path, [{"ext_id": 1, "id": 1, "name": "A"}, {"ext_id": 2, "id": 99, "name": "B"}])

    assert result.exit_code == 0
    text = _text(result)
    assert "Row index 1" in text
    assert "'id' field differs" in text
    assert w.graph.query.call_args.kwargs["query"] == (
        "UNWIND $rows AS row MERGE (n {id: row.ext_id}) SET n:Person, n.ext_id = row.ext_id, n.name = row.name"
    )


def test_load_warns_on_stderr_in_json_mode(tmp_path):
    """--output json keeps the warning: it goes to stderr, stdout stays the result."""
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"ext_id": 1, "id": 99, "name": "A"}]))
    w = _wrapper()
    with _patch(w):
        result = CliRunner().invoke(
            app, ["--output", "json", "graph", "load", str(path), "--label", "Person", "--key", "ext_id"], env=_WIDE
        )

    assert result.exit_code == 0
    assert "'id' field differs" in result.stderr
    assert "differs" not in result.stdout


def test_load_warns_when_a_boolean_id_equals_the_key_numerically(tmp_path):
    """True == 1 in Python, but a boolean id is not the integer key."""
    result, _ = _load(tmp_path, [{"ext_id": 1, "id": True, "name": "A"}])

    assert result.exit_code == 0
    assert "'id' field differs" in _text(result)


def test_load_does_not_warn_when_the_id_field_matches_the_key(tmp_path):
    result, w = _load(tmp_path, [{"ext_id": 1, "id": 1}, {"ext_id": 2, "id": 2}])

    assert result.exit_code == 0
    assert "differs" not in _text(result)
    w.graph.query.assert_called_once()


def test_load_accepts_id_as_the_key(tmp_path):
    result, w = _load(tmp_path, [{"id": 0, "name": "A"}, {"id": 7, "name": "B"}], key="id")

    assert result.exit_code == 0
    assert "differs" not in _text(result)
    assert w.graph.query.call_args.kwargs["query"] == (
        "UNWIND $rows AS row MERGE (n {id: row.id}) SET n:Person, n.name = row.name"
    )


def test_load_rejects_a_property_name_that_is_not_an_identifier(tmp_path):
    """Property names are written into the query text, like the label."""
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"ext_id": 1, "first-name": "A"}]))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "load", str(path), "--label", "Person", "--key", "ext_id"], env=_WIDE)

    assert result.exit_code == 1
    assert "first-name" in _text(result)
    w.graph.query.assert_not_called()


def test_load_rejects_a_null_merge_key(tmp_path):
    """Every engine refuses to merge a node on a null id."""
    result, w = _load(tmp_path, [{"ext_id": 1}, {"ext_id": None}])

    assert result.exit_code == 1
    assert "non-null value for the merge key 'ext_id'" in _text(result)
    assert "row index: 1" in _text(result)
    w.graph.query.assert_not_called()


def test_load_rejects_rows_missing_the_merge_key(tmp_path):
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"name": "no key here"}]))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "load", str(path), "--label", "Person", "--key", "ext_id"], env=_WIDE)

    assert result.exit_code == 1
    assert "Nothing was loaded" in _text(result)
    w.graph.query.assert_not_called()


def test_load_rejects_a_hyphenated_label(tmp_path):
    """A hyphen is legal in a collection name and illegal in a Cypher label.

    Validating the label with the collection pattern let `--label my-label`
    through, and the server then rejected the generated query with
    "Invalid input '-': expected a label" — confirmed against the live API.
    """
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"ext_id": "1"}]))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "load", str(path), "--label", "my-label", "--key", "ext_id"], env=_WIDE)

    assert result.exit_code == 1
    assert "Invalid label" in _text(result)
    w.graph.query.assert_not_called()


def test_load_rejects_a_merge_key_that_is_not_an_identifier(tmp_path):
    """`--key` is interpolated twice — as a map key and as `row.<key>`.

    Cypher can bind neither, so a key like `ext-id` produces a query the server
    rejects (verified live) rather than a load.
    """
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"ext-id": "1"}]))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(app, ["graph", "load", str(path), "--label", "Person", "--key", "ext-id"], env=_WIDE)

    assert result.exit_code == 1
    assert "Invalid merge key" in _text(result)
    w.graph.query.assert_not_called()


@pytest.mark.parametrize("chunk", ["0", "-1"])
def test_load_rejects_a_nonpositive_chunk(tmp_path, chunk):
    """`--chunk 0` raised ValueError; `--chunk -1` built no batches at all.

    The negative case was the worse one: it reported success having loaded
    nothing.
    """
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"ext_id": "1"}]))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "Person", "--key", "ext_id", "--chunk", chunk],
            env=_WIDE,
        )

    assert result.exit_code != 0
    w.graph.query.assert_not_called()


def test_load_rejects_an_unsafe_label(tmp_path):
    """The label is interpolated into the query — Cypher cannot bind it."""
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"ext_id": "1"}]))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "P) DETACH DELETE (n", "--key", "ext_id"],
            env=_WIDE,
        )

    assert result.exit_code == 1
    w.graph.query.assert_not_called()


def test_load_refuses_oversized_batches_before_sending_any(tmp_path):
    """An all-or-nothing check: a load must not half-apply then fail."""
    _auth()
    rows = [{"ext_id": i, "pad": "x" * 500} for i in range(2000)]
    path = tmp_path / "rows.json"
    path.write_text(json.dumps(rows))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "P", "--key", "ext_id", "--chunk", "2000"],
            env=_WIDE,
        )

    assert result.exit_code == 1
    assert "request cap" in _text(result)
    w.graph.query.assert_not_called()


def _request_size(w, query, rows):
    return body_size(
        {
            "database": w.default_database,
            "collection": w.default_graph_collection,
            "query": query,
            "params": {"rows": rows},
        }
    )


@pytest.mark.parametrize("text", ["x" * 700, "\u00e9" * 116, "\U0001f600" * 58], ids=["ascii", "two-byte", "emoji"])
@pytest.mark.parametrize("reverse", [False, True])
def test_load_does_not_refuse_wide_rows_that_only_grouping_put_together(tmp_path, reverse, text):
    """500 wide rows are over the cap, but each 500 rows of the file are under it."""
    rows = [{"ext_id": i % 100, "bio" if i % 2 == reverse else "age": i} for i in range(1000)]
    rows = [{**row, "bio": f"{row['bio']} {text}"} if "bio" in row else row for row in rows]
    result, w = _load(tmp_path, rows)

    assert result.exit_code == 0, result.output
    sent = _sent(w)
    assert _request_size(w, sent[0][0], [row for row in rows if "bio" in row]) > MAX_BODY_BYTES
    assert all(_request_size(w, query, batch) <= MAX_BODY_BYTES for query, batch in sent)
    assert len(sent) == 3
    # Each node is in the file 10 times with the same fields, so file order decides its value.
    for field in ("bio", "age"):
        assert [row for _, batch in sent for row in batch if field in row] == [row for row in rows if field in row]


@pytest.mark.parametrize("over", [0, 1])
def test_load_splits_a_group_only_when_the_full_request_is_over_the_cap(tmp_path, over):
    """The cap is on the whole body: the query, the names and the separators count too."""
    wide = [{"ext_id": 1, "bio": "x" * 1000}, {"ext_id": 2, "bio": ""}]
    query = f"{_UPSERT}, n.bio = row.bio"
    wide[1]["bio"] = "x" * (MAX_BODY_BYTES - _request_size(_wrapper(), query, wide) + over)
    assert _request_size(_wrapper(), query, wide) == MAX_BODY_BYTES + over
    narrow = [{"ext_id": 3, "age": 3}, {"ext_id": 4, "age": 4}]
    result, w = _load(tmp_path, [wide[0], narrow[0], wide[1], narrow[1]], chunk=2)

    assert result.exit_code == 0, result.output
    assert [batch for _, batch in _sent(w)] == ([[wide[0]], [wide[1]], narrow] if over else [wide, narrow])


@pytest.mark.parametrize(
    "text", ["x" * 140_000, "\u00e9" * 23_000, "\U0001f600" * 12_000], ids=["ascii", "two-byte", "emoji"]
)
@pytest.mark.parametrize("ids", [[1, 2, 3, 4], [1, 2, 1, 1]], ids=["distinct", "repeated"])
def test_load_refuses_a_file_chunk_over_the_cap_that_two_batches_share(tmp_path, ids, text):
    """Grouping puts the last two rows in different batches, which must not hide that their file chunk is too large."""
    rows = [{"ext_id": node, "age" if i == 1 else "bio": text if i != 1 else 5} for i, node in enumerate(ids)]
    result, w = _load(tmp_path, rows, chunk=2)

    assert result.exit_code == 1
    assert "1 batch(es) exceed the 256 KiB request cap at --chunk 2. Nothing was loaded" in _text(result)
    w.graph.query.assert_not_called()

    # The advice in the message works, and each node still gets its rows in file order.
    result, w = _load(tmp_path, rows, chunk=1)
    assert result.exit_code == 0, result.output
    sent = [row for _, batch in _sent(w) for row in batch]
    assert [[row for row in sent if row["ext_id"] == node] for node in set(ids)] == [
        [row for row in rows if row["ext_id"] == node] for node in set(ids)
    ]


@pytest.mark.parametrize("over", [0, 1])
def test_load_checks_the_exact_size_of_a_file_chunk_that_two_batches_share(tmp_path, over):
    pair = [{"ext_id": 3, "bio": "x" * 1000}, {"ext_id": 4, "bio": ""}]
    query = f"{_UPSERT}, n.bio = row.bio"
    pair[1]["bio"] = "x" * (MAX_BODY_BYTES - _request_size(_wrapper(), query, pair) + over)
    assert _request_size(_wrapper(), query, pair) == MAX_BODY_BYTES + over
    first, narrow = {"ext_id": 1, "bio": "b"}, {"ext_id": 2, "age": 5}
    result, w = _load(tmp_path, [first, narrow, *pair], chunk=2)

    assert result.exit_code == over, result.output
    assert [batch for _, batch in _sent(w)] == ([] if over else [[first, pair[0]], [pair[1]], [narrow]])


def test_load_accepts_wide_rows_of_one_node_that_file_order_keeps_apart(tmp_path):
    """These wide rows can never share a request, so their total size does not matter."""
    rows = [{"ext_id": 1, "bio": "x" * 140_000}, {"ext_id": 1, "age": 5}, {"ext_id": 1, "bio": "y" * 140_000}]
    result, w = _load(tmp_path, rows)

    assert result.exit_code == 0, result.output
    assert [batch for _, batch in _sent(w)] == [[row] for row in rows]


@pytest.mark.parametrize("chunk", [1, 500])
@pytest.mark.parametrize("text", ["x" * MAX_BODY_BYTES, "\u00e9" * MAX_BODY_BYTES], ids=["ascii", "two-byte"])
def test_load_refuses_a_row_that_is_over_the_cap_alone_before_sending_any(tmp_path, text, chunk):
    rows = [{"ext_id": 1, "age": 1}, {"ext_id": 2, "bio": "b"}, {"ext_id": 3, "age": 3}, {"ext_id": 4, "bio": text}]
    result, w = _load(tmp_path, rows, chunk=chunk)

    assert result.exit_code == 1
    assert "request cap" in _text(result)
    w.graph.query.assert_not_called()


def test_load_rejects_a_missing_file(tmp_path):
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(tmp_path / "nope.json"), "--label", "P", "--key", "id"],
            env=_WIDE,
        )

    assert result.exit_code == 1
    w.graph.query.assert_not_called()


def test_load_rejects_a_directory(tmp_path):
    """A directory is not a file, and must not be reported as a JSON problem."""
    _auth()
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(tmp_path), "--label", "P", "--key", "id"],
            env=_WIDE,
        )

    assert result.exit_code == 1
    assert "Not a regular file" in _text(result)
    w.graph.query.assert_not_called()


def test_load_reports_an_unreadable_file(tmp_path, monkeypatch):
    """A read that fails must be a one-line error, not a traceback."""
    _auth()
    path = tmp_path / "rows.json"
    path.write_text("[]")
    w = _wrapper()

    def unreadable(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_text", unreadable)
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "P", "--key", "id"],
            env=_WIDE,
        )

    assert result.exit_code == 1
    assert "Could not read" in _text(result)
    assert "Traceback" not in _text(result)
    w.graph.query.assert_not_called()


def test_load_rejects_a_file_that_is_not_utf8(tmp_path):
    _auth()
    path = tmp_path / "rows.json"
    path.write_bytes(b'{"ext_id": 1, "name": "\xff\xfe"}\n')
    w = _wrapper()
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "Person", "--key", "ext_id"],
            env=_WIDE,
        )

    assert result.exit_code == 1
    assert "is not UTF-8 text" in _text(result)
    w.graph.query.assert_not_called()


def test_load_reads_the_file_as_utf8_not_the_locale_encoding(tmp_path):
    """The file is JSON, so it is UTF-8 whatever the machine's locale says.

    Decoded with the locale encoding instead, the name arrives as mojibake (or
    fails outright on a cp1252 box).
    """
    _auth()
    rows = [{"ext_id": 1, "name": "Zoë"}]
    path = tmp_path / "rows.json"
    path.write_bytes(json.dumps(rows, ensure_ascii=False).encode("utf-8"))

    w = _wrapper()
    with _patch(w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "Person", "--key", "ext_id"],
            env=_WIDE,
        )

    assert result.exit_code == 0
    assert w.graph.query.call_args.kwargs["params"]["rows"][0]["name"] == "Zoë"


@pytest.mark.parametrize(
    ("status", "kwargs"),
    [
        (200, {"text": "<html>captive portal</html>", "headers": {"content-type": "text/html"}}),
        (301, {"headers": {"Location": "https://elsewhere.example/login"}}),
        (304, {}),
    ],
    ids=["html-200", "redirect-301", "not-modified-304"],
)
def test_load_does_not_count_a_batch_the_server_did_not_accept(tmp_path, monkeypatch, status, kwargs):
    """A proxy's HTML page or a 3xx is not a loaded batch.

    The load counted every batch the request did not raise on, so a captive
    portal answering 200 (or an empty 301) reported every row as ingested while
    nothing had been written. A 304 carries no Location and no result either;
    it is refused the same way. This runs the real wrapper, so the HTTP response
    travels the same path it does in production.
    """
    _auth()
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"ext_id": 1}, {"ext_id": 2}]))

    w = HydraDB(token="test-key", base_url="http://test.local", database="t1", graph_collection="default")

    def fake_request(method, url, **request_kwargs):
        return httpx.Response(status, request=httpx.Request(method, url), **kwargs)

    monkeypatch.setattr(httpx, "request", fake_request)
    with patch("hydradb_cli.commands.graph.get_wrapper", return_value=w):
        result = runner.invoke(
            app,
            ["graph", "load", str(path), "--label", "Person", "--key", "ext_id"],
            env=_WIDE,
        )

    assert result.exit_code != 0
    assert "Loaded " not in _text(result)


# ── scope ────────────────────────────────────────────────────────────────────


def test_graph_collection_does_not_inherit_the_context_collection(monkeypatch):
    """A context collection names a memory partition and means nothing to a graph.

    Inheriting it would silently point Cypher at a collection the user never
    chose, which reads an empty graph rather than failing.
    """
    from hydradb_cli.config import get_graph_collection

    save_config(api_key="k-abcdef1234567890", tenant_id="t1", sub_tenant_id="my-memories")
    assert get_graph_collection() == "default"

    monkeypatch.setenv("HYDRADB_GRAPH_COLLECTION", "my-graph")
    assert get_graph_collection() == "my-graph"
