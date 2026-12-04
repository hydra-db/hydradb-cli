# Changelog

## Unreleased

### Changed

- **The curl installer stops when it runs as root.** A Dockerfile or CI job that runs `curl -fsSL https://cli.hydradb.com/install | bash` as root must now set `HYDRADB_CLI_ALLOW_ROOT=1` for `bash`: `curl -fsSL https://cli.hydradb.com/install | HYDRADB_CLI_ALLOW_ROOT=1 bash`, or `ENV HYDRADB_CLI_ALLOW_ROOT=1` in a Dockerfile. Without it, the installer stops before it writes anything. Run the installer as your user, not with `sudo`.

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

### Added

- **Unified databases (PRO-1618).** `hydradb database create <name> --type unified` provisions a database with ONE corpus instead of separate knowledge and memory corpora, and `database list` shows each database's type. The CLI reads a database's layout once per command from `GET /databases` (`details[].type`) and branches on that, never on a flag: a split database retains its split transport and corpus routing, and a unified database never receives `type`. The check has a 5-second budget and no retries. When it cannot answer (network, timeout, or any HTTP failure but 401, including 403 and 404 for a key that may use the database but not list databases) the command warns on stderr and goes out in the split shape, as it did before layouts existed; if the database then refuses it as unified (`CORPUS_TYPE_UNSUPPORTED`), the command is redone in the unified shape. Only a 401 on the check ends the command, because a rejected key fails the command's own call too. Without `--type`, `database create` leaves the default to the server/configuration.

  On a unified database `query` is a JSON `POST /query` with no `type` and, depending on the server rollout, the answer is either V2RetrievalResult (`chunks[].chunk_content`, object-valued graph/relation fields, and a shared string `llm_prompt`) or the unified structured response (core fields include `chunks[]` with `context_id`, `score`, `content`, `enrichment` as a plain string and `enrichment_kind` beside it; `graph[]` with `origin`, `path_summary` and triplets; `forceful_relations[]`, whose `chunk` has the same shape; `llm_prompt`, a markdown document). The human view renders chunks, graph paths grouped by `origin` (query paths apart from chunk relation paths, each chunk relation listed under the returned chunk it hangs under, matched by `relation.chunk_id`) and, when there are any, the forceful relations; the new `--llm` flag prints the server-built markdown `llm_prompt` verbatim on stdout (feedback hint on stderr) so it can be piped into a model call. `--output json` adds an available envelope `request_id` when the payload has no such key; an equal payload-owned ID needs no extra envelope. A request-ID collision (a different payload-owned value, including null or empty) produces exactly `data` containing the entire original response and `request_id` containing the real envelope ID before client scope is added as outer `scope`. Backend `scope`, `cli_scope`, `data`, and warning fields remain inside `data`. Human and `--llm` hints always use the real envelope ID when available. Without an envelope ID, no request-ID field or ID-collision envelope is invented. Server warning codes and messages remain opaque notices: envelope warnings use `warnings`, or append to `response_warnings` when the payload already owns `warnings`. Without a request-ID collision, the scope-only schema is unchanged: client provenance uses `scope` if absent, otherwise `cli_scope` if absent; if both keys are backend-owned, output has exactly `data` containing the entire original response and `cli_scope` containing client provenance. Key presence counts even for `null`, and the original payload is not mutated. `--follow-forceful-relations/--no-follow-forceful-relations` is forwarded. A parser selects the renderer from actual chunk fields and array-versus-object graph/relation shapes; the shared `llm_prompt` alone never selects the unified renderer. This also applies after a successful physical-unified layout probe, without issuing another query.

  `ingest` on a unified database is a JSON `POST /context/ingest` with the `context` list and one item of exactly one `--text` or `--conversation-file` (a JSON list of `{role, content}` turns), plus `--context-id`, `--title`, `--user-name` (the item's `user_name`), `--enrich/--no-enrich`, `--happened-at` (YYYY-MM-DD), `--attributes` and `--custom-attributes` (JSON objects), `--category`, repeatable `--forceful-relation` (sent as `forceful_relations.context_ids`) and `--acl`, and `--upsert/--no-upsert`. Every value is validated locally and named by turn or flag before an ingest request, including the server's per-item caps (1 MiB of text, a 1024-byte title, a context id of at most 100 characters with no commas). A cold invocation may first read `GET /databases` to resolve the layout; malformed local input never reaches the ingest endpoint. A turn carrying `name` is refused: the server takes a turn as exactly `{role, content}`. Files are refused on a unified database with a message pointing at `--text`; `--kind` is refused there too (`--markdown` is accepted and left out of the item), and the unified-only options are refused on a split database. The 202's `results[].id` is rendered as the item's context id (`source_id` is still read from older servers).

  `list`, `delete`, `relations`, `subgraph` and `inspect` send no `type` on a unified database; an explicit `--kind` is refused there rather than silently dropped, and `delete` keeps its `knowledge` default on a split database. The deprecated aliases that write with a hard-coded kind (`memories add`, `knowledge upload`, ...) are refused on a unified database with a message naming `hydradb ingest`; the read and delete aliases (`recall full`, `recall preferences`, `memories list`, `memories delete`, `knowledge delete`) chose that kind themselves, so on a unified database they drop it and act on the one corpus. `list` shows no per-item type column on a unified database. The unified query and `database create --type` are typed SDK calls; this needs `hydradb-sdk` 2.1.6, which knows the unified request and the unified structured answer, so the pin moves from `>=2.1.4` to `>=2.1.6`. The unified ingest stays a JSON body on the wrapper's raw v2 path (same headers, envelope unwrap and error translation as the SDK path), because the shared `ingest-unified-json` conformance vector requires a JSON body and the SDK sends `context` only as a multipart form field. The conformance vectors gain `ingest-unified-json`.

- **`hydradb feedback` — report whether a query's results were actually useful.** `POST /feedback` had no CLI surface. It correlates on one key, the `request_id` from the query's `meta`, and nothing else about the original query is re-sent, so nothing has to be trusted from the client.

  `query` retains that envelope ID without replacing a payload-owned `request_id`: a missing key is added, an equal ID needs no extra envelope, and a different ID uses the bounded request-ID collision envelope described above. JSON feedback extraction is `jq -r '.request_id // .data.request_id'`, covering a flat response and either collision envelope. Human and `--llm` feedback hints use the real envelope ID whenever supplied, even when the payload owns a different or null ID. They print on an EMPTY result too: a query that found nothing is the case most worth reporting, and the one with no chunk ids to fall back on.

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

### Fixed

- **`ingest --markdown` is accepted on every ingest path.** It is sent only as a split memory's `is_markdown`, as before. Knowledge text, file uploads and unified context items have no markdown field, so there it is accepted without a notice and the request is the one sent without it. File ingest no longer rejects it.
- **Renamed `/query` settings are sent once, under their new names.** `--query-explicit-relations` and its aliases `--follow-forceful-relations` and `--query-forceful-relations` send `query_explicit_relations`; `--additional-graph-context` and its aliases `--additional-context` and `--context` send `additional_graph_context`. No legacy field name is sent, so a server without the rename (hydradb-application #3711) ignores both settings.
- **`query` leaves `type` and `recency_bias` to the server unless you pass them.** Every split query sent `type: all` and `recency_bias: 0.6`, and every unified query sent `recency_bias: 0.6`, so an existing split database searched a wider corpus with a stronger recency tilt than with the released CLI. Without `--type` and `--recency-bias` the request now carries neither, as the released CLI did, and the server applies its own default for the database's layout. A value you pass is sent as given.
- **The scope notice appears only when a default chose the scope.** The `scope` record printed on stderr (and merged into `--output json`) on every context command, including when `--database` and `--collection` were both passed. It is now printed and merged only when the database or the collection came from a default; stdout stays one JSON document either way.
- **Conflicting retrieval hints fail instead of dropping one.** `query --context old --additional-graph-context new` sent only `new` and discarded `old` behind a deprecation warning. Two hint flags with different values now exit 1 with a conflict message, as `--type` and `--kind` do; the same value for both is still accepted.
- **Linked chunks are labelled as linked.** The human view of a split query numbered the `additional_graph_context` chunks among the ranked results, with their low scores, and counted them in "Found N result(s)". They now follow the ranked results labelled `linked`, without a rank or score, and the header counts them separately.
- **The missing-database error points a key-only user at a next step.** It now also names `hydradb database list` and `hydradb database create <name>`, beside `--database` and `hydradb config set database <id>`.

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
