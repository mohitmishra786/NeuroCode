# NeuroCode Indexing

How NeuroCode parses projects, persists indexing state, and applies
incremental updates. All paths (CLI, REST API, watcher) use the same
canonical pipeline and the same persisted baseline.

## Canonical pipeline

`ProjectParser` runs six stages (see
[ARCHITECTURE.md](ARCHITECTURE.md#parser-layer-canonical-pipeline)):
file discovery → package discovery → pure source parsing → symbol
registration → linking → validation. Node IDs are project-scoped:
`project_key::relative/path.py::Class::method`.

## Persisted baseline

The indexing baseline lives **in Neo4j itself** — no sidecar database:

| Data | Where |
|---|---|
| Project identity (key, root path, git remote, index version) | `Project` node |
| File identity + raw content hash | `Module.content_hash` (SHA-256 of file bytes) |
| Symbol hashes | `Class.hash`, `Function.hash` (merkle hashes) |
| Dependencies | `IMPORTS` edges (module→module, module→symbol, module→package) |
| Last successful revision | `Project.revision` (1 after a full parse, +1 per committed update) |
| Parser/index schema version | `Project.index_version` (`INDEX_VERSION`, currently 2) |

Because the baseline is in the database, incremental updates work after a
restart, and CLI ingestion and API ingestion share the same state.

## Incremental updates

`POST /graph/update` with absolute file paths. Every path is routed to
the indexed project that owns it (resolved from the database, deepest
root wins; batches spanning projects are split and applied per project):

1. **Classify each path** against the persisted baseline: byte-identical
   files are skipped without parsing; modified/new files are re-parsed
   canonically; deleted files are marked for removal. Unreadable files
   (mid-save) keep their old baseline and retry on the next update.
2. **Compute the linking closure**: the changed modules, their direct
   importers, and the direct dependencies of both (from stored edges
   and the freshly parsed import statements) — exactly the modules whose
   edges can change. Unrelated modules are never reparsed.
3. **Re-link the closure** with the canonical engine and keep the edges
   touching the changed modules; obsolete packages whose directory was
   renamed away are pruned.
4. **Commit atomically**: deletes, content clears, node writes, edge
   writes and the revision bump run in one transaction. A failure leaves
   the previous graph, baseline and revision intact; the same request
   can simply be retried.

## Incomplete updates and retry recovery

If any required input for a project batch fails to read or parse — including
edited files, unchanged importers, or unchanged dependencies needed during
closure linking — the project batch aborts with `IncompleteIngestionError`
before any Neo4j write runs:

- **Distinction preserved:** confirmed deletions (`not path.exists()`) and
  unresolved imports that never existed in the project proceed normally; only
  present/required inputs that fail to read or parse abort the batch.
- **No partial commits or silent no-ops:** prior nodes, edges, content hashes,
  declaration metadata, and `Project.revision` stay unchanged. `POST /graph/update`
  returns `status: "incomplete"` with the failed path(s) in `errors`. Retrying
  the same edited bytes repairs the graph once the file is readable again.
- **Per-project isolation:** in batches spanning multiple projects, an
  incomplete failure in one project never blocks another project's commit or
  WebSocket broadcast.
- **Watcher recovery:** `WatchService` coalesces duplicate events, retries
  incomplete projects with bounded exponential backoff even when no new
  filesystem event arrives, broadcasts only committed revisions (emitting one
  notification upon retry recovery), reports exhausted retries, and cancels
  pending retry tasks on shutdown. Startup catch-up scans (`start_all_indexed`)
  route unreadable files into the same bounded retry path.

## Full reindexing (reconciliation)

Re-running `POST /graph/parse` (or the CLI) does not merely merge: it
reconciles the stored graph with the parsed state. Deleted files (with
their symbols), removed symbols, renamed-away packages and obsolete
relationships are removed in the same transaction as the new writes,
scoped to the project's ID prefix so unrelated projects are untouched.
A file whose path still exists on disk is never deleted by
reconciliation (a parse error there means "keep the stored graph"). The
revision advances only when the graph actually changed; an equivalent
reindex does not bump it, and the first ingestion of a new project
publishes revision 1.

## Startup catch-up

When the application starts, it resumes watchers for every indexed
project and scans each project's files against the persisted baseline:
changes made while the backend was down (which produce no filesystem
event) flow through the incremental pipeline, advance the revision and
broadcast, so reconnecting clients recover them.

Unchanged modules and their relationships are never rewritten. The graph
revision only advances after a successful commit.

## Renames and moves

IDs are structural (`project::path::scope`), so a rename is a delete plus
a create. Send both paths in one update request (the watcher does this
automatically). Identity is not tracked across renames in 0.x; a moved
symbol gets a new ID and the old node disappears with its module.

## Interrupted indexing, privacy, and recovery

Every incremental update runs in a single atomic transaction. Initial
ingests exceeding Neo4j's per-transaction budget (`>2,500` modules or
`>25,000` relationships) run bounded chunks under an explicit per-attempt
`staging_token` with `Project.published = false` and `revision = 0`:

- **Staged graphs remain invisible to readers:** `list_projects`,
  `get_root_nodes`, `search_nodes`, `get_node_by_id`, impact/source
  queries, watcher startup/routing, and WebSocket `connected` snapshots
  ignore unpublished staged records (`published = false`) while preserving
  all legacy projects whose `published` property is absent.
- **Cancellation & crash recovery:** Chunk loops catch `BaseException`
  (including `asyncio.CancelledError`) and propagate it after bounded,
  owner-scoped cleanup. Each chunk checks `assert_staging_owner` against
  `staging_token` before committing so concurrent writers for one key
  never delete or overwrite another writer's published graph. Retrying
  after an interrupted cleanup or hard process death purges abandoned
  unpublished staging records and publishes `revision = 1` cleanly.

## Checkout relocation (moving roots with identical contents)

When a project key is reindexed from a different checkout directory
(`Project.root_path` changed after canonical path resolution) whose graph
contents, edges, and source ranges match the prior checkout:

- **Ownership refreshes automatically:** `Project` metadata (`root_path`,
  `name`, `remote_url`, `index_version`) and persisted absolute paths
  (`Package.path`, `Module.path`) update atomically, `Project.revision`
  advances cleanly, active `WatchService` registrations swap from the
  orphaned old checkout to the new checkout, and cached Git comparisons
  for that project are invalidated.
- **Old checkouts stay isolated:** Edits and `/graph/update` requests on
  the superseded checkout cannot advance or corrupt the relocated project.
- **Same-root no-op guarantee:** Reindexing an equivalent normalized path
  at the same root with unchanged metadata performs zero Neo4j writes
  and preserves the existing revision. Incomplete relocations abort before
  mutating Neo4j or moving watchers.

## Source ranges

Classes, functions, methods, nested functions, and variables store the
owning module id, a project-relative POSIX path, and an exact span.
Lines are 1-indexed. Columns are 0-indexed UTF-8 byte offsets on that
line. `start_byte` and `end_byte` are 0-indexed UTF-8 offsets into the
file bytes that were hashed; `end_byte` is exclusive. A decorated class
or function starts at the first decorator. `line_number` stays on the
`class` or `def` line. Modules span the whole file. Packages have no
span and are not given a guessed one. The parser reads the file bytes
as UTF-8; a source view of bytes that are not valid UTF-8 is unsupported.

Full indexing, incremental updates, the CLI, and restart catch-up all
write these fields through the same node merge. Re-running
`POST /graph/parse` on unchanged file bytes fills ranges that an older
index left empty, does not bump the revision, and does not rewrite
another project. Node creation also stores a `CONTAINS` edge for each
symbol. That edge is part of the saved graph, including when a variable
is also linked with `DEFINES`, so an equivalent reindex does not treat
it as drift.

`GET /graph/source/{node_id:path}` reads that project-relative path from
the indexed project root. The content hash and the excerpt are taken from
the same read. A missing range stays unsupported until this reindex. The
response does not include the absolute path.

## Migration

Databases from earlier versions (no `content_hash`, unscoped IDs) are
never deleted automatically. Re-run `POST /graph/parse` (or the CLI) to
reindex under the current scheme; the first incremental update after that
rebuilds the baseline. Old nodes without the project prefix coexist until
`DELETE /graph/clear` or a reindex of the same project rewrites them.
