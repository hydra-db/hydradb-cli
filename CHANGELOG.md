# Changelog

## Unreleased

### Changed

- **A base URL must now be `https://` before the API key is sent to it (security).** `login --base-url`, `config set base_url`, `HYDRADB_BASE_URL` and its aliases `HYDRA_DB_BASE_URL`/`HYDRADB_API_URL`, and the `base_url` key in the config file were all used exactly as given, so a plain `http://` value — or one httpx would misread — put the bearer token on the wire in cleartext. Every source is now validated: `https://` is required, `http://` is accepted for a loopback host (`localhost`, `127.0.0.0/8`, `::1`), where the request never leaves the machine, and for any other host only with `HYDRADB_ALLOW_INSECURE_HTTP=1`, which warns once per process on stderr and is deliberately not a config-file setting. A URL with a `user:pass@` part is refused, as is any `?` or `#` anywhere — even with an empty query or fragment — or a non-numeric or out-of-range port, and a trailing `/` is stripped. Each error names the variable, file or flag that supplied the value and says what to change, and never prints the rejected URL, its userinfo or any URL-parser exception text, so a credential carried in the value cannot reach stderr or a CI log. `doctor`, `config show` and `whoami` flag a base URL that is in force only because of the override, with a `base_url_insecure` key in their `-o json` output. A config file already holding an `http://` URL now fails with that error until it is changed or the override is exported — refusing it is the point.
- **`~/.hydradb` is created private to the user.** It was created with whatever the umask allowed (0755 with the usual 022), so any local user could list the directory; the API key file inside was already 0600. It is now created 0700, and an existing directory is left alone, since it may predate the CLI or be a path the user chose.

### Fixed

- **`doctor` exits with the config error alone when `HYDRADB_TIMEOUT_SECONDS` is invalid.** Building the client validated the timeout and exited through `print_error`; `doctor` caught that exit as a failed reachability check, so it printed the real timeout error and then `Health check failed: (1, 'command_error', None)` with `Reachable: no` — and in `-o json` mode a stdout result with `reachable: false` plus two stderr errors, although no request was made. That exit now propagates: one error, exit 1, no result. A real API failure still reports `Reachable: no` and exits 1.
- **`config set` refuses a blank database or collection.** `hydradb config set database "$DB"` with an unset variable saved an empty database over the saved one and printed `✓ Set database =`, so the next command failed with `No database specified`. A collection of only spaces was saved and then sent to the API as the collection name. `config set` now exits 1 for an empty or whitespace-only `database`, `collection`, `tenant_id` or `sub_tenant_id`, says to check the shell variable, and leaves the config file unchanged, as it already did for `api_key` and `base_url`.
- **The config file is read as UTF-8 rather than the machine's locale encoding.** The CLI writes it as UTF-8, so on a machine whose locale is cp1252 (Windows by default) a non-ASCII database or collection name came back as mojibake, and a file that is not UTF-8 at all was accepted instead of reported as unreadable.
- **`database delete-collection` no longer reports a deletion the API did not confirm.** It printed `✓ Collection <name> in database <db> scheduled for deletion.` and exited 0 for any 2xx, including an empty answer, `{"success": false}`, `{"error": …}`, a `status` other than `deletion_scheduled` and a non-object answer. It now uses the same check as `database delete`: the exact status `deletion_scheduled` for a scheduled cleanup, a known terminal status (`deleted`, `dropped`, `done`, `completed`) for a completed one, or a bare `success: true` with no status. Anything else exits 1 with an error saying nothing is confirmed deleted and to check `hydradb database collections`.
- **File ingest no longer treats an explicit API failure as queued.** When a response has no `results` list but reports `success: false` or a positive `failed_count`, the files in that batch are marked failed and the command exits 1 instead of reporting success. Responses with per-file `results` retain their existing handling.

## 0.3.0 - 2026-12-29

### Added

- **`HYDRADB_ACL` sets the default `--acl` for reads.** `query`, `list`, `inspect`, `relations`, `subgraph` and their deprecated aliases take their principals from it, separated by commas or spaces, when `--acl` is omitted. `--acl` on the command line wins. A variable that is set but blank is an error, so a script that fails to fill it does not read with no filter; unset it to read everything the API key can reach. `doctor`, `whoami` and `config show` print the value in use, and their `-o json` output has new `acl` and `acl_source` keys. It does not apply to writes or to `graph query`.

### Changed

- **With no API key, the CLI prints a setup choice, hosted first.** Each command that needs a key prints two options with exact commands. `doctor` prints them too, and `doctor -o json` adds them as `next_steps`. Option 1 is hosted HydraDB. With no account, `npx -y @hydradb/setup@latest init -y --agent generic --claimable --email <address>` makes a claimable database for the person with that address. It is deleted after 3 days if they do not claim it. With an account, get a key at https://dashboard.hydradb.com/keys. Then run `hydradb login --api-key <key> --database <database>`, because the CLI does not read the env file that setup writes. A person can leave out `--api-key` and type the key at a hidden prompt, so it does not go into the shell history. Option 2 is local dev mode with SelfGraph (`pip install "selfgraph[mcp,kuzu]" && selfgraph install`). On a fresh install, `query`, `list`, `ingest` and `verify` print this choice before the database error. Nothing changes when a key is set.


### Removed

- **`connectors rotate-credentials` is gone.** The API refuses this call for an API key, so the command could not work, and `hydradb-sdk` 2.1.11 no longer has the method. To change the credentials of a connector, reconnect it in the [dashboard](https://dashboard.hydradb.com).

### Fixed

- **`delete` and `database delete` no longer report a deletion the API did not confirm.** With no per-id `results` and no integer `deleted_count`, `delete` counted the ids it had sent, so `{}`, `{"success": true}` and `{"message": "accepted"}` all printed `✓ Deleted N` and exited 0. It now counts only from evidence: per-id `results` first, then `deleted_count`; a bare `success: true` is confirmed without inventing a count, and anything else exits 1 with an error saying nothing is confirmed deleted and to check `hydradb list`. A non-dict answer is rejected without raising. A `deleted_count` that is a boolean, negative, not an integer, or larger than the number of ids sent is rejected as malformed. `database delete` — and the deprecated `tenant delete` — now requires a bare `success: true` or an explicit known deletion status: the exact `deletion_scheduled` for a scheduled cleanup, or `deleted`, `dropped`, `done` or `completed` for a completed one. Unknown or unfinished statuses (for example `not_scheduled`, `unscheduled`, `pending`) and message-only answers exit 1 rather than being presented as a completed or scheduled deletion; scheduled cleanup is reported as background work.

- **`graph load` keeps the properties that a row does not have.** When the rows of a file had different fields, each row also set the fields of the other rows to null. That removed stored properties, and the command still printed success. On the newer graph engine the load was refused. Now each request holds rows with the same fields, and a row changes only the fields that it has. A `null` in the file still removes that property where the engine accepts it. A file with many different sets of fields sends more requests, and the `batches` count includes them.
- **A blank `--acl` on a read is now an error.** `hydradb query "$Q" --acl "$USER_EMAIL"` with an unset variable sent a blank principal, which the API reads as no filter, so it returned restricted items. `query`, `list`, `inspect`, `relations`, `subgraph` and their deprecated aliases now exit 1 and send nothing when any `--acl` value is empty or only spaces. Scripts that pass a blank `--acl` to mean "no filter" must omit the flag. `ingest` and `update` are unchanged.
- **Billing refusals print one plain line.** When the API refuses with HTTP 402 `PLAN_LIMITED`, the CLI prints `Your HydraDB workspace is read-only until you add a plan: <upgrade_url>`. For `DAILY_LIMIT` or `DAILY_READ_LIMIT` it prints `Daily <counter> limit reached (<used>/<limit>); resets at <resets_at>`. Both exit 1. A file upload refused with any 402 now stops at once. Before, it sent each file of the batch again on its own, and every resend was refused the same way.
- **Telemetry shows its notice before it sends anything.** The first run (for example `hydradb --version`) printed the notice and sent `cli_installed` in the same run, so a user could not turn telemetry off first. Now the first run prints the notice and sends nothing. `cli_installed` goes with the first later command that is not `--version` or `--help`, and `--version` and `--help` never send. The installer runs its `--version` check with `HYDRADB_TELEMETRY=0`, so the user's own first command shows the notice. An install made by an older version does not send `cli_installed` again.
- **The README matches `list` without `--kind`.** It said only knowledge sources return. Since 0.2.4, `list` without `--kind` returns knowledge and memories together in `sources`, each with its `type`.
- **The README, installer and bug template name the current version.** They named 0.2.0 or 0.1.0. A test now fails when one of them does not match the package version, so a release bump must update them.
- **`ingest` rejects an unknown `--kind`.** Only `knowledge` was matched, so `--kind knowlegde`, `--kind Knowledge` or an empty `--kind ""` fell through to the memory path, sent `type=memory` and printed `✓ Memory added`. It now fails with the same `--kind must be one of: knowledge, memory` error that `delete` gives. The check runs before the `--acl` one, so a bad kind combined with `--acl` reports the kind rather than refusing an access list on a memory the user never asked for.
- **`query --title` goes through the SDK like every other query (#76).** It posted with a bare `httpx.post`, so a 429 or 503 was never retried and a redirect came back as an empty result. It now sends `titles` with `client.query`, which retries and follows redirects; the request body and the `--output json` shape are unchanged.

## 0.2.5 - 2026-12-10

### Added

- **Opt-out usage telemetry for actions the API never sees (ENG-6009).** Release builds send `cli_installed` on the first run, `cli_logged_in` after `login`, and `cli_command_failed` with the command name and an error class, never the message. Events carry a random install id, the CLI and Python versions, the OS and, when the API names it, the workspace id; never arguments, content, API keys or emails. The first run prints a notice to stderr. Turn it off with `hydradb telemetry disable`, `HYDRADB_TELEMETRY=0` or `DO_NOT_TRACK=1`. Source installs send nothing.
- **Every API request sends `X-HydraDB-Client: hydradb-cli/<version>` (ENG-6009),** so the API can count requests by client. The SDK's own headers are unchanged.

## 0.2.4 - 2026-12-10

### Changed

- **`list`, `query` and `relations` without `--kind` now cover knowledge and memories (OSS-168).** The docs said "both", but the CLI sent no `type`, so the API read knowledge only, and a memory saved with the default `ingest` never came back from the default `list` or `query`. They now send `type=all`, and `--kind all` is accepted. `relations` reads knowledge, then memory when knowledge has no relations, because the API's `type=all` on that route reads knowledge only. To keep the old output, pass `--kind knowledge`.
- **`delete` without `--kind` finds the kind from the ids (OSS-155).** It defaulted to `knowledge`, while `ingest -t` stores a memory, so `ingest -t ... --source-id k` then `delete k` deleted nothing. Now it lists the ids in both kinds and deletes from the one kind that holds them. An id stored as both kinds, or ids split across the kinds, stop with nothing deleted and ask for `--kind`. `--kind knowledge|memory` works as before and skips the lookup.
- **`ingest -t -` waits for the whole pipe (OSS-152).** It gave up when no byte came in 0.1 s, so `slow-command | hydradb ingest -t -` failed with `No input received from stdin.` It now reads until the writer closes the pipe. With a terminal on stdin, `-t -` is now an error instead of an interactive prompt. Without `-t`, piped text is still read only when it is ready at once.
- **A config file that is not valid JSON is now an error (OSS-155).** It was read as an empty config, so the user saw `No database specified`, and the next `config set` wrote a new file and lost the saved API key. The error names the file; nothing is overwritten. `hydradb logout` removes the file.

### Fixed

- **API errors now show the request id (OSS-155).** JSON-mode errors carry a `request_id` key, and human-mode errors print a `request id: ...` line, so the user can quote the failed request to support.

- **The curl installer stops when it runs as root.** A Dockerfile or CI job that runs `curl -fsSL https://cli.hydradb.com/install | bash` as root must now set `HYDRADB_CLI_ALLOW_ROOT=1` for `bash`: `curl -fsSL https://cli.hydradb.com/install | HYDRADB_CLI_ALLOW_ROOT=1 bash`, or `ENV HYDRADB_CLI_ALLOW_ROOT=1` in a Dockerfile. Without it, the installer stops before it writes anything. Run the installer as your user, not with `sudo`.

- **Installing the CLI no longer downgrades or blocks your `hydradb-sdk` (OSS-169).** The CLI pinned one SDK version exactly (`==2.1.7`; 0.2.0 pinned `==2.1.2`). In an environment that already had a newer SDK, pip replaced it with the old one, and uv refused the install. The CLI now accepts `hydradb-sdk>=2.1.7,<3`. It works on 2.1.8: the wrapper still sends `app_knowledge` (2.1.8 has no keyword for it), sends the same credentials body to `connectors rotate-credentials` (2.1.8 renamed the keyword), and reads a 2xx answer that 2.1.8's stricter response models reject as plain JSON. CI also runs the tests on the floor, 2.1.7.
- `hydradb doctor` exits with code 1 when the reachability check fails, for example a bad API key or a missing database. Before, it printed "Reachable: no" and exited 0, so scripts read a broken setup as healthy (OSS-203).
- The `--infer` / `--no-infer` help on `ingest` and `memories add` no longer says that `--no-infer` skips the knowledge graph. `--no-infer` stores the text verbatim, and the graph is built in both cases (OSS-192).
- **`doctor` and `login` now show when an environment variable chooses the database (OSS-189).** `HYDRADB_DATABASE`, or its old name `HYDRA_DB_TENANT_ID`, overrides the database in `~/.hydradb/config.json`. `login --database X` printed `Database: X` and `doctor` showed the other database, with no reason. Now `doctor` shows the source of the database, for example `sg-db (env: HYDRADB_DATABASE)` or `sg-financialsdb (file)`, and `-o json doctor` has a `database_source` key. `login --database X` warns when one of these variables is set to a different value, and `-o json login` puts the warning in a `database_warning` key.
- **File ingest sends several files in one request (OSS-162).** `hydradb ingest <files>` sent one request per file and waited for each, so 30 small files took about 16 s. It now sends up to 20 files and 10 MiB in one request; a larger file goes alone. Each file still gets its own row, id and result. When the API refuses a whole request with a 4xx, nothing was stored, so the CLI sends each file of that request again on its own to find the one it refused. After a 5xx, the outcome is unknown, so the files of that request are reported as failed and are not sent again. 401, 403, 429 and network errors still stop the command.
- **`whoami` and `config show` name the variable that sets the database (OSS-199).** They printed only `(env)`, so with both `HYDRADB_DATABASE` and its old name `HYDRA_DB_TENANT_ID` set, you could not tell which one was in use or which one to unset. They now print `new-db (env: HYDRADB_DATABASE)`, `old-db (env: HYDRA_DB_TENANT_ID)` or `my-db (file)`. The `-o json` output of `whoami`, `config show` and `doctor` has a new `database_source` key with the same value, or `none`. `tenant_id_source` keeps its old values.

## 0.2.3 - 2026-11-28

### Added

- `hydradb update <id>` changes who can see an item, or merges into its additional metadata, with `PATCH /context/{id}/metadata` sent once. `--acl` (repeatable, spelled as on the read commands) replaces the whole access list, `--private` sends an empty list, which the API reads as private, and `--public` sends `__public__`. `--additional-metadata` takes a JSON object. The route needs the collection named, so without `--collection` the CLI reads the item's collection from its row in the default collection, as the MCP server's `hydradb_update` does.
- `hydradb ingest --kind knowledge --text ... --acl <principal>` sets the item's access list at ingest. The API takes no access list for a memory, which it would store unrestricted, or for a file, whose metadata refuses the key, so `--acl` with either is rejected and the error says to use `hydradb update` after ingest.

### Changed

- **`hydradb graph` now documents the Cypher that HydraDB graph collections support (ENG-3448).** Graph collections are moving to a graph engine that supports a subset of openCypher, and `graph load` works on it and on the previous engine. Nodes use integer `id` properties. Writes are a `CREATE` of one node with an integer `id`, one-hop edge patterns, or a batched node upsert (`UNWIND $rows AS row MERGE (n {id: row.id}) SET n:Person, n.name = row.name`). `nodes()`, `relationships()`, `startNode()`, `endNode()`, `shortestPath` and untyped relationships are refused. The README and `graph query --help` list the supported and refused shapes.

  `graph load` now builds the supported upsert shape: `MERGE (n {id: row.<key>}) SET n:<Label>, n.<prop> = row.<prop>, ...`. The old `MERGE (n:<Label> {<key>: row.<key>}) SET n += row` is refused by the server. The `--key` value becomes the node id, so every row must have one that is not null. Every property name must be an identifier, and no value may be an object, a NaN or infinity, or an integer outside the 64-bit range. All are checked before anything is sent, and the error names the row. A row whose `id` field differs from `--key` gets a warning. Anything else is sent and the server rules on it: the previous engine stores string ids, rows with different fields, null and lists, and the newer engine refuses them. When the server refuses a load whose `--key` values are not all non-negative integers, the error adds a hint that the graph engine needs whole-number ids and names those rows.

## 0.2.2 - 2026-11-28

### Fixed

- Every API error now shows the HTTP status and the server's own message, for example `Authentication failed (HTTP 401): malformed API key`. Before, 401, 403, 429 and some 404 and 500 errors printed fixed text in place of both.
- A write (ingest, delete, database create and the connector writes) is sent once when the API answers 5xx. The SDK's retries had sent it up to three times, though the first attempt may already have been applied.
- A non-JSON answer with a 2xx status, such as a proxy's HTML page, now fails with an error that names what came back. Before, `feedback`, `subgraph`, `graph` and the connector catalogue printed it as the result and exited 0.
- `query --title` keeps the `request_id` in its result, as every other query does, so `hydradb feedback` works on it.
- `ingest --kind knowledge --text` now sends `--no-upsert` and `--no-infer`, and refuses `--user-name` and `--markdown`, which apply to memories only. Before, it accepted all four and dropped them.
- The human `list` output says when an item's metadata is hidden and that `-o json` shows it.
- `hydradb-sdk` is pinned exactly to 2.1.7, as the comment on the dependency always said. It was a range.

### Added

- `HYDRADB_TIMEOUT_SECONDS` sets how long one request waits for the API before the command fails. The default is 60 seconds, and the MCP server reads the same name.

## Unreleased

### Fixed

- **`delete` reports the real count (OSS-108).** It printed "Deleted 2" when only one of two ids existed, and exited 0. It now counts from the API's per-id `results`, prints "Deleted 1 of 2", lists the ids that were not deleted on stderr, and exits 1. A short `deleted_count` without per-id results also exits 1.
- **`list` and `verify` never cut an id (OSS-109).** On an 80-column terminal the id was shortened with "…", so it could not be copied into `inspect` or `delete`. The id column now keeps its full width, and the title wraps.
- **JSON-mode errors go to stderr (OSS-110).** `-o json` printed `{"success": false, ...}` on stdout, although the docs say errors go to stderr. stdout now only carries a result.
- **`-o/--output` is accepted after the subcommand (OSS-110).** `hydradb list -o json` failed with "No such option: -o".
- **`--help` no longer shows `<bool>` and `<str>` on every flag (OSS-110).** typer 0.27 and later print the Python type of each option. `typer` is pinned below 0.27.

### Changed

- **File ingest gives each file a stable id made from its path (OSS-106).** The API's own id for an upload is a hash of the content, so an edited file got a new id, the old version stayed searchable, and `--upsert` did nothing for files. `hydradb ingest <files>` now sends an id made from the file's path relative to `--root` (default: the current directory). Ingesting the same path again replaces the stored version, or is refused with `--no-upsert`. Files ingested before this change keep their old ids, so the first re-ingest of each one adds a copy that you can remove with `hydradb delete`. The deprecated `knowledge upload` defaults to no upsert, so it now refuses an edited file that is already stored; pass `--upsert`.
- **File ingest reports one row per file and exits 1 when any file fails (OSS-107).** The table shows the file's relative path, its id and `new` or `updated`. A refused file shows no id, because nothing was stored. A file that is missing, empty, a directory or listed twice is skipped with a reason, and the rest of the batch is still uploaded. An API error on one file (for example 413) fails that file only. 401, 403, 429 and network errors still stop the command. `-o json` adds `file`, `action` and `skipped_count`.
- File parts are sent with a guessed Content-Type. A file without a known extension (`Dockerfile`, `LICENSE`, `Makefile`) is sent as `text/plain` when it is UTF-8 text, so the API accepts it. Before, it went as `application/octet-stream` and was refused. The relative path is stored as `additional_metadata.path`; the API keeps only the file name as the title.
- **`database readiness` exits 3 when the database is not ready (OSS-110).** It exited 0, so a script could not wait on it. `--wait` polls until the database is ready, and `--timeout` (default 300 seconds) sets how long.

### Added

- **`hydradb feedback` — report whether a query's results were actually useful.** `POST /feedback` had no CLI surface. It correlates on one key, the `request_id` from the query's `meta`, and nothing else about the original query is re-sent, so nothing has to be trusted from the client.

  That key was unreachable: the wrapper's `_unwrap` returns `.data` and drops `meta`, so a successful query discarded its own request id before any caller saw it. `query` now carries it into the payload — additive, since `/query`'s data has no `request_id` of its own, so the documented `--output json` shape gains a key and loses none — and prints it with a copy-pasteable `hydradb feedback` line. It prints on an EMPTY result too: a query that found nothing is the case most worth reporting, and the one with no chunk ids to fall back on.

  Ground truth (`--ground-truth-answer`, repeatable `--ground-truth-source-id`) is accepted alongside prose because it is machine-checkable. Source ids are trimmed and de-duplicated before sending, since they are scored and the same document listed twice would weight one piece of evidence as two. `--source` defaults to `user` rather than `agent`: a person at a terminal is a user, and the two populations are separated at write time.

  Hand-rolled rather than routed through `sdk.feedback.submit` (CONTRACT §2 rule 7). The SDK *has* the resource, but `submit` takes an undiscriminated union of `{feedback}` and `{ground_truth}`, and `ground_truth` is itself a union of `{answer}` and `{source_ids}`. Both unions dropped every field their branches share, `request_id` included. It happens to work today only because the models are `extra="allow"`, so the endpoint's required field travels as an accident of pydantic config at two levels of nesting — and sending an answer together with source ids means picking one branch and smuggling the other past it. When the spec is fixed, this is a one-file change back to the SDK.

- **Exact multi-title query filtering.** Repeat `hydradb query --title "…"` to resolve one or more complete document titles to source IDs before the normal semantic or keyword query runs. Matching is case-insensitive, punctuation such as commas is preserved, and combining titles with other server-side query filters narrows rather than widens the search.

- **`hydradb graph` — full Cypher over graph collections you own (BYOG).** HydraDB's graph database offering had no CLI surface at all: `query`, `ingest` and the rest address the memory and knowledge corpora, and the property graphs users model and own end to end were reachable only through the raw API. This adds `graph query`, `graph collections`, `graph load`, `graph database create/delete` and `graph collection delete`. Everything existing is untouched — the two stores are separate, and nothing crosses between them.

  `graph query` takes parameters through `--param k=v` (values parse as JSON when they can, so `--param n=3` is the number 3) or `--params-json`. `--output json` prints the rows verbatim, so `hydradb graph query ... | jq '.[].name'` works without unwrapping an envelope.

  **The CLI does not inspect your Cypher.** There is no `--read-only` flag and no local pre-rejection of unsupported constructs: both would put a second, worse implementation of the server's rules inside a client, able only to agree with the server or to be wrong — and being wrong means refusing a query HydraDB would have run. The server rejects unsupported constructs before executing anything (verified: a query mixing `CREATE` with a procedure call leaves the node count unchanged) and its messages are more specific than the ones the CLI used to produce. Queries are sent verbatim.

  There is deliberately **no** `graph schema` command. HydraDB rejects `CALL db.*` and `CALL apoc.*` outright, and a derived schema is not part of the product — callers discover a collection's structure by querying it (`MATCH (n) UNWIND labels(n) AS l RETURN l, count(*) AS c ORDER BY l`), which the help text and README both show.

  `graph load` chunks a JSON file into batches that fit inside the 256 KiB request cap and the 30s write budget, and `MERGE`s on a key you supply so a load that fails part-way is safe to re-run — a bare `CREATE` would duplicate every row of an already-applied chunk. Rows missing the merge key, an unsafe `--label`, and batches that would exceed the cap are all rejected before anything is sent, so a load never half-applies.

  The 256 KiB request cap and the label/merge-key name rules ARE checked locally, because those are transport and string-building facts the client owns rather than rules about what Cypher means.

  Both destructive commands (`graph database delete`, `graph collection delete`) confirm unless `--yes` is given. `graph database delete` distinguishes a full drop from the case where only the graph collections went because the database was created through the standard database API — reporting that as a full drop would say something is gone that is still there.

- **`HYDRADB_GRAPH_COLLECTION`** sets the default graph collection (default `default`). It deliberately does not fall back to `HYDRADB_COLLECTION`: a context collection names a memory/knowledge partition and means nothing to a graph, so inheriting it would silently point Cypher at a collection you never chose.

### Internal

- `HydraDB.graph` is a hand-rolled `httpx` path rather than an SDK call: the pinned `hydradb-sdk==2.1.2` exposes `context`, `databases`, `connectors` and `webhooks` and has no `byog` resource, so those endpoints are unreachable through it. It reuses the wrapper's existing envelope unwrapping and error translation and raises the same `HydraDBClientError`, so `handle_api_error` treats a BYOG failure exactly like an SDK one. When the SDK grows a `byog` resource, that one class is reimplemented over it and no caller changes. The exact SDK pin (CONTRACT S2 rule 1) is unaffected — there is no generated name to be insulated from yet.
- **`hydradb connectors` — manage the integrations that sync external sources.** Connectors (Slack, GitHub, Notion, Jira, Google Drive, Gmail, HubSpot and 30+ more) could be created from the dashboard and the raw API, but had no CLI surface. This adds the full documented lifecycle — create → discover → configure → sync → poll — plus `providers`, `list`, `get`, `status`, `resources`, `resource add/remove`, `rotate-credentials` and `delete`. Everything existing is untouched.

  `connectors providers` reads the catalogue **from the API**, never from a hardcoded list, so newly supported providers appear without a CLI upgrade. `connectors providers <name>` shows that provider's credential schema alongside the fields it makes filterable (with the `filter_key` you pass to a query's metadata filters) and searchable — noting that searchable fields are folded into one combined text index and cannot be targeted individually.

  `connectors status` renders the sync telemetry the API already carries — last successful and attempted sync, next sync, interval, cycles completed, documents dispatched, active resources — with timestamps as ages, because "12m ago" answers the question someone actually ran the command to settle. A connector with no active resources is called out explicitly, since that is the usual cause of "it synced but nothing appeared".

- **`HYDRADB_CONNECTOR_CREDENTIALS`** supplies connector credentials non-interactively.

### Security

- **Connector credentials are never accepted as a command-line argument.** There is deliberately no `--credentials` flag: a secret in `argv` lands in shell history and is visible to every user on the machine via `ps`, and neither is undoable after the fact. Credentials come from `--credentials-stdin`, from `HYDRADB_CONNECTOR_CREDENTIALS`, or from a hidden interactive prompt driven by the provider's own credential schema — so the prompt asks for exactly the fields that provider requires, and a missing one is named locally instead of failing at create time.

- **Credential values are never echoed back**, in any output mode including `--output json`. Redaction covers nested structures and applies to error paths too. It deliberately does *not* touch the credential *schema* (public metadata describing which fields are needed) or `filter_key` (a field name users need in order to write query filters) — redacting those would corrupt correct output without protecting anything, since the actual secret is always a leaf value.

### Internal

- The wrapper gains a `connectors` resource exposing canonical verbs over the SDK's generated names. This is where CONTRACT S2's firewall is most visibly earned: the SDK's method for rotating a stored credential is generated from OpenAPI summary text and is called `rotate_a_connectors_stored_o_auth_refresh_token`. It is now referenced on exactly one line, behind `rotate_credentials`.
- `_invoke` accepts positional arguments. The connector methods take their path parameters positionally (`connectors.get(id)`, `connectors.delete_resource(id, resource_id)`) unlike the keyword-only database and context methods; without this every one of them raised `TypeError` before a request was built.
- `GET /connectors/providers` has no SDK method, so it goes over a small raw HTTP path that sends the same auth and `API-Version: 2` headers, unwraps by shape, and raises the same `HydraDBClientError` — indistinguishable to callers and to `handle_api_error`.
- Connector responses are mostly **not** enveloped (`GET /connectors` returns a bare `{"connectors": [...]}`). The existing shape check already handled that; it is now covered by a test, because assuming the envelope here would silently report "no connectors" for a populated account.

## 0.2.0 — 2026-07-31

### Removed

- **`database create --embeddings` and `--embeddings-dimension`.** These forwarded
  `is_embeddings_tenant` to the API, which the spec documents as an internal flag. It
  provisions a raw-embeddings collection *instead of* the knowledge and memory
  collections, so the resulting database could not be used by any other command in this
  CLI: `ingest` reported success and then failed asynchronously with `E6004`, `stats`
  showed `row_count: 0`, `query` returned nothing, and `ready_for_ingestion` never
  became true. The raw-embeddings API these databases exist for has no CLI surface.
  `hydradb tenant create` loses the same two flags.

### Fixed

- **`config show` now labels the scope rows `database` and `collection`** instead of
  `tenant_id` / `sub_tenant_id`, matching the vocabulary you set them with. Config file
  keys are unchanged and files holding the old keys keep working, as does the
  `--output json` shape.
- **`database collections` no longer mangles its title** when the database name is long.
  The title moved onto a panel — the shape `database stats`/`readiness`/`monitor` already
  use — instead of a Rich table title wrapped to the table's narrow width.
- **`relations` no longer mangles its title** either. Same cause and same fix: the
  subject/predicate/object columns are narrow, so any ordinary source ID broke mid-token.

### Changed

- **The curl installer now installs from GitHub Releases instead of PyPI.** PyPI
  publishing is paused, so `pip install hydradb-cli` still resolves 0.1.0;
  `curl -fsSL https://cli.hydradb.com/install | bash` picks up the latest release wheel.
  Runtime dependencies continue to resolve from PyPI. `HYDRADB_CLI_VERSION` now selects
  a release tag, and the new `HYDRADB_CLI_REPO` overrides the source repository.
  No change to the shipped package itself.

## 0.1.1 — 2026-07-27

The CLI now talks to the HydraDB v2 API and adopts a consistent vocabulary across every
command. Everything that worked in 0.1.0 still works: each renamed command and flag is
kept as an alias that prints a one-line deprecation warning naming its replacement, so
existing scripts keep running while you migrate.

Warnings always go to stderr, so `--output json` pipelines are unaffected.

### Added

- **New command names**, one verb per action:
  `query`, `ingest`, `list`, `inspect`, `delete`, `relations`, `verify`, `doctor`, and
  `database {create,delete,list,collections,stats,readiness,monitor}`.
- **`--database` / `-d` and `--collection`** to scope any command, replacing
  `--tenant-id` / `--sub-tenant-id`.
- **Environment variables** `HYDRADB_API_KEY`, `HYDRADB_DATABASE`, `HYDRADB_COLLECTION`
  and `HYDRADB_BASE_URL`.
- **Config keys** `database` and `collection`, e.g. `hydradb config set database my-db`.
- **`hydradb database stats`** and **`hydradb database readiness`** as separate commands.
  Previously this data was only available merged together via `monitor`, which is still
  there as the combined view.
- **`hydradb doctor`**, which reports your resolved configuration *and* whether the API is
  reachable. It replaces `whoami`, which only ever showed local config.
- A dependency on the official `hydradb-sdk` package, which now handles all API calls.

### Changed

- `login` saves the `database` and `collection` config keys, and its JSON output gains a
  `database` field. The existing `tenant_id` field is unchanged.
- `login --output json` and every other JSON shape keep their documented `jq` paths, with
  the two exceptions listed under Breaking.
- The "no database specified" error now points at `--database` and
  `hydradb config set database`.

### Deprecated

Each of these still works and warns once, naming its replacement:

| Deprecated | Use instead |
|---|---|
| `memories add`, `knowledge upload`, `knowledge upload-text` | `ingest` |
| `memories list`, `fetch sources` | `list` |
| `memories delete`, `knowledge delete` | `delete` |
| `knowledge verify` | `verify` |
| `recall full`, `recall preferences`, `recall keyword` | `query` |
| `fetch content` | `inspect` |
| `fetch relations` | `relations` |
| `tenant …` | `database …` |
| `whoami` | `doctor` |
| `--tenant-id`, `--sub-tenant-id` | `--database`, `--collection` |
| `HYDRA_DB_*` and `HYDRADB_API_URL` env vars | `HYDRADB_*` (see Added) |

### Breaking (`--output json`)

Two commands change their JSON shape as a direct result of the v2 API migration. The
documented `query … | jq '.chunks[0].chunk_content'` path is **unchanged**.

- **`list`** (and its `memories list` / `fetch sources` aliases): items are now under
  `sources` rather than `user_memories`. Memories and knowledge appear in the same
  `sources` array.
- **`database monitor`** (and the `tenant monitor` alias): returns a merged
  `{ "database", "stats", "readiness" }` object. The individual pieces are now available
  from `database stats` and `database readiness`.

### Fixed

- Ingesting no longer displays `Source ID: unknown` when the server returns the identifier
  as `id`.
- `ingest --kind knowledge --text … --source-id foo` now preserves the ID you supply, so a
  later `delete foo` matches. Previously the server minted its own ID and the delete
  silently failed.
- `delete` of an ID that does not exist no longer reports success — it exits non-zero and
  reports `{"success": false, …}` in JSON mode.
- Ingesting multiple files at once no longer drops files; each is uploaded and the results
  are merged.
- `hydradb --version` reported `0.1.0` regardless of the installed version.
