# End-to-end tests for the `hydradb` CLI

These tests run the installed `hydradb` command as a subprocess, the way a user or an agent
does, with an isolated `HOME` for every run. No test here imports `hydradb_cli`, so a test
can only see what a user can see: the exit code, stdout, stderr and the config file.

There are two tiers.

## Tier 1: live

The live tier runs every command in the tree against a real HydraDB API. It is skipped
unless `HYDRADB_E2E=1` is set.

What one run does:
- Creates a throwaway database named `e2e-cli-<utc yyyymmddhhmmss>-<4 letters>` with
  `hydradb database create`, plus a throwaway graph database and two more databases for the
  database lifecycle scenarios.
- Seeds everything at once (knowledge text, memories, files, the deprecated ingest aliases,
  one item with connector-sized `additional_metadata`, and graph rows), then polls
  `hydradb verify` until every item is terminal.
- Runs the scenarios in `live/test_live.py`. Each reads back through the CLI what was
  written through it and compares it whole, in `-o json` and in the human output.
- Runs the access-control scenarios in `live/test_acl.py` (see below).
- Deletes every database it created, also when tests fail, and fails if one is left behind.

Run it:

```bash
export HYDRADB_E2E_BASE_URL=https://api.example.com
export HYDRADB_E2E_API_KEY=...
make e2e
```

`make e2e` sets `HYDRADB_E2E=1` itself. A full run takes about three minutes against
staging.

Environment variables:
- `HYDRADB_E2E`: `1` turns the live tier on.
- `HYDRADB_E2E_BASE_URL`: the API to test. Required, no default.
- `HYDRADB_E2E_API_KEY`: the key to test with. Required.
- `HYDRADB_E2E_DATABASE`: optional. Seed and read in this existing database instead of
  creating one, and never delete it. The lifecycle scenarios still create their own.
- `HYDRADB_E2E_RESULTS`: optional. Write the JSON results file here at the end of the run.

With `HYDRADB_E2E=1` and either required variable missing, every live test fails with a
message that names the missing one.

The suite hands these to the CLI under the CLI's own names (`HYDRADB_API_KEY`,
`HYDRADB_BASE_URL`, `HYDRADB_DATABASE`). The few calls the suite makes to the API itself,
such as seeding the item with connector metadata, carry the header
`X-HydraDB-E2E-Harness: 1`. The CLI's own requests never carry it.

The run prints a scenario summary, appends it to `GITHUB_STEP_SUMMARY` when that is set,
and writes the results file when `HYDRADB_E2E_RESULTS` is set. The API key is redacted from
every failure report.

### Access control

The seed ingests the `ACL_ITEMS` in `live/conftest.py` through the CLI: an item left with no
ACL, one made public, one restricted to `user_email:alice@e2e.hydradb.test`, one made private,
one that a scenario flips, and two memories. It then sets each ACL with `hydradb update` (with
`--acl`, `--private` and `--public`, and no `--collection`) and waits until the API, read
directly, answers with it. Every read in `live/test_acl.py` goes through the CLI.

Each `acl.<read>.<reader>` scenario runs one command that takes `--acl` as one reader (Alice,
Bob, `__public__`, no `--acl`, and Alice's bare email; the deprecated aliases as Alice and
Bob), asserts by item id which items it sees against the `VISIBLE` table, and fails if the
marker, title or id of an item hidden from that reader appears anywhere in the output. The
other scenarios check that a denied inspect is a plain not found, that query output carries
no hidden text in either output mode, that changing an ACL takes effect, and that
`ingest --acl` and `update` set the ACL they were given (`acl.write.ingest`,
`acl.write.update`). The CLI reads no
default principal list from its environment or config file, so there is no scenario for one.

## Tier 2: simulated

The simulated tier runs in the default `pytest` run, offline, in about 20 seconds.

`sim/simulator.py` is a small HTTP server on `127.0.0.1`. Each CLI run gets its own path
prefix in `HYDRADB_BASE_URL`, which tells the server what to answer and keys its request
log, so many runs can share one server concurrently. Every answer is a response recorded
from staging in `sim/fixtures.json`.

`sim/test_simulated.py` covers:
- A matrix of route family by simulated result: `400`, `401`, `403`, `404`, `429`, `500`,
  `503` with the infra-not-ready code, a connection reset, a response slower than the
  client should wait, a non-JSON `200`, a `200` of `{}` and an empty list. The matrix is
  generated from the `FAMILIES` and `RESULTS` tables, and every cell runs in both output
  modes. Each check (non-zero exit, status and server message in the error, JSON stdout on
  failure, time budget, a write sent once, bounded read retries, the key never printed, an
  empty list reported as empty) is its own test per cell.
- That the JSON output of each read carries the recorded payload unchanged, including the
  connector metadata.
- That every write sends only keys the API accepts, and every flag the user passed.
- That every command that takes `--acl` sends the principals exactly as given, as JSON `acl`
  on a body or the `acl` query parameter on a GET, and sends none when `--acl` is absent.
- That `update` sends the whole list once, in the body, finds the default collection from
  the item's listed row, and that `ingest` refuses `--acl` on a memory or a file.

## Completeness

`test_completeness.py` reads the command tree from `hydradb --help`, recursively, and fails
when a command has no live scenario and is not in the `EXCLUDED` table in
`live/scenario.py`. It runs in the default `pytest` run, so a new command without a scenario
fails the ordinary PR build.

## Known product bugs

A scenario that exposes a product bug asserts the correct behaviour and is marked as a
strict expected failure with the finding id, for example `scenario(..., finding="F-cli-1")`
in the live tier or `xfail(strict=True, reason="F-cli-5")` in the simulated tier. The live
results file reports it as `known_issue`. When the bug is fixed the test passes, the strict
marker turns that into a failure, and the marker has to come off.

## Adding a scenario

1. Add a test to `live/test_live.py` and decorate it with
   `@scenario("<area>.<what>", "<command path>", ...)`, naming every command it drives.
   Use the same scenario id as the other surfaces for the same capability.
2. If it needs data, seed it in `_seed_commands` in `live/conftest.py` so it is written
   before the single wait for indexing.
3. Read back through the CLI and compare whole values. Never assert on text an LLM wrote.
4. For a new route family in the simulated tier, add a row to `FAMILIES`, a route to
   `ROUTES` in `sim/simulator.py`, and its fixtures to the recorder.

## Re-recording the simulator fixtures

```bash
export HYDRADB_E2E_BASE_URL=https://api.example.com
export HYDRADB_E2E_API_KEY=...
make e2e-record
```

`sim/record.py` creates a throwaway database and graph database, makes one good call per
route family, provokes the errors the API returns on demand (a bad key, a missing id, an
invalid body, a refused ingest key) and the empty answers, writes `sim/fixtures.json`, and
deletes both databases. It redacts the API key and presigned URLs and refuses to write the
file if the key survived. The API cannot be made to return `403`, `429`, `500` or `503` on
demand, so the simulator builds those from the recorded `400` envelope with only the
status, code and message changed.
