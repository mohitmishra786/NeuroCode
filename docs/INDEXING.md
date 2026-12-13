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

`POST /graph/update` with absolute file paths:

1. **Resolve the project** from in-process state, or from
   `Project.root_path` in the database (restart recovery).
2. **Classify each path** against the persisted baseline: byte-identical
   files are skipped without parsing; modified/new files are re-parsed
   canonically; deleted files are marked for removal. Unreadable files
   (mid-save) keep their old baseline and retry on the next update.
3. **Compute the importer closure**: the changed modules plus every module
   that imports them — through module edges, symbol edges, or package
   imports (`import pkg`). Closure files are the only ones re-parsed.
4. **Re-link the closure** with the canonical engine and keep the edges
   touching the changed modules.
5. **Commit atomically**: deletes, content clears, node writes, edge
   writes and the revision bump run in one transaction. A failure leaves
   the previous graph, baseline and revision intact; the same request can
   simply be retried.

Unchanged modules and their relationships are never rewritten. The graph
revision only advances after a successful commit.

## Renames and moves

IDs are structural (`project::path::scope`), so a rename is a delete plus
a create. Send both paths in one update request (the watcher does this
automatically). Identity is not tracked across renames in 0.x; a moved
symbol gets a new ID and the old node disappears with its module.

## Interrupted indexing

Every update is a single transaction. A process that dies mid-update
leaves the previous graph and revision unchanged; the next update retries
the same work idempotently (all writes are MERGEs).

## Migration

Databases from earlier versions (no `content_hash`, unscoped IDs) are
never deleted automatically. Re-run `POST /graph/parse` (or the CLI) to
reindex under the current scheme; the first incremental update after that
rebuilds the baseline. Old nodes without the project prefix coexist until
`DELETE /graph/clear` or a reindex of the same project rewrites them.
