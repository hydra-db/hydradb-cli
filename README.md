# HydraDB CLI

Command-line interface for [HydraDB](https://hydradb.com) — manage memories, recall knowledge, and run ingestion directly from the terminal.

---

## Table of Contents

- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Authentication](#authentication)
- [Configuration](#configuration)
- [Commands](#commands)
  - [Global Options](#global-options)
  - [Scope options](#scope-options)
  - [query](#query)
  - [ingest](#ingest)
  - [update](#update)
  - [list / inspect / relations / subgraph / verify](#list--inspect--relations--subgraph--verify)
  - [delete](#delete)
  - [database](#database)
  - [graph (Cypher / BYOG)](#graph-cypher--byog)
  - [connectors](#connectors)
  - [doctor](#doctor)
  - [Deprecated aliases](#deprecated-aliases)
  - [login / logout](#login--logout)
  - [config](#config)
- [Environment Variables](#environment-variables)
- [Running Tests](#running-tests)
- [License](#license)

---

## Prerequisites

| Requirement | Details |
|-------------|---------|
| **Python**  | 3.10 or higher |
| **pipx** (recommended) | Optional. The curl installer uses it when it is on your `PATH` |
| **HydraDB API Key** | Obtain from your HydraDB dashboard |
| **Database** | Required for most API operations |
| **Network access** | Must be able to reach `https://api.hydradb.com` (or your custom base URL) |

The CLI installs four runtime dependencies automatically: `typer`, `httpx`, `rich`, and
`hydradb-sdk`.

---

## Installation

### Using curl

```bash
curl -fsSL https://cli.hydradb.com/install | bash
```

This downloads the wheel for the latest [GitHub release](https://github.com/hydra-db/hydradb-cli/releases) and installs it. Runtime dependencies still resolve from PyPI. The installer needs Python 3.10 or higher.

Run the installer as your user. Do not use `sudo`: the installer stops when it runs as root. To install for root on purpose (for example, in a container or a CI job), set the variable for `bash`, not for `curl`:

```bash
curl -fsSL https://cli.hydradb.com/install | HYDRADB_CLI_ALLOW_ROOT=1 bash
```

In a Dockerfile, set the variable with `ENV`. Also add the bin directory to `PATH`, because a `RUN` line does not read `~/.bashrc`:

```dockerfile
ENV HYDRADB_CLI_ALLOW_ROOT=1
RUN bash -o pipefail -c 'curl -fsSL https://cli.hydradb.com/install | bash'
ENV PATH="/root/.local/bin:$PATH"
```

The installer uses the first method that works:

1. `pipx`, if `pipx` is on your `PATH`.
2. A private virtual environment in `~/.local/share/hydradb-cli/venv` (`$XDG_DATA_HOME/hydradb-cli/venv` if you set `XDG_DATA_HOME`), with a link to `hydradb` in `~/.local/bin`. Python must have the `venv` module and either `ensurepip` or pip 22.3 or higher.
3. `pip install --user`, only if your Python allows it. Debian 12, Ubuntu 24.04 and Homebrew mark their Python as "externally managed" (PEP 668), so pip refuses `--user` there.
4. If no method works, the installer stops and tells you what to install.

On a stock Ubuntu 24.04 or Debian 12 desktop, Python has no pip and no `ensurepip`, so the installer stops. Install one of these packages first, then run the installer again:

```bash
sudo apt install python3-venv   # the smaller package
# or
sudo apt install pipx
```

When you run the installer again, it upgrades the existing install with the same method. If `~/.local/bin/hydradb` exists and the installer did not make it, the installer does not change it. Remove that file, or set `HYDRADB_CLI_FORCE=1` to replace it. If that file is an older `hydradb-cli` that `pip install --user` made, the installer shows the command that removes it.

At the end, the installer runs the new `hydradb --version`. If the version is not the one it installed, it stops with an error.

#### macOS

The `python3` from Apple is Python 3.9, which is too old. Install a newer Python (or pipx) with [Homebrew](https://brew.sh), then run the installer:

```bash
brew install python@3.12   # or: brew install pipx
curl -fsSL https://cli.hydradb.com/install | bash
```

zsh is the default shell on macOS, and `~/.local/bin` is not on your `PATH`. Add it:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
source ~/.zshrc
```

#### Linux `PATH`

If your shell cannot find `hydradb`, add `~/.local/bin` to your `PATH` (bash):

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

On Debian and Ubuntu, `~/.profile` adds `~/.local/bin` when it exists, so a new login shell also finds `hydradb`. If the installer names a different directory (the pipx or pip `--user` bin directory), use that directory instead.

#### Install a specific version

Set the variable for `bash`, not for `curl`. A leading `v` is accepted (`0.2.0` or `v0.2.0`):

```bash
curl -fsSL https://cli.hydradb.com/install | HYDRADB_CLI_VERSION=0.2.0 bash
```

Force reinstall:

```bash
curl -fsSL https://cli.hydradb.com/install | HYDRADB_CLI_FORCE=1 bash
```

### From a GitHub release

```bash
pipx install https://github.com/hydra-db/hydradb-cli/releases/download/v0.2.0/hydradb_cli-0.2.0-py3-none-any.whl
```

> **Note:** PyPI releases are paused. `pip install hydradb-cli` still resolves the older `0.1.0`, so use
> the curl installer or the release wheel above to get the current version.

### From source

```bash
git clone https://github.com/hydra-db/hydradb-cli.git
cd hydradb-cli
pip install .
```

For development (editable install so local changes take effect immediately):

```bash
pip install -e ".[dev]"
```

### Verify the installation

```bash
hydradb --version
# /// hydradb-cli 0.2.0
```

If your shell cannot find `hydradb`, see [Linux `PATH`](#linux-path) or [macOS](#macos).

### Uninstall

Use the command for the method that the installer used. The installer prints the method in the line `Installed successfully with <method>`. These commands remove only what the installer made.

```bash
# pipx
pipx uninstall hydradb-cli

# venv: remove the link and the venv only if the installer made them
d="${XDG_DATA_HOME:-$HOME/.local/share}/hydradb-cli"
[ "$(readlink ~/.local/bin/hydradb)" = "$d/venv/bin/hydradb" ] && rm ~/.local/bin/hydradb
[ -f "$d/venv/.installed-by-hydradb-cli-installer" ] && rm -rf -- "$d/venv"
rmdir -- "$d" 2>/dev/null   # only when it is empty

# pip-user: use the same Python as the installer (the "Using Python X.Y.Z" line)
python3 -m pip uninstall hydradb-cli
```

The venv lines use `XDG_DATA_HOME` when you set it. They delete the venv only when the installer's marker file is in it, and they keep other files in the `hydradb-cli` directory. pipx and pip-user do not use that directory. If you set `HYDRADB_CLI_BIN_DIR`, use that directory in place of `~/.local/bin` in the `readlink` and `rm` lines. For pip-user, if the installer used Python 3.12 and `python3` is another version, run `python3.12 -m pip uninstall hydradb-cli`.

Optional: pip keeps a download cache in `~/.cache/pip` (`~/Library/Caches/pip` on macOS), and pipx keeps shared files in its shared directory (`pipx environment` shows it as `PIPX_SHARED_LIBS`). Other tools use them too, so the uninstall does not remove them.

The CLI keeps its config and API key in `~/.hydradb/`. The uninstall does not remove it. Run `hydradb logout` before you uninstall, or remove `~/.hydradb/` yourself.

---

## Authentication

Authentication needs only an API key. You can list or create databases before
choosing one; scoped data commands need a database flag or a configured default.

### Option A — `hydradb login` (persistent)

Credentials are saved to `~/.hydradb/config.json` (file permissions set to `0600`).

```bash
# Interactive — prompts for the API key
hydradb login

# Non-interactive
hydradb login --api-key YOUR_API_KEY

# Discover or create a database, then choose a default
hydradb database list
hydradb database create my-database
hydradb config set database my-database

# Optionally set a collection and a custom API base URL
hydradb login --api-key YOUR_API_KEY --database YOUR_DATABASE \
              --collection YOUR_COLLECTION \
              --base-url https://custom.api.endpoint
```

### Option B — Environment variables (session-only)

```bash
export HYDRADB_API_KEY=your_api_key
export HYDRADB_DATABASE=your_database
```

> The CLI's older `HYDRA_DB_*` names still work as deprecated aliases and print a
> one-line warning naming the canonical `HYDRADB_*` replacement.

Environment variables take precedence over the config file when both are set.

### Verify your session

```bash
hydradb doctor
```

Displays your resolved API key (masked), database, collection and base URL, whether each value came from the config file or an environment variable, and whether the API is reachable.

### Log out

```bash
hydradb logout
```

Deletes `~/.hydradb/config.json`.

---

## Configuration

The CLI reads settings from two sources (env vars override the file):

| Source | Location |
|--------|----------|
| Config file | `~/.hydradb/config.json` |
| Environment | See [Environment Variables](#environment-variables) |

You can view or update the config file through the CLI:

```bash
# Show current configuration
hydradb config show

# Set a single value
hydradb config set <key> <value>
```

Valid keys: `api_key`, `database`, `collection`, `base_url` (the old `tenant_id` / `sub_tenant_id` keys still work as deprecated aliases).

---

## Commands

### Global Options

These flags go **before** the subcommand:

| Flag | Description |
|------|-------------|
| `--version` / `-v` | Print the CLI version and exit |
| `--output` / `-o` | Output format: `human` (default) or `json` |

Every command supports JSON output, which is useful for scripting and piping:

```bash
hydradb -o json list --type memory
hydradb -o json query "pricing" --type knowledge | jq '.chunks[0].chunk_content'
```

The `--output json` shape is a documented contract: SDK response fields are
preserved across SDK updates. CLI metadata is additive, with the bounded
collision envelopes described below.

---

### Scope options

Every command that reads or writes data accepts these. Both fall back to your saved
config. Login alone does not select a database: use `--database` or
`hydradb config set database <id>` before a scoped operation.

| Flag | Description |
|------|-------------|
| `--database` / `-d` | Database to operate on |
| `--collection` | Collection (partition) within the database |

When the database or the collection for a context command came from a default
(your saved config, or the server's default collection), the response includes a
machine-readable client scope notice in JSON mode, alongside any server warnings.
It reports the database and collection and whether each came from an explicit
flag or a default. Passing both `--database` and `--collection` leaves no default
to report, so no notice is printed or added. An omitted
collection remains omitted on the wire and is reported as `null` with
`collection_source: "server_default"`; the CLI does not guess the server's
collection name. Human output and `--llm` put this notice on stderr, leaving a
piped prompt intact. Overrides apply only to that command, not your saved config.
Server warnings also go to stderr and remain in JSON responses as `warnings`
(or `response_warnings` if the payload already owns `warnings`).
Warning codes and messages are passed through as opaque server notices; the CLI
does not compute default-inference or enrichment counts.

For a query on a unified database, an available envelope `request_id` is added
when the payload has no such key. An equal payload-owned ID needs no extra envelope.
A request-ID collision
(a different payload-owned value, including `null`, an empty string, or `false`)
instead produces an outer object with `data` containing the entire original
response and `request_id` containing the real envelope ID. The client notice is
then added as outer `scope`; backend `scope`, `cli_scope`, `data`, and warning
fields stay inside `data`. Human and `--llm` feedback hints always use the real
envelope ID when available. If the envelope has no ID, the CLI preserves the
payload without inventing one or adding a request-ID collision envelope.

Without a request-ID collision, the scope-only rules are unchanged. The JSON
notice never replaces backend-owned fields; its location depends on which keys
the response already contains:

| Backend response keys | JSON output |
|-----------------------|-------------|
| No `scope` | Original response fields plus `scope` containing the client notice |
| `scope`, but no `cli_scope` | Original response fields, including backend `scope`, plus `cli_scope` containing the client notice |
| Both `scope` and `cli_scope` | An envelope with exactly `data` containing the entire original response and `cli_scope` containing the client notice |

Key presence counts even when a value is `null`. In the envelope case, any
backend `data`, warning fields, and fallback keys remain unchanged inside the
outer `data`. The client notice always has the same fields: `database`,
`collection`, `database_source`, and `collection_source`. Without a client notice,
no scope fields or scope-only envelope are added; query request-ID handling still
applies.

---

### query

Retrieve knowledge or memories — the single entry point for search.

| Option | Description |
|--------|-------------|
| `--type` | Split databases: `all`, `memory` or `knowledge`; omit it for the server default. Omit on unified databases; every explicit selector is refused there |
| `--operator` | Keyword operator: `or`, `and`, `phrase` |
| `--max-results` / `-n` | Maximum results, 1–50 (default `10`) |
| `--mode` / `-m` | Retrieval mode: `fast` or `thinking` |
| `--alpha` | Hybrid search weight (`0.0` keyword → `1.0` semantic) |
| `--recency-bias` | Preference for newer content (`0.0`–`1.0`); omit it for the server default |
| `--graph-context` / `--no-graph-context` | Include knowledge graph relations |
| `--additional-graph-context` | A string hint to guide retrieval; distinct from the linked-chunk map in a split response |
| `--title` | Exact document title to search inside; repeat the flag for multiple titles |
| `--query-explicit-relations` / `--no-query-explicit-relations` | Follow relations declared at ingest (default on) |
| `--llm` | Unified databases: print the server-built `llm_prompt` verbatim, ready to inject into a model call |

```bash
hydradb query "What did the team say about pricing?"
hydradb query "contract terms" --type knowledge --mode thinking --max-results 20
hydradb query "What does the user prefer?" --type memory
hydradb query "pricing AND enterprise" --operator and
hydradb query "Who owns the rollout?" --title "Q3 Roadmap.md" --title "Smith, John"
```

On a **unified database** (see `database create --type unified`) the CLI never
sends `type`. During server rollout, the answer may still be V2, with
`chunks[].chunk_content` and object-valued graph/relation fields, or the unified
shape below. Both can carry a string `llm_prompt`; rendering follows the actual
response body, not the physical layout or the prompt's presence.

The unified body contains `chunks[]`
(`context_id`, `score`, `content`, `enrichment` as a plain string and
`enrichment_kind` beside it, the declared category, either one omitted when
empty), `graph[]` (`origin`, `path_summary` plus triplets),
`forceful_relations[]` (chunks pulled in by relations declared at ingest, each
`chunk` in the same shape as a `chunks[]` item) and `llm_prompt`, a markdown
document (`# Query results`, `## Results`, `## Forceful relations`,
`## Related facts`, `## Temporal facts`, `## Sources`) with numbered results
to cite. The human view renders the first three, with graph paths grouped by
`origin`: query paths (grown from the query's entities) apart from chunk
relation paths (listed under the returned chunk they hang under). `--llm`
prints the prompt on its own; `--output json` preserves the body and adds the
CLI scope notice and any envelope warnings.

`--kind` remains a deprecated alias for `--type`; invalid values or conflicting
selectors fail locally. Relation aliases use this precedence, including explicit
false: `query_explicit_relations` > `follow_forceful_relations` >
`query_forceful_relations` > the server default (`true`). The hint flags
`--additional-graph-context`, `--additional-context` and `--context` must agree:
two of them with different values (an explicit empty string included) fail
locally as a conflict, the way `--type` and `--kind` do, and equal values are
accepted. The canonical hint is a request string; the similarly
named response map is read independently, canonical first and legacy second.
Human output shows its chunks after the numbered results, each labelled `linked`,
because they come from graph links rather than ranking.
Whichever flag sets them, each setting is sent once under its new name,
`query_explicit_relations` and `additional_graph_context`. A server that
predates the rename (hydradb-application #3711) ignores both settings.

Published SDK schemas do not expose all unified or canonical request fields.
The CLI keeps supported legacy calls on the SDK and uses its existing raw v2
transport for unsupported fields. No unpublished SDK release is required.

```bash
hydradb query "What plan is John on?" --llm | my-model-call
hydradb --output json query "What plan is John on?" | jq '.chunks[].context_id'
hydradb query "refund window" --no-follow-forceful-relations
```

The server's envelope `request_id` is the only ID `feedback` correlates on; a
different payload-owned ID must not replace it. For the unified-database JSON
shapes above, read the real ID from `.request_id`, or from `.data.request_id` for
the scope-only collision envelope. This extraction handles both bounded envelopes
and the normal flat body when the server supplies an envelope ID:

```bash
hydradb --output json query "contract terms" | jq -r '.request_id // .data.request_id'
```

---

### feedback

Report whether a query's results were actually useful. It correlates on the
`request_id` that query printed — nothing else about the original query is
re-sent.

| Flag | Meaning |
|---|---|
| `--feedback` / `-f` | What was right or wrong about the results |
| `--rating` | Overall verdict: `positive`, `negative`, `neutral` |
| `--ground-truth-answer` | The answer the query *should* have produced |
| `--ground-truth-source-id` | A source id that should have been retrieved (repeatable) |
| `--source` | Who is reporting: `user` (default), or `agent` for scripted runs |

Ground truth is worth far more than prose: it is machine-checkable, so it can
be scored automatically rather than read by a person.

```bash
hydradb feedback 8f1c0e8a-... --rating positive
hydradb feedback 8f1c0e8a-... -f "returned the 2023 policy, not the current one" --rating negative
hydradb feedback 8f1c0e8a-... \
  --ground-truth-answer "Net 30, per the 2026 MSA" \
  --ground-truth-source-id src_abc --ground-truth-source-id src_def
```

A submission needs at least one of `--feedback`, `--ground-truth-answer` or
`--ground-truth-source-id`; an empty one is refused locally rather than after a
round trip.

---

### ingest

Store a memory, knowledge text, or knowledge file(s). Omission selects the
database's existing layout-aware route: unified databases receive `context[]`
without a type; split databases retain memory text and knowledge file routes.
There is no content classifier, and disabling enrichment does not select a corpus.

| Option | Description |
|--------|-------------|
| `--type` | Split databases: `memory` (default) or `knowledge`. Not used on a unified database |
| `--text` / `-t` | Text to ingest. Use `-` to read from stdin |
| `--title` | Optional title |
| `--source-id` | Client-assigned source identifier (the `--context-id` on a unified database) |
| `--user-name` | Who is speaking (split: memory only; unified: any item, sent as `user_name`) |
| `--infer` / `--no-infer` | Additional memory enrichment (default on); disabling it leaves entity/graph processing enabled |
| `--markdown` | Treat text as markdown |
| `--upsert` / `--no-upsert` | Update existing items with the same id (default on) |
| `--acl` | Principal allowed to see the item, repeatable. Split knowledge text or unified context items. Omit to leave the item unrestricted |

```bash
hydradb ingest --text "User prefers dark mode and weekly email summaries"
hydradb ingest --text "Raw meeting notes..." --no-infer --title "Meeting Notes"
hydradb ingest --type knowledge --text "Q4 pricing: Starter $29, Pro $79" --title "Pricing"
hydradb ingest --type knowledge --text '# Markdown is ordinary text here'
hydradb ingest ./notes.md
hydradb ingest --type knowledge --text "Board notes" --acl alice@corp.com --acl 'group:google:eng@corp.com'
hydradb ingest ./contract.pdf ./notes.docx
echo "piped note" | hydradb ingest
```

`--text`, `--title`, `--source-id`, `--user-name` and `--no-infer` do not
apply to file ingest and are rejected rather than silently ignored. `--markdown` is
accepted on every ingest and sent only as a split memory's `is_markdown`; elsewhere
there is no field for it and the request is the same as without it.

On a **unified database** `ingest` sends one JSON context item (exactly one of
`--text` or `--conversation-file`) and never a `type`. Files and `--type` are
refused there with a message; `--markdown` is accepted and left out of the item,
which has no markdown field; `--user-name` names the speaker.
These options apply there. Except for `--acl` on split knowledge text, they are
refused on a split database:

| Option | Description |
|--------|-------------|
| `--conversation-file` | Path to a JSON list of `{role, content}` turns (roles `user`, `assistant`, `system`); name the user with `--user-name` |
| `--context-id` | Caller-assigned id for the item (server-generated when omitted) |
| `--enrich` / `--no-enrich` | Additional memory enrichment (default on; `--no-infer` means the same); disabling it leaves entity/graph processing enabled |
| `--happened-at` | The event date the item is about, `YYYY-MM-DD` |
| `--attributes` | Declared, filterable attributes as a JSON object |
| `--custom-attributes` | Free-form attributes as a JSON object |
| `--category` | `auto`, `user_preference`, `business_knowledge` or `decision_trace` |
| `--forceful-relation` | A context id this item is declared related to; repeatable |
| `--acl` | A principal allowed to retrieve the item; repeatable |

```bash
hydradb ingest --text "Refund policy: 30-day window." --context-id policy-1 --title "Refund policy" \
  --happened-at 2026-07-29 --attributes '{"team": "support"}' --category business_knowledge
hydradb ingest --conversation-file ./chat.json --context-id chat-w1 --forceful-relation policy-1
```

The 202 lists each item as `results[].source_id`, which is its context id;
poll it with `hydradb verify <context id>`.

On a split database, the API takes an access list at ingest only for knowledge text.
`--acl` with a split memory or a file is rejected: ingest it, then set its access list
with `hydradb update <id> --acl ...`. Unified context items accept `--acl` at ingest.

---

### update

Changes who can see an item, or merges into its additional metadata. The change is sent
once.

| Option | Description |
|--------|-------------|
| `--acl` | Principal allowed to see the item, repeatable. Replaces the whole access list |
| `--private` | Makes the item visible to no principal |
| `--public` | Makes the item visible to every caller |
| `--additional-metadata` | JSON object merged into the item's additional metadata |
| `--collection` | Collection that holds the item. Found for you when it is the default collection |

```bash
hydradb update source_abc123 --acl alice@corp.com --acl 'group:google:eng@corp.com'
hydradb update source_abc123 --private
hydradb update source_abc123 --public
hydradb update source_abc123 --additional-metadata '{"team": "atlas"}'
hydradb update mem_abc123 --acl alice@corp.com --collection support
```

`--acl` sends the complete list, so to add a third principal you pass all three. Pass only
one of `--acl`, `--private` and `--public`. An item outside the default collection needs
`--collection`. `query`, `list`, `inspect`, `relations` and `subgraph` take the same `--acl`
to answer as those principals.

---

### list / inspect / relations / subgraph / verify

Browse and read back what you have stored.

| Command | What it does | Key options |
|---------|--------------|-------------|
| `list` | Lists ingested sources and memories (`--type` is for split databases only) | `--type`, `--page`, `--page-size` |
| `inspect <id>` | Fetches a source's content or a presigned download URL | `--mode` (`content`, `url`, `both`) |
| `relations <id>` | Knowledge graph triplets linked to a source | `--type`, `--limit` |
| `subgraph <id>` | Everything connected to one item — its thread, replies, parents, children, links — traversed breadth-first | `--type`, `--depth`, `--max-sources` |
| `verify <ids...>` | Checks indexing progress of uploaded sources | — |

```bash
hydradb list
hydradb list --type knowledge --page-size 10
hydradb inspect source_abc123
hydradb inspect source_abc123 --mode url
hydradb relations source_abc123
hydradb subgraph source_abc123
hydradb subgraph source_abc123 --depth 2 --max-sources 50
hydradb --output json subgraph source_abc123 | jq '.sources[].source_id'
hydradb verify source_abc123
```

---

### delete

Removes memories or knowledge sources by ID. On a split database it defaults to
`--type knowledge`; on a unified database no kind is sent and `--type` is refused.
Prompts for confirmation unless `--yes` is passed.

```bash
hydradb delete source_abc123 --yes
hydradb delete mem_abc123 --type memory --yes
hydradb delete source_abc123 source_def456 --yes
```

Deleting an ID that does not exist exits non-zero rather than reporting success.

---

### database

Create and manage databases.

| Command | What it does | Key options |
|---------|--------------|-------------|
| `database create <database>` | Provisions a new database; `--type split` or `--type unified` picks the layout. Without `--type`, the server uses its deployment default; existing databases keep their layout | `--type` |
| `database list` | Lists all databases for the authenticated user, with each one's type (`split` or `unified`) | - |
| `database collections [database]` | Lists collections within a database | — |
| `database stats [database]` | Row-count statistics | — |
| `database readiness [database]` | Whether the database is ready for ingestion | — |
| `database monitor [database]` | Merged stats + readiness | — |
| `database delete <database>` | Permanently deletes a database. Asks for confirmation | `--yes` / `-y` |

```bash
hydradb database create my-new-database
hydradb database create my-unified-database --type unified
hydradb database readiness
hydradb database collections
hydradb database delete old-database --yes
```

---

### graph (Cypher / BYOG)

**Cypher** over graph collections you own end to end — HydraDB's graph database offering ([docs](https://docs.hydradb.com/essentials/v2/graph-collections-byog)).

This is a **separate store** from memories and knowledge, and nothing crosses between them: `hydradb query` cannot see graph data, and `hydradb graph query` cannot see memories. Each collection is an independent graph; a query sees exactly one and never another's data.

| Command | What it does | Key options |
|---------|--------------|-------------|
| `graph query <cypher>` | Runs Cypher against one collection | `--param k=v`, `--params-json`, `--database`, `--collection` |
| `graph collections` | Lists the graphs in a graph database | `--database` |
| `graph load <file.json>` | Chunked, re-runnable bulk import of nodes | `--label`, `--key`, `--chunk` |
| `graph database create <name>` | Creates a graph database (ready immediately) | — |
| `graph database delete <name>` | Drops a database and every collection in it | `--yes` / `-y` |
| `graph collection delete <name>` | Drops one collection and its data | `--database`, `--yes` / `-y` |

```bash
# Write: an edge between two nodes with integer ids
hydradb graph query "MERGE (a:Person {id: 1})-[:KNOWS]->(b:Person {id: 2})"

# Read
hydradb graph query "MATCH (p:Person) RETURN p.name AS name ORDER BY name"

# Parameters — always prefer these over string-building
hydradb graph query "MATCH (p:Person {name: \$n})-[:KNOWS*1..3]->(f:Person) RETURN DISTINCT f.name AS name" \
  --param n=Alice

# Bulk import: the --key value becomes the node id. Use whole numbers.
hydradb graph load people.json --label Person --key ext_id

# JSON out — the rows verbatim, so jq works directly
hydradb graph query "MATCH (p:Person) RETURN p.name AS name" --output json | jq '.[].name'
```

A collection is created by its first write, so there is no create-collection command.

**Supported Cypher.** HydraDB is moving graph collections to an engine that supports the
subset of openCypher below. The server refuses other queries with a 400 error before it
changes anything. A deployment that has not moved yet runs the previous engine. It accepts
more Cypher and string ids, and refuses `EXISTS { ... }`, and the ends of a `CREATE` or `MERGE` edge
pattern become new nodes there rather than matching existing ids. `graph load` works on
both.

Writes:

- Every node has an integer `id` property. String ids are refused.
- Create one node with `CREATE (:Person {id: 5, name: 'Ada'})`. A `MERGE` of one node
  is refused: upsert nodes with the batch shape below.
- Create or merge edges as one-hop patterns:
  `CREATE (:Person {id: 1})-[:KNOWS]->(:Person {id: 2})` or
  `MERGE (a:Person {id: 1})-[:KNOWS]->(b:Person {id: 2})`.
- Upsert nodes in a batch. Use exactly one label, and set it with `SET`:
  `UNWIND $rows AS row MERGE (n {id: row.id}) SET n:Person, n.name = row.name`.
- Create edges in a batch, with no labels or properties in the pattern:
  `UNWIND $edges AS e CREATE (a {id: e.src})-[:KNOWS]->(b {id: e.dst})`. A re-run of
  the same batch does not add edges. A single `CREATE` of an edge adds a new edge each
  time it runs.
- Update by id: `MATCH (n:Person {id: 1}) SET n.age = 31`.
- Delete: `MATCH (n:Person) DETACH DELETE n`, `DELETE r` on a typed relationship, or many
  nodes with `UNWIND $rows AS row MATCH (n {id: row.id}) DETACH DELETE n` and
  `{"rows": [{"id": 4}]}`.
- An edge to an `id` that does not exist creates a node with that `id` and no label.
  Load nodes before their edges.
- If you write an existing `id` with a second label, the node gets both labels.
- Refused: a node without an integer id (`CREATE (:Person {name: 'a'})`), `CREATE ... RETURN ...`,
  `MATCH (a), (b) CREATE (a)-[:R]->(b)`, `SET n = $map`, `SET n += row.props`, two labels in
  one upsert (`SET n:A:B`), `FOREACH`, writes inside `CALL { ... }`, and
  `UNWIND $ids AS id MATCH (n {id: id}) ...` (send row maps instead).

Reads:

- Supported: `MATCH` with labels and properties, typed traversal (also bounded
  variable-length, `-[:KNOWS*1..3]->`), `WHERE` (also `IN`), `OPTIONAL MATCH`, `WITH`,
  `ORDER BY` / `SKIP` / `LIMIT`, `count` / `sum` / `avg` / `collect` / `min` / `max`, `CASE`,
  `EXISTS { ... }`, string functions, `type()`, `id()`, `labels()`, `keys()`,
  `properties()`, parameters, map and list literals, and read-only `CALL { ... }`
  subqueries.
- Refused: `nodes()`, `relationships()`, `startNode()`, `endNode()`, `shortestPath`, and
  untyped relationship patterns such as `(a)--(b)` or `()-[r]->()`.
- A read that starts with `UNWIND` unwinds a list of plain values, not maps, such as
  `UNWIND $ids AS i MATCH (p:Person {id: i}) RETURN p.name AS name`.

There is no schema command. Ask the graph what it holds:
`MATCH (n) UNWIND labels(n) AS l RETURN l, count(*) AS c ORDER BY l`.

**Deletes.** A collection leaves the list when its delete succeeds. A very large
collection can need a retry: the command fails, and the next run continues where it
stopped. The storage is retained. Do not write to a collection while you delete it: a write at the same time
can survive the delete.

**The CLI does not inspect your Cypher.** There is no `--read-only` flag and no local
pre-rejection of unsupported constructs. Your query is sent verbatim and the server
rules on it.

The request cap and the `graph load` rules *are* checked locally: the label, the key and
every property name must be identifiers, every row must have a `--key` value that is not
null, and no value may be an object, a NaN or infinity, or an integer outside the 64-bit
range. A row whose `id` field differs from `--key` gets a warning: the node id is the
`--key` value. A `--key` value that is not a non-negative integer is sent: the previous
engine stores it, and the newer engine refuses the load with a hint that it needs
whole-number ids.

Requests are capped at 256 KiB (enforced locally, before upload) and large result sets
are truncated server-side — paginate with `ORDER BY ... SKIP $offset LIMIT $limit`.

### connectors

Managed integrations that sync external sources — Slack, GitHub, Notion, Jira, Google Drive, Gmail, HubSpot and [many more](https://docs.hydradb.com/essentials/v2/connectors) — into a HydraDB database. Once synced, the data is reachable through the ordinary `hydradb query`.

The lifecycle is **create → discover → configure → sync**.

| Command | What it does | Key options |
|---------|--------------|-------------|
| `connectors providers [provider]` | Lists the provider catalogue, or one provider's credential schema and filterable fields | `--category`, `--supported/--all` |
| `connectors list` | Lists connectors with their sync state | `--provider` |
| `connectors get <id>` | Shows one connector | — |
| `connectors status <id>` | Sync health: last run, cycles, documents dispatched | — |
| `connectors create` | Creates a connector | `--provider`, `--name`, `--scope`, `--credentials-stdin`, `--sync-interval` |
| `connectors discover <id>` | Lists resources the provider offers | `--limit`, `--cursor` |
| `connectors configure <id>` | Activates resources and sets sync options | `--resource` / `-r`, `--resources-json`, `--lookback-days` |
| `connectors resources <id>` | Lists configured resources and their fetch health | — |
| `connectors resource add/remove` | Manages one resource row | `--type`, `--collection`, `--yes` |
| `connectors sync <id>` | Triggers an on-demand sync | — |
| `connectors rotate-credentials <id>` | Replaces stored credentials | `--credentials-stdin` |
| `connectors delete <id>` | Deletes a connector | `--yes` / `-y` |

```bash
# What can I connect, and what does it need?
hydradb connectors providers --category messaging
hydradb connectors providers slack

# Create — credentials are piped, never passed as an argument
echo '{"access_token":"xoxb-..."}' | \
  hydradb connectors create --provider slack --scope T01234ABC --credentials-stdin

# See what is available, then activate a subset
hydradb connectors discover <id>
hydradb connectors configure <id> -r C123:channel -r C456:channel --lookback-days 60

# Run a cycle now, then watch it
hydradb connectors sync <id>
hydradb connectors status <id>
```

**Credentials are never accepted as a command-line argument.** There is deliberately no
`--credentials` flag: a secret in `argv` lands in shell history and is visible to any user
on the machine via `ps`, and neither can be undone afterwards. Supply them by piping a JSON
object with `--credentials-stdin`, by setting `HYDRADB_CONNECTOR_CREDENTIALS`, or
interactively when prompted (input is hidden, and the prompt asks for exactly the fields
that provider declares).

Credential *values* are never echoed back either, in any output mode including
`--output json`. The credential *schema* — which fields a provider needs — is public
metadata and is shown in full.

`--scope` is a stable external account identifier (a Slack workspace id, a GitHub org).
Set it when you run more than one connector for the same provider, so documents from
different accounts cannot collide.

Syncing is **asynchronous**: `connectors sync` queues a cycle and returns. A query issued
straight afterwards can legitimately return nothing — poll `connectors status` instead.

The provider catalogue is served by the API and is never hardcoded in the CLI, so newly
supported providers appear without upgrading.

---

### doctor

Reports your resolved configuration and whether the API is reachable.

```bash
hydradb doctor
hydradb -o json doctor
```

---

### Deprecated aliases

Each of these still works and prints a one-line stderr warning naming its replacement.
They will be removed in a future major version.

| Deprecated | Use instead |
|------------|-------------|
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
| `--kind` | `--type` |
| `--context`, `--additional-context` | `--additional-graph-context` |
| `--follow-forceful-relations`, `--query-forceful-relations` | `--query-explicit-relations` |

---

### login / logout

Manage your CLI session credentials.

| Command | What it does |
|---------|--------------|
| `hydradb login` | Saves your API key and default scope to `~/.hydradb/config.json`. Prompts for the key interactively if `--api-key` is omitted in a TTY session. Validates the key against the API when a database is provided. |
| `hydradb logout` | Removes the stored config file. |

See [`doctor`](#doctor) to inspect the resolved session.

---


### config

View and update CLI configuration values without editing the config file manually.

| Command | What it does |
|---------|--------------|
| `config show` | Displays all current settings (API key is masked). |
| `config set <key> <value>` | Sets a single configuration value. Valid keys: `api_key`, `database`, `collection`, `base_url` (the old `tenant_id` / `sub_tenant_id` keys still work as deprecated aliases). |

```bash
hydradb config show
hydradb config set database my-database
hydradb config set base_url https://api.hydradb.com
```

---

## Environment Variables

| Variable | Purpose | Deprecated alias (still read, warns once) |
|----------|---------|-------------------------------------------|
| `HYDRADB_API_KEY` | API key (overrides config file) | `HYDRA_DB_API_KEY` |
| `HYDRADB_DATABASE` | Default database (overrides config file) | `HYDRA_DB_TENANT_ID` |
| `HYDRADB_COLLECTION` | Default collection (overrides config file) | `HYDRA_DB_SUB_TENANT_ID` |
| `HYDRADB_BASE_URL` | API base URL (default `https://api.hydradb.com`) | `HYDRA_DB_BASE_URL`, `HYDRADB_API_URL` |
| `HYDRADB_OUTPUT` | Default output format — `human` or `json` | — |
| `HYDRADB_GRAPH_COLLECTION` | Default graph collection for `hydradb graph` (default `default`) | — |
| `HYDRADB_TIMEOUT_SECONDS` | How long one request waits for the API before the command fails (default `60`) | none |
| `HYDRADB_CONNECTOR_CREDENTIALS` | Connector credentials as a JSON object, for non-interactive `connectors create` | — |

`HYDRADB_GRAPH_COLLECTION` deliberately does **not** fall back to
`HYDRADB_COLLECTION`: a context collection names a memory/knowledge partition
and means nothing to a graph, so inheriting it would silently point Cypher at a
collection you never chose — which reads an empty graph rather than failing.

The canonical `HYDRADB_*` name wins when both it and its deprecated alias are
set. The CLI aliases only its own historical `HYDRA_DB_*` prefix — it does not
read other clients' env prefixes.

---

## Running Tests

Tests use `pytest` and live in the `tests/` directory.

```bash
pip install -e .          # editable install so tests can import the package
pytest                    # runs all tests
```

---

## Documentation

Full documentation is available at [docs.hydradb.com/plugins/cli](https://docs.hydradb.com/plugins/cli).

---

## License

Apache 2.0 — see [LICENSE](LICENSE) for details.
