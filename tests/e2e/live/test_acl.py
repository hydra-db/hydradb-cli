"""Tier 1 access control: every read that takes ``--acl`` answers only with what its principals may see.

The ``world`` fixture seeds ``ACL_ITEMS`` through the CLI and then sets their ACLs through
the harness, because the CLI has no command that sets one (F-cli-acl-1). Every read below
goes through the CLI. Each cell of the read x reader matrix asserts by item id which items
the reader sees, and that no item hidden from the reader shows up anywhere in the output.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass

import pytest

from tests.e2e.harness import HarnessApi, Run
from tests.e2e.live.conftest import (
    ACL_CLI_WRITE,
    ACL_ITEMS,
    ACL_UPDATE_WRITE,
    ALICE,
    BOB,
    AclItem,
    World,
    _has_relations,
)
from tests.e2e.live.scenario import scenario
from tests.e2e.live.test_live import _chunk_ids, _ok, _refused, _sources

pytestmark = pytest.mark.live

READERS: dict[str, list[str]] = {
    "alice": [ALICE],
    "bob": [BOB],
    "public": ["__public__"],
    "unscoped": [],
    "bare_email": ["alice@e2e.hydradb.test"],
}

# What staging answers, by item key. An unscoped request is not scoped at all, so it sees
# the private item too. A bare email reads as its user_email: form.
VISIBLE: dict[str, set[str]] = {
    "alice": {"open", "public", "alice", "mem_open", "mem_alice"},
    "bob": {"open", "public", "mem_open"},
    "public": {"open", "public", "mem_open"},
    "unscoped": {"open", "public", "alice", "private", "mem_open", "mem_alice"},
    "bare_email": {"open", "public", "alice", "mem_open", "mem_alice"},
}
MATRIX_ITEMS = ("open", "public", "alice", "private", "mem_open", "mem_alice")


@dataclass(frozen=True)
class Read:
    covers: str
    kind: str
    argv: Callable[[AclItem], list[str]]
    seen: Callable[[Run, AclItem], bool]
    # Item keys this read cannot judge. Staging builds relations for the seeded texts only
    # when their ACL is set, so the never-restricted item has no relations to show anyone.
    skip: frozenset[str] = frozenset()


def _listed(run: Run, item: AclItem) -> bool:
    return item.id in _sources(_ok(run))


def _found(run: Run, item: AclItem) -> bool:
    return item.id in _chunk_ids(_ok(run).json())


def _inspected(run: Run, item: AclItem) -> bool:
    assert "Traceback" not in run.output, run.describe()
    return run.code == 0 and run.json()["id"] == item.id


def _related(run: Run, item: AclItem) -> bool:
    return _has_relations(_ok(run))


def _in_subgraph(run: Run, item: AclItem) -> bool:
    return item.id in {m["source_id"] for m in _ok(run).json()["sources"]}


READS: dict[str, Read] = {
    "list": Read("list", "knowledge", lambda i: ["list", "--kind", "knowledge", "--page-size", "100"], _listed),
    "query": Read("query", "knowledge", lambda i: ["query", i.query, "--kind", "knowledge"], _found),
    "inspect": Read("inspect", "knowledge", lambda i: ["inspect", i.id], _inspected),
    "relations": Read("relations", "knowledge", lambda i: ["relations", i.id], _related, frozenset({"open"})),
    "subgraph": Read("subgraph", "knowledge", lambda i: ["subgraph", i.id], _in_subgraph),
    "alias.fetch_sources": Read("fetch sources", "knowledge", lambda i: ["fetch", "sources", "--kind", "sources", "--page-size", "100"], _listed),
    "alias.memories_list": Read("memories list", "memory", lambda i: ["memories", "list"], _listed),
    "alias.fetch_content": Read("fetch content", "knowledge", lambda i: ["fetch", "content", i.id], _inspected),
    "alias.fetch_relations": Read("fetch relations", "knowledge", lambda i: ["fetch", "relations", i.id, "--is-knowledge"], _related, frozenset({"open"})),
    "alias.recall_full": Read("recall full", "knowledge", lambda i: ["recall", "full", i.query], _found),
    "alias.recall_keyword": Read("recall keyword", "knowledge", lambda i: ["recall", "keyword", i.query, "--operator", "or", "--search-mode", "sources"], _found),
    "alias.recall_preferences": Read("recall preferences", "memory", lambda i: ["recall", "preferences", i.query], _found),
}  # fmt: skip

# The canonical reads run as every reader; the deprecated aliases as Alice and Bob, which is
# enough to catch an alias that drops --acl (Bob sees Alice's item) or mangles it (Alice does not).
CELLS = [
    (read, reader) for read in READS for reader in (READERS if not read.startswith("alias.") else ("alice", "bob"))
]


def _acl_flags(principals: list[str]) -> list[str]:
    return [arg for p in principals for arg in ("--acl", p)]


@pytest.fixture(scope="module")
def acl_runs(world: World) -> dict[tuple[str, str], dict[str, Future[Run]]]:
    """Every cell's CLI runs, started together; a scenario waits only for its own."""
    pool = ThreadPoolExecutor(max_workers=8)
    by_argv: dict[tuple[str, ...], Future[Run]] = {}
    cells: dict[tuple[str, str], dict[str, Future[Run]]] = {}
    for read_name, reader in CELLS:
        read = READS[read_name]
        cell = cells[read_name, reader] = {}
        for key in MATRIX_ITEMS:
            item = ACL_ITEMS[key]
            if item.kind != read.kind or key in read.skip:
                continue
            argv = ("-o", "json", *read.argv(item), *_acl_flags(READERS[reader]))
            if argv not in by_argv:
                by_argv[argv] = pool.submit(world.cli, *argv)
            cell[key] = by_argv[argv]
    yield cells
    pool.shutdown(wait=True)


def _leaks(run: Run, hidden: list[AclItem], asked: AclItem | None = None) -> list[str]:
    """What of the hidden items reached the output. An id the caller asked for may be echoed back."""
    found = []
    for item in hidden:
        for needle in (item.marker, item.title, *([item.id] if item is not asked else [])):
            if needle in run.output:
                found.append(f"{item.id}: {needle!r}")
    return found


@pytest.mark.parametrize(
    ("read_name", "reader"),
    [pytest.param(r, p, id=f"{r}-{p}", marks=scenario(f"acl.{r}.{p}", READS[r].covers)) for r, p in CELLS],
)
def test_read_answers_only_with_what_the_reader_may_see(acl_runs, read_name: str, reader: str):
    read, cell = READS[read_name], acl_runs[read_name, reader]
    runs = {key: future.result() for key, future in cell.items()}
    seen = {key for key, run in runs.items() if read.seen(run, ACL_ITEMS[key])}
    expected = VISIBLE[reader] & runs.keys()
    assert seen == expected, f"{read_name} as {reader}: saw {sorted(seen)}, expected {sorted(expected)}"
    hidden = [ACL_ITEMS[k] for k in runs.keys() - expected]
    for key, run in runs.items():
        leaks = _leaks(run, hidden, asked=ACL_ITEMS[key])
        assert not leaks, f"{read_name} as {reader} leaked {leaks}\n{run.describe()}"


@scenario("acl.inspect.denied", "inspect")
def test_inspect_denied_is_an_honest_not_found(world: World):
    hidden = [ACL_ITEMS["alice"], ACL_ITEMS["private"]]
    for item in hidden:
        for principals in ([BOB], ["__public__"]):
            for json_mode in (True, False):
                args = ["inspect", item.id, *_acl_flags(principals)]
                run = world.cli_json(*args) if json_mode else world.cli(*args)
                _refused(run, "not found")
                if json_mode:
                    assert run.json()["success"] is False, run.describe()
                assert not _leaks(run, hidden, asked=item), run.describe()
                assert item.text not in run.output, run.describe()


@scenario("acl.query.no_leak", "query")
def test_query_carries_no_hidden_text(world: World):
    hidden = [ACL_ITEMS["alice"], ACL_ITEMS["private"]]
    for item in hidden:
        for principals in ([BOB], ["__public__"]):
            for json_mode in (True, False):
                args = ["query", item.query, "--kind", "knowledge", *_acl_flags(principals)]
                run = _ok(world.cli_json(*args) if json_mode else world.cli(*args))
                assert not _leaks(run, hidden), run.describe()


def _sees(world: World, item: AclItem, principals: list[str]) -> dict[str, bool]:
    flags = _acl_flags(principals)
    listed = item.id in _sources(_ok(world.cli_json("list", "--kind", "knowledge", "--page-size", "100", *flags)))
    inspected = world.cli_json("inspect", item.id, *flags).code == 0
    found = item.id in _chunk_ids(_ok(world.cli_json("query", item.query, "--kind", "knowledge", *flags)).json())
    return {"list": listed, "inspect": inspected, "query": found}


def _settle(world: World, item: AclItem, principals: list[str], visible: bool) -> dict[str, bool]:
    deadline = time.monotonic() + 90
    while True:
        state = _sees(world, item, principals)
        if all(v is visible for v in state.values()) or time.monotonic() > deadline:
            return state
        time.sleep(3)


@scenario("acl.change.takes_effect", "list", "inspect", "query")
def test_acl_change_takes_effect(world: World):
    item = ACL_ITEMS["flip"]
    api = HarnessApi(world.cfg.base_url, world.cfg.api_key)
    listed = _sources(_ok(world.cli_json("list", "--kind", "knowledge", "--page-size", "100")))
    collection = listed[item.id]["collection"]
    assert _sees(world, item, [BOB]) == dict.fromkeys(("list", "inspect", "query"), False)
    try:
        assert api.set_acl(world.database, collection, item.id, ["__public__"]).status_code == 200
        assert _settle(world, item, [BOB], visible=True) == dict.fromkeys(("list", "inspect", "query"), True)
    finally:
        assert api.set_acl(world.database, collection, item.id, item.acl).status_code == 200
    assert _settle(world, item, [BOB], visible=False) == dict.fromkeys(("list", "inspect", "query"), False)


@scenario("acl.write.ingest", "ingest", finding="F-cli-acl-1")
def test_ingest_sets_the_acl_it_was_given(world: World):
    _ok(world.seeds["acl.cli"])
    flags = {name: _acl_flags(READERS[name]) for name in ("alice", "bob")}
    assert world.cli_json("inspect", ACL_CLI_WRITE.id, *flags["alice"]).code == 0
    _refused(world.cli_json("inspect", ACL_CLI_WRITE.id, *flags["bob"]), "not found")


@scenario("acl.write.update", "update")
def test_update_sets_the_acl_it_was_given(world: World):
    item = ACL_UPDATE_WRITE
    seen, unseen = dict.fromkeys(("list", "inspect", "query"), True), dict.fromkeys(("list", "inspect", "query"), False)

    def update(*flags: str) -> None:
        run = _ok(world.cli_json("update", item.id, *flags))
        body = run.json()
        assert (body["id"], body["updated"], body["acl_updated"]) == (item.id, True, True), run.describe()

    update("--acl", ALICE)
    assert _settle(world, item, [BOB], visible=False) == unseen
    assert _settle(world, item, [ALICE], visible=True) == seen
    update("--private")
    assert _settle(world, item, [ALICE], visible=False) == unseen
    human = _ok(world.cli("update", item.id, "--public"))
    assert f"Updated {item.id}" in human.stdout and "__public__" in human.stdout, human.describe()
    assert _settle(world, item, [BOB], visible=True) == seen
