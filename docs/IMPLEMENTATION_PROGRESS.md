# NeuroCode Implementation Progress Tracker

Branch: `feat/local-code-intelligence`
This file is the single source of truth for milestone status. Read it (plus
`docs/IMPLEMENTATION_DECISIONS.md` and `git log`) before continuing work in a
new session. Statuses: Pending / In progress / Implemented / Verified /
Blocked / Deferred (with justification).

---

## Phase 0 — Baseline and architecture analysis

- **Priority:** P0 (prerequisite)
- **Status:** Verified
- **Problem statement:** Establish a trustworthy, independently reproduced
  baseline before any changes, and trace all ten documented workflows.
- **Baseline verification (this machine, branch `feat/local-code-intelligence`
  at `978b7fd` plus uncommitted parser work described in Phase 1):**

  | Check | Command | Result |
  |---|---|---|
  | Backend tests | `backend/.venv/bin/python -m pytest -v` | **88 passed** in 1.84s |
  | Backend lint | `backend/.venv/bin/ruff check .` | All checks passed |
  | Backend types | `backend/.venv/bin/mypy .` | Success: no issues in 49 source files |
  | Frontend install | `npm ci` | Clean (fsevents install-script warning only) |
  | Frontend lint | `npm run lint` | Pass (0 warnings) |
  | Frontend types | `npm run type-check` | Pass |
  | Frontend tests | `npm run test -- --run` | **133 passed** (13 files) in 4.70s |
  | Frontend build | `npm run build` | Pass (built in 595ms) |

  All results match the previously verified main-branch baseline
  (88 backend / 133 frontend / strict mypy / ruff / build).

- **Parser divergence re-measurement on `examples/demo_pkg` (6 modules),
  WITH the uncommitted branch edits applied:**

  | Relationship | Deep parser (`ProjectParser`) | API parser (`TreeSitterParser` + `RelationshipExtractor`) |
  |---|---:|---:|
  | Modules | 6 | 6 |
  | CALLS | 10 | 1 |
  | IMPORTS | 20 | 0 |
  | INHERITS | 1 | 1 |
  | INSTANTIATES (heuristic) | 0 | 1 |

  Manual review of all 10 deep-parser CALLS edges on `demo_pkg` confirms each
  is a genuine, statically verifiable call (imported functions, imported
  class constructors, `self.method`). Dynamic calls (`app.create_guest`,
  `u.display_name`, `super().__init__`) are correctly left unresolved. The
  deep parser's edge set is therefore the correct canonical target; the API
  path's 1 CALLS + heuristic INSTANTIATES is the defective output. On merged
  main (before branch edits) the deep parser produced 8 CALLS / 4 IMPORTS;
  the uncommitted edits fixed import-name extraction and symbol
  qualification, adding the previously missing edges.

- **Workflow trace findings:**
  1. **CLI → Neo4j** (`scripts/parse_codebase.py`, also `neurocode parse` via
     `cli_main.py`): rglob discovery + substring ignore filter →
     `TreeSitterParser.parse_file` per file →
     `RelationshipExtractor.extract_relationships` →
     `bulk_create_nodes`/`bulk_create_relationships`. Module IDs are
     **absolute filesystem paths**. No Package nodes. Hashes computed by
     `HashCalculator` are discarded (nothing persisted).
  2. **API → Neo4j** (`POST /graph/parse`): identical weak engine as the CLI
     path, same absolute-path IDs; seeds an **in-memory** `ChangeDetector`.
  3. **Deep parse → Neo4j** (`scripts/parse_deep.py`): `ProjectParser`
     3-pass, package discovery, project-relative IDs, import-qualified call
     resolution. The only engine that produces the correct demo edge set.
  4. **Graph expansion (browser):** `GET /graph/root` → `get_root_nodes`;
     `GET /graph/expand/{id}` → children + outgoing edges. Frontend caches
     every expansion in IndexedDB keyed by node ID with **no revision or
     invalidation token** — stale cache is undetectable.
  5. **Search/navigation:** `GET /search` → Neo4j full-text index
     (`node_name_search`) with LIKE fallback; `focusNode` walks ancestors
     then expands each level.
  6. **File modification → incremental update:** `POST /graph/update` seeds a
     fresh staged `ChangeDetector` from the in-memory cache, re-extracts
     relationships over **all cached modules**, filters edges whose
     endpoints start with affected module paths, writes inside one
     `graph_update()` transaction (delete → clear → create). Correct in
     shape, but entirely dependent on process-local memory.
  7. **File deletion:** `detect_changes` reports removed hashes;
     `delete_module(path)` removes nodes by ID prefix. After a restart the
     cache is empty, so deletion of a never-cached file is a silent no-op
     and leaves stale graph nodes.
  8. **WebSocket notification:** `broadcast_file_change` /
     `broadcast_graph_update` exist but have **no production caller** — the
     watcher is never started by the app. On message, the frontend calls
     `reset()` + `loadRootNodes()` — a full graph/state reset (viewport,
     selection, expanded branches all lost).
  9. **Restart:** `ChangeDetector` state is per-process; CLI ingestion and
     API ingestion never share a baseline. IndexedDB still serves cached
     roots from the previous session.
  10. **DB failure:** `connect()` returns False → app runs degraded;
      `require_neo4j_client` raises 503; `execute_query` retries transient
      errors (3 attempts, backoff); `close_all()` on shutdown.

- **Technical debt register (feeds later phases):**
  - Two divergent parsing engines with different ID schemes, node sets, and
    resolution semantics (Phase 1).
  - `RelationshipExtractor._resolve_name` ends with a **global bare-name
    fallback** — misattributes calls when symbols share names (Phase 1).
  - `RelationshipExtractor` emits speculative `INSTANTIATES` edges from a
    capitalization heuristic (Phase 1: remove/heuristically flag).
  - `StreamingProjectParser` builds a new `ProjectParser` per chunk, so
    cross-chunk references cannot resolve (Phase 1).
  - `ProjectParser` IDs for symbols nested deeper than one class collapse
    to `file::InnermostClass::name`, colliding across nesting levels;
    nested classes are attached to the module instead of their enclosing
    class (Phase 1).
  - `qualified_to_id` maps a package name (`demo_pkg`) to both the Package
    node and its `__init__.py` module; pass 1 overwrites pass 0 (Phase 1).
  - `/graph/tree` re-parses on demand with absolute-path IDs — inconsistent
    with the stored graph (Phase 1).
  - No project scoping: one database, one implicit project; two checkouts
    or two projects collide (Phase 2).
  - Incremental state is memory-only; no revision, no schema version, no
    persistence (Phase 3).
  - Watcher never wired to app lifecycle; no revision broadcast; frontend
    hard-resets on every update; `DirMovedEvent` ignored (Phase 4).
- **Performance measurement methods available:** `scripts/benchmark.py`
  (min/max/mean/median/stdev over N iterations) for parse/hash/extract/root/
  search; Docker Neo4j 5.26-community for end-to-end runs; no large-repo
  generator exists yet (Phase 8 will add one).
- **Files changed:** none (analysis only; this tracker + decisions log are
  the deliverables).
- **Verification:** all commands in the table above executed 2026-12-13 on
  macOS aarch64, Python 3.11.17 venv, Node 24, Neo4j not running (existing
  Neo4j tests are mock-based; confirmed by 1.84s suite runtime).
- **Commit SHA:** b3fea01 (docs: record Phase 0 baseline and architecture analysis)
- **Next milestone:** Phase 1 — unify parsing engines (canonical pipeline =
  `ProjectParser` semantics for CLI, API, deep, streaming, incremental,
  tree).

---

## Phase 1 — P0 — Unify parsing engines

- **Priority:** P0
- **Status:** Verified
- **Problem statement:** Two divergent parsing engines produced different
  graphs from the same source: the deep parser (relative IDs, packages,
  import-qualified resolution) versus the API/CLI path (absolute-path IDs,
  no packages, global bare-name fallback, heuristic INSTANTIATES edges).
  Measured on `examples/demo_pkg`: 10 CALLS / 20 IMPORTS / 1 INHERITS
  (deep, all hand-verified correct) vs 1 CALLS / 0 IMPORTS / 1 heuristic
  INSTANTIATES (API path).
- **Implementation summary:**
  - Established `ProjectParser` as the single canonical pipeline with
    separated stages: file discovery → package discovery → pure source
    parsing (`parse_source`) → symbol registration (`register_module`) →
    linking (`link`) → validation (`validate_graph`).
  - New public surface for the other engines: `ingest(modules)` links
    pre-parsed canonical modules (incremental path),
    `discover_files()`, and `parse_source`.
  - Nested classes attach to their enclosing class with full scope-path
    IDs (`file::Outer::Inner::method`); nested functions are extracted
    (`file::Class::outer::inner`), contained by their parent function,
    and resolvable from the enclosing scope.
  - `__init__.py` modules are child modules of their package; the package
    node owns the dotted name (no more qualified-name collision).
  - Bare-name resolution is module-scoped only (no global matching);
    wildcard imports emit the module edge only; unresolved calls/imports
    are tracked with locations; CALLS targets restricted to
    function/method/class kinds; output is deduped, sorted, validated.
  - Rewired to canonical: `scripts/parse_codebase.py` (CLI),
    `POST /graph/parse`, `POST /graph/update` (via
    `ChangeDetector(parse_fn=...)` injection + `ProjectParser.ingest`),
    `GET /graph/tree`, `scripts/benchmark.py`, streaming parser (one
    shared ProjectParser; chunks parse in parallel, registration and
    linking centralized — cross-chunk references preserved).
  - `TreeSitterParser`/`RelationshipExtractor` retained as documented
    low-level utilities; no longer used for ingestion.
  - Removed `--max-depth`/`--include-variables` CLI flags so CLI and API
    results are identical by construction (documented in CHANGELOG).
- **Files changed:** `backend/parser/project_parser.py` (rewritten),
  `backend/parser/models.py`, `backend/parser/streaming_parser.py`,
  `backend/parser/tree_builder.py`, `backend/parser/relationship_extractor.py`
  (docstring), `backend/graph_db/neo4j_client.py`,
  `backend/merkle/hash_calculator.py`, `backend/merkle/change_detector.py`,
  `backend/api/routes/graph.py`, `backend/pyproject.toml` (lint/type
  excludes for fixture data), `scripts/parse_codebase.py`,
  `scripts/parse_deep.py`, `scripts/benchmark.py`, docs (ARCHITECTURE, API,
  CHANGELOG).
- **Tests added:** `tests/test_canonical_graph.py` (31 golden +
  equivalence tests), 5 new tests in `tests/test_graph_updates.py`
  (incremental == full parse, update-requires-project, outside-project
  rejection, failed-write retry with canonical baseline).
- **Verification commands & results:**
  - `pytest`: **122 passed** (88 baseline + 34 new)
  - `ruff check .`: all checks passed
  - `mypy .` (strict): no issues in 50 source files
  - Frontend: 133 tests passed, build unaffected (no API shape changes;
    IDs remain opaque strings to the UI)
- **Parser accuracy result (corrected demo graph, all paths now emit
  this):** 2 packages, 6 modules, 28 CONTAINS, 3 DEFINES, 20 IMPORTS,
  10 CALLS, 1 INHERITS, 0 heuristic edges, 0 validation errors. Every
  CALLS edge individually verified against the source; 11 distinct
  unresolved call names correctly tracked (e.g. `app.create_guest`,
  `super().__init__`, `text.lower`) with no speculative edges. Compared
  to the pre-branch API path (1 CALLS/0 IMPORTS/1 INSTANTIATES) every
  added edge is explained: constructor calls through imported names
  (User, AdminUser, Application), imported function calls
  (format_email, slugify), self-method calls (register), and module-edge
  + symbol-edge IMPORTS pairs per from-import statement.
- **Remaining limitations (documented):**
  - Inherited `self.method` calls resolve only against the defining
    class (not the MRO); `from pkg import module_name` links the module
    IMPORTS edge to the package node.
  - `POST /graph/update` requires the project to have been parsed in the
    same process (no persisted baseline yet — Phase 3).
  - Obsolete unchanged→changed CALLS edges are not pruned when a caller
    stops calling a still-existing symbol (pre-existing limitation,
    addressed with full edge replacement in Phase 3).
  - Definitions inside compound statements (`if`/`for`) are not
    extracted; their calls attribute to the enclosing function.
- **Commit SHA:** ffa009b (tests/fixtures) + 7b8dbc0 (implementation),
  both on `feat/local-code-intelligence`.
- **Next milestone:** Phase 2 — stable project-scoped graph identities.

---

## Phase 2 — P0 — Stable graph identities

- **Priority:** P0
- **Status:** Verified
- **Problem statement:** Node IDs were bare project-relative paths (and
  absolute paths before Phase 1), so two projects sharing a relative path
  collided in one database (MERGE-by-id would fuse them), and IDs were not
  stable across machines/checkouts.
- **Implementation summary:**
  - New `parser/project_identity.py`: key detection with explicit override
    → normalized git origin remote → root directory name; `INDEX_VERSION
    = 2`; keys sanitized to never contain `::`.
  - All node IDs are now `project_key::relative/path.py::Class::method`;
    `ProjectInfo` model + `Project` Neo4j node (root path, remote URL,
    index version, last indexed) CONTAINS-ing root packages.
  - API: `project` field on `POST /graph/parse`; `GET /graph/projects`;
    `?project=` on `/graph/root` and `/search`; all node routes converted
    to `:path` with specific routes ordered before the bare route (route
    matching verified end-to-end for slashed IDs).
  - CLI: `--project` on `parse_codebase.py`, `parse_deep.py` and
    `neurocode parse`; scripts persist the Project node.
  - Incremental updates track the session project key; affected-module
    matching now uses full scoped-ID prefixes.
  - Migration: documented in docs/API.md — existing graphs are never
    auto-deleted; reindex via `POST /graph/parse` per project.
  - Rename/move semantics documented: IDs are structural; a rename is a
    delete+create on the next update; no cross-rename identity tracking
    in 0.x.
- **Files changed:** `backend/parser/project_identity.py` (new),
  `backend/parser/project_parser.py`, `backend/parser/streaming_parser.py`,
  `backend/parser/models.py`, `backend/graph_db/schema.py`,
  `backend/graph_db/neo4j_client.py`, `backend/api/routes/graph.py`,
  `backend/api/routes/search.py`, `backend/cli_main.py`,
  `scripts/parse_codebase.py`, `scripts/parse_deep.py`, docs (API,
  ARCHITECTURE, CHANGELOG), golden fixture data re-scoped.
- **Tests added:** `tests/test_project_identity.py` (16 tests: URL
  normalization, detection precedence, two-checkouts-same-IDs,
  same-relative-path isolation, route-level project persistence and
  filters); golden fixtures updated to scoped IDs.
- **Verification commands & results:**
  - `pytest`: **138 passed** (122 + 16 new)
  - `ruff check .` / `mypy .` (strict): clean (52 source files)
  - Route matching with slashed project keys verified via TestClient
    (six URL forms all reach their intended handler; 503 = no DB, not a
    route miss)
- **Acceptance criteria status:**
  - Two checkouts, same logical project → equivalent canonical IDs:
    **verified** (`test_two_checkouts_produce_equivalent_ids`, real git
    remotes)
  - Two projects with `src/main.py`-style collisions isolated:
    **verified** (`test_different_projects_with_same_relative_path_stay_isolated`)
  - Repeated indexing creates no duplicate entities: MERGE-by-id (IDs
    deterministic per key); engine-level determinism tests green; DB-level
    integration check scheduled with the Phase 3 disposable-Neo4j suite
  - Every node ID fetchable/expandable/searchable/navigable: route
    matching verified for `:path` IDs; handlers match by exact ID
  - CLI/API identity consistency: same detection logic, same engine;
    explicit `project` accepted by both
- **Remaining limitations:**
  - The explorer UI does not yet offer a project picker; unscoped
    `/graph/root` shows all projects' roots mixed (documented; UI work is
    Phase 12)
  - Git detection shells out to `git config` (no git dependency in
    Python); non-git directories fall back to directory name, which is not
    stable across renames of the checkout directory
- **Commit SHA:** 1ed1568 (`feat(graph): introduce stable project-scoped
  identities`).
- **Next milestone:** Phase 3 — persistent incremental indexing.

---

## Phase 3 — P0 — Persistent incremental indexing

- **Priority:** P0
- **Status:** Verified
- **Problem statement:** The change baseline lived only in process memory.
  Restarting, or indexing through the CLI and then updating through the
  API, lost the baseline: deletions went undetected, updates re-derived
  everything, and there was no revision or schema version.
- **Implementation summary:**
  - The indexing baseline now lives in Neo4j: `Module.content_hash`
    (SHA-256 of file bytes), `Class.hash` / `Function.hash` (merkle symbol
    hashes, filled by `HashCalculator.hash_tree` at ingestion), `Project`
    node records root path, remote, `index_version` and a monotonic
    `revision` (1 after full parse, +1 per committed update).
  - `POST /graph/update` was rebuilt around the persisted baseline:
    project resolution from session state **or** `Project.root_path`
    (restart recovery), byte-hash short-circuit (unchanged files are not
    parsed), canonical re-parse of changed files, **importer-closure
    linking** (changed files + modules importing them through any import
    form), edges filtered to those touching changed modules, and one
    atomic transaction including the revision bump. Unreadable mid-save
    files keep their old baseline and retry later.
  - CLI scripts persist the same baseline (hash_tree before writes), so
    CLI and API ingestion share one baseline.
  - Schema init deduplicates DDL statements that previously raced under
    the parallel gather (an existing latent bug surfaced by the
    integration suite).
- **Files changed:** `backend/parser/models.py` (hash fields,
  `content_hash`), `backend/parser/project_parser.py` (content hash),
  `backend/merkle/hash_calculator.py` (symbol-hash persistence),
  `backend/graph_db/neo4j_client.py` (hash storage, DDL dedup, new
  persistence-state queries: `find_project_for_path`,
  `get_module_baselines`, `get_importers`, `bump_revision`),
  `backend/api/routes/graph.py` (update flow rewrite, revision),
  `scripts/parse_codebase.py`, `scripts/parse_deep.py`, docs.
- **Tests added:** `tests/test_graph_updates.py` rewritten around a
  transactional in-memory store (restart recovery, rollback+retry,
  no-op, closure-only parsing, incremental==full); new
  `tests/test_incremental_integration.py` (6 tests) against a disposable
  Dockerized Neo4j 5.26.
- **Verification commands & results:**
  - `pytest`: **146 passed** in 22.8s (integration suite spins up a real
    disposable Neo4j container; skipped automatically when Docker is
    unavailable)
  - `ruff check .` / `mypy .` (strict): clean (53 source files)
- **Acceptance criteria status (integration-verified where marked):**
  - Index → restart → modify + rename + delete + dependency change →
    incremental update == clean full reindex: **verified**
    (`test_index_restart_update_matches_clean_reindex`, exact node and
    edge snapshot equality)
  - No-op update performs no unnecessary writes: **verified** (graph
    snapshot and revision unchanged)
  - Failed transaction leaves the previous graph intact; retry succeeds:
    **verified** (snapshot equality after failure; retry bumps revision)
  - Retrying a failed update succeeds: **verified**
  - Unchanged files are not reparsed: **verified** (parse_source
    instrumentation: only changed file + importers parsed; isolated
    files untouched)
  - CLI and API ingestion share the persisted baseline: **verified by
    construction** (both persist identical baseline fields; API update
    resolves CLI-indexed projects from the DB)
- **Remaining limitations:**
  - Variable nodes carry no symbol hash (variables do not drive
    incremental counts; documented)
  - Post-restart node counts (`nodes_added/modified/removed`) are
    computed against persisted symbol hashes — correct for databases
    indexed under the current version; older databases without symbol
    hashes report file-level effects until reindexed
  - The watcher is not yet wired to this flow (Phase 4)
- **Commit SHA:** 0dac3ff (`feat(indexing): persist incremental graph
  revisions`).
- **Next milestone:** Phase 4 — complete live file watching.

---

## Phase 4 — P0 — Complete live file watching

- **Priority:** P0
- **Status:** Verified
- **Problem statement:** The watcher, debouncer and WebSocket broadcast
  helpers existed but were never wired to the application: watchers were
  never started, `broadcast_graph_update` had no caller, broadcasts
  carried no revision, and the frontend hard-reset the entire graph
  (`reset()` + `loadRootNodes()`) on every file change, losing selection,
  viewport, expansions and search. `DirMovedEvent` was ignored.
- **Implementation summary:**
  - New `watcher/service.py`: `WatchService` starts/stops per-project
    watchers (`ensure_watching` after ingestion, `start_all_indexed` at
    startup, `stop_all` at shutdown), routes debounced batches through
    `graph.apply_file_changes` (the same incremental pipeline as
    `POST /graph/update`), and broadcasts `graph_updated` **only after the
    transaction commits**, with the revision and affected canonical module
    IDs.
  - `api/main.py` lifespan binds the event loop, resumes watchers for all
    indexed projects at startup, and stops them at shutdown.
  - `PythonFileHandler.on_moved` handles `DirMovedEvent` by expanding the
    move into per-file (deleted, created) pairs.
  - WebSocket `connected` handshake now carries each project's current
    revision for missed-event recovery; `graph_updated` carries revision +
    affected modules.
  - Frontend: `treeStore.applyGraphUpdate(affected, revision)` performs
    targeted IndexedDB invalidation and branch re-expansion while
    preserving selection, viewport, zoom, search and breadcrumbs;
    `refreshAfterReconnect(revision)` recovers missed events the same
    way (clear caches, re-expand previous branches, restore selection if
    alive). `useWebSocket` consumes the new payloads and no longer resets.
  - Cache service gained `deleteChildren(id)` / `deleteNode(id)` for
    targeted invalidation.
- **Files changed:** `backend/watcher/service.py` (new),
  `backend/watcher/file_watcher.py`, `backend/api/main.py`,
  `backend/api/routes/graph.py` (public `apply_file_changes`, affected
  module details), `backend/api/routes/websocket.py`,
  `backend/graph_db/neo4j_client.py` (revision in project listing),
  `frontend/src/stores/treeStore.ts`,
  `frontend/src/hooks/useWebSocket.ts`, `frontend/src/services/cache.ts`,
  docs (ARCHITECTURE, API, CHANGELOG).
- **Tests added:** integration
  `test_file_changes_flow_through_watcher` (real filesystem event →
  debouncer → incremental update → revision bump; duplicate event
  collapse asserted) plus 4 frontend tests
  (`treeStore.graphUpdate.test.ts`: re-expand + selection preserved,
  selection dropped when node disappears, unrelated branches untouched,
  reconnect recovery).
- **Verification commands & results:**
  - Backend: **147 passed** (7 against disposable Neo4j), ruff clean,
    strict mypy clean (54 files)
  - Frontend: **137 passed**, lint clean, type-check clean
  - **Live verification** (`scripts/verify_phase4_live.py`, real uvicorn
    + Dockerized Neo4j + WebSocket client, throwaway copy of
    `examples/demo_pkg`): modify → broadcast revision 2 with affected
    module; add file → revision 3; delete file → revision 4; rename →
    revision 5 with both old and new module IDs (delete+create, no
    duplicates); **server restart → watchers resumed from the database →
    post-restart modification → revision 6**. All checks passed.
- **Remaining limitations:**
  - Browser-level state preservation is verified through store/hook unit
    tests; full browser automation runs in Phase 13.
  - The reconnect revision comparison is per-process (single
    `graphRevision`); a multi-project selector arrives with the Phase 12
    UI work.
- **Commit SHA:** 31129cb (`feat(watcher): synchronize live repository
  changes`).
- **Next milestone:** Phase 5 — change impact analysis.

---

## Phase 4.5 — Graph correctness and reliability (independent review remediation)

- **Priority:** P0 (blocking Phase 5)
- **Status:** Verified
- **Problem statement:** An independent review of commit `6e6b779`
  reproduced four integration failures against a real disposable Neo4j:
  1. incremental updates silently lost the changed module's outgoing
     dependency relationships (a comment-only edit dropped three edges);
  2. after indexing two projects, the older one could no longer be
     updated (HTTP 400 — process-wide single-project session state);
  3. full reindexing retained deleted files (MERGE-only ingestion never
     reconciled obsolete entities);
  4. `Project-[:CONTAINS]->Package` links were never created (the
     project was linked before the packages existed; `root_count` stayed
     0).
  Code review additionally flagged per-project WebSocket revision
  tracking and frontend reconciliation correctness.
- **Reproduction:** all four failures reproduced as
  `tests/test_review_regressions.py` before any fix (5 failing tests
  against the reviewed commit).
- **Fixes (one per task, each with regression tests first):**
  1. `e661305` — the incremental dependency closure now includes the
     outgoing dependencies of the changed modules and their importers,
     from both stored edges and the freshly parsed import statements;
     package targets expand by qualified-name prefix. Unrelated modules
     are still never reparsed (closure = changed + direct importers +
     direct dependencies).
  2. `6cbc823` — every update path is resolved to its owning project
     from the database (deepest root wins, nested roots supported);
     batches spanning projects are split and applied per project with
     independent revisions; watchers route through the same splitting;
     the session-root globals are gone (also removed a self-deadlock:
     the mutation lock is taken only inside `apply_file_changes`).
  3. `dd4cea5` — full ingestion is now a reconciliation shared by CLI
     and API (`graph_db/ingest.store_project_index`): obsolete modules
     (with symbol subtrees), packages, symbols and edges are deleted in
     the same transaction that stores the new graph, guarded by on-disk
     existence so parse failures never delete live modules; deleting
     the last file empties the project; the revision advances only when
     the graph changed (and a brand-new project publishes revision 1
     without a double bump).
  4. `652df40` — `link_project_roots` runs after packages are stored
     (parse route, incremental update flow, both CLI scripts);
     repeated indexing is idempotent.
  5. `d2102fa` — per-project revision tracking on the client: the
     review's masking example (A@100 hides B@3→4) is covered by a pure,
     tested message processor; duplicate/out-of-order messages are
     ignored; overlapping recovery refreshes are serialized.
  6. `33dfe92` + `b686e59` — frontend reconciliation rewritten (see
     below), plus three additional real defects the browser automation
     exposed.
  7. `5313ad5` — differential integration suite (see below); it exposed
     and fixed two more defects: incremental updates never pruned
     renamed-away package nodes, and unresolved symlinked paths
     (macOS `/var` → `/private/var`) failed the project containment
     check.
- **Additional real defects found and fixed while verifying against the
  real stack (all with regression tests):**
  - The expand route omitted `child_count` for children, so no node
    beyond level two could ever be expanded in the UI.
  - The application attempted exactly one Neo4j connection at startup;
    containerized databases routinely need tens of seconds, leaving the
    API permanently degraded (`NEO4J_STARTUP_RETRY_SECONDS = 90`).
  - Changes made while the backend was down were unrecoverable (no
    filesystem event, no revision advance); the watch service now scans
    each indexed project against its persisted baseline on startup and
    flows differences through the incremental pipeline.
  - Response validators rejected the backend's JSON `null` optional
    fields — the graph **never rendered** against the real API.
  - The WebSocket URL was hardcoded to port 8000 regardless of the
    configured API base.
  - `refreshAfterReconnect` kept stale cache entries, so re-expansion
    allocated duplicate-suffixed IDs and destroyed expansion/selection
    state; it now rebuilds the cache from scratch.
  - Programmatic selection now sets React Flow's own `selected`
    property, so restored selection is visually identical to a click.
- **Files changed (main):** `backend/api/routes/graph.py`,
  `backend/graph_db/ingest.py` (new), `backend/graph_db/neo4j_client.py`,
  `backend/api/main.py`, `backend/watcher/service.py`,
  `scripts/parse_codebase.py`, `scripts/parse_deep.py`,
  `frontend/src/stores/treeStore.ts`,
  `frontend/src/hooks/useWebSocket.ts`,
  `frontend/src/types/graph.types.ts`,
  `frontend/e2e/live-graph.mjs` (new, `npm run test:e2e`),
  test suites (`test_review_regressions.py` new,
  `test_differential.py` new, `test_incremental_integration.py`,
  `test_graph_updates.py`, `test_project_identity.py`,
  `treeStore.graphUpdate.test.ts`, `websocketRevisions.test.ts`,
  `graph.types.test.ts`).
- **Verification results (at HEAD `bc1c2d2`):**
  - Backend: **179 passed** (39 against real disposable Neo4j), ruff
    clean, strict mypy clean (57 files)
  - Frontend: `npm ci` clean, lint clean, type-check clean, **150
    passed**, production build passes
  - **Browser automation** (`node e2e/live-graph.mjs`: real Chromium +
    Vite dev server + uvicorn + WebSocket + disposable Neo4j): 14/14
    checks — graph render, 3-level expansion, method selection,
    automatic add, live delete, rename without duplicates, edit with
    preserved selection/branches, backend-restart reconnect recovery
    with missed changes caught up and selection preserved
  - **Live WebSocket verification** (`scripts/verify_phase4_live.py`):
    modify→rev 2, add→3, delete→4, rename→5 (both paths), server
    restart → watcher resumed → rev 6; all passed
  - **CLI vs API ingestion equivalence** (real database): CLI index of
    checkout A + API reindex of checkout B under one project key equals
    a fresh single index exactly (32 nodes/65 edges compared with
    labels, qualified names, content hashes, lines and edge properties)
- **Remaining limitations:**
  - The explorer still has no project picker (unscoped `/graph/root`
    mixes projects); Phase 12 UI work.
  - The startup catch-up scan reads every indexed file once at boot;
    bounded and non-parsing, but Phase 8 should measure it on 10k-file
    repositories.
  - Browser automation is a manual npm script, not part of CI (needs
    Docker + a display-free Chromium); CI runs the disposable-Neo4j
    pytest suites instead.
- **Commit SHAs:** e661305, 6cbc823, 652df40, dd4cea5, d2102fa,
  33dfe92, b686e59, 5313ad5 (+ docs commits).
- **Next milestone:** Phase 5 — change impact analysis (now unblocked).

---


## Phase 4.6 — Graph integrity and indexing correctness (second review)

- **Priority:** P0 (blocking Phase 5)
- **Status:** Verified
- **Problem statement:** A second independent review of commit `53b392c`
  confirmed the four Phase 4.5 fixes and reproduced five new failures
  against fresh disposable databases:
  1. previously unresolved imports stayed unresolved when the dependency
     appeared (creating `lib.py` after indexing `from lib import
     helper` missed all three app relationships);
  2. overlapping indexed roots corrupted each other (updating the child
     project deleted symbols from the parent — mutations matched by
     absolute filesystem path);
  3. a transient read failure during full reindex deleted four valid
     relationships (obsolete-edge cleanup ran on an incomplete parse);
  4. newly added files lost package ownership (no
     `pkg -> pkg/new.py` CONTAINS edge — the file appeared as an
     unrelated root);
  5. removing `__init__.py` left a stale package (cleanup keyed on
     directory existence, not package semantics).
  Frontend ESLint additionally failed with 41 errors from the e2e
  script.
- **Fixes (one per task, regression tests first at
  `tests/test_phase46_regressions.py` — 21 tests):**
  1. `c372093` — every module persists its declared dotted import
     targets (resolved and unresolved, symbol-qualified); a reverse
     lookup (`get_declaring_importers`) finds importers whose
     declarations match or extend the changed modules' qualified names,
     closing the incremental linking over previously-missing
     dependencies after restarts and across projects.
  2. `7828d27` — `delete_module`/`clear_module_contents` replaced by
     ID-based `delete_module_by_id`/`clear_module_contents_by_id`;
     filesystem paths are reserved for discovery and ownership
     resolution only. Overlapping roots keep explicit semantics.
  3. `15017dd` — ingestion completeness semantics: any parse failure
     raises `IncompleteIngestionError` BEFORE writing; the API returns
     status `incomplete` with the failed paths; graph, baseline and
     revision are untouched; retry produces an exact clean match.
  4. `93a3367` — package discovery walks the ancestor directories of
     every file in the update set; each discovered package adopts its
     not-yet-contained direct modules (`link_package_children`).
  5. `f7f2fd8` — a directory is a package only while it contains
     `__init__.py` (`is_package_dir`), applied to both incremental
     stale-package checks and full-ingest reconciliation; PEP 420
     namespace packages are explicitly not modeled.
  6. `8c8d8a9` — ESLint block for `e2e/**/*.mjs` with Node + browser
     globals (the script runs in Node and injects browser callbacks);
     unused imports removed; the file stays covered by lint.
  7. `68fb964` — differential snapshots cover the Project node,
     project-to-root containment, declared imports, cross-project
     relationships, orphaned symbols, duplicate nodes and revision
     monotonicity; accumulated-sequential and revision-regression
     scenarios added; browser checks extended 13 -> 16 (package-correct
     placement, no duplicate roots, __init__.py hierarchy change,
     explicit viewport/zoom assertion). The expanded coverage exposed
     two real store defects — ancestor packages of brand-new files
     were never re-expanded (and their IndexedDB child listings never
     invalidated), and parent re-expansion duplicated React keys
     because the node's subtree and outgoing edges were not dropped
     before refetching — both fixed and covered.
- **Verification results (at HEAD `68fb964`):**
  - Backend: **202 passed** (60 against real disposable Neo4j), ruff
    clean, strict mypy clean (58 files)
  - Frontend: `npm ci` clean, lint clean (exit 0), type-check clean,
    **151 passed**, production build passes
  - **Browser automation** (`npm run test:e2e`): **16/16 checks**
  - **Live WebSocket verification** (`scripts/verify_phase4_live.py`):
    modify -> rev 2, add -> 3, delete -> 4, rename -> 5, server
    restart -> watcher resumed -> 6 — all passed
  - **CLI vs API ingestion equivalence** (real database): CLI index of
    checkout A + API reindex of checkout B under one project key equals
    a fresh single index exactly (32 nodes / 65 edges with labels,
    qualified names, content hashes, lines and all relationships)
- **Remaining limitations:**
  - The CLI script still attempts a single connection at startup (the
    bounded retry lives in the API lifespan); documented.
  - Namespace packages (PEP 420) are not modeled — removing an
    initializer demotes the directory's modules to root modules.
  - The reviewer's transient Neo4j schema-init warning was not
    reproduced locally; container fixtures use unique names and random
    ports, and tests re-run cleanly in sequence.
- **Commit SHAs:** c372093, 7828d27, 15017dd, 93a3367, f7f2fd8,
  8c8d8a9, 68fb964, df25b30, 553929a (+ docs).
- **Post-review incremental closure integrity remediation (at `553929a`):**
  - **Reproduced defect:** `test_incremental_closure_read_failure` previously
    passed `gamma.py` unmodified (content-hash match short-circuited before
    closure parsing). With a comment-only edit on either `gamma.py` (while
    `alpha.py` raised `OSError`) or `alpha.py` (while `gamma.py` raised
    `OSError`), `_apply_updates` / `_parse_closure` logged `closure_parse_failed`,
    committed `revision=2` with the edited file's new `content_hash`, and
    dropped `alpha.py -> gamma.py::helper` (`IMPORTS`),
    `Alpha::call_helper -> gamma.py::helper` (`CALLS`), and (in the second
    direction) `alpha.py -> gamma.py` (`IMPORTS`). Retrying the unchanged edit
    bytes returned `[]` and left the edges permanently lost.
  - **Fix implemented:**
    - `backend/api/routes/graph.py`: `_apply_updates` now aborts a project's
      batch with `IncompleteIngestionError` before any Neo4j write whenever any
      changed path, unchanged importer, or unchanged dependency fails to read
      or parse; `apply_file_changes` isolates failures per project (carrying
      `committed_results`, `failed_projects`, and `failed_batches` on
      `IncompleteIngestionError`); `POST /graph/update` returns
      `UpdateResponse(status="incomplete", errors=...)` without marking
      incomplete batches completed or no-op.
    - `backend/watcher/service.py`: `WatchService` coalesces duplicate/pending
      retry events per project, schedules bounded-backoff retries even without
      new filesystem events (including from `start_all_indexed` startup catch-up),
      broadcasts only committed revisions (once on retry success), reports
      exhausted retries, and cancels pending retry tasks in `stop_all()`.
  - **Verification:**
    - `.venv/bin/python -m pytest tests/test_phase46_regressions.py -k incremental_closure_read_failure -vv` — **2 passed** (`gamma.py-alpha.py`, `alpha.py-gamma.py`)
    - `.venv/bin/python -m pytest tests/test_phase46_regressions.py tests/test_differential.py tests/test_incremental_integration.py -v -rs` — **50 passed** (28 in `test_phase46_regressions.py`, 14 in `test_differential.py`, 8 in `test_incremental_integration.py`)
    - `.venv/bin/python -m pytest tests/test_review_regressions.py tests/test_graph_updates.py -v -rs` — **28 passed**
    - `.venv/bin/ruff check .` — clean; `.venv/bin/mypy .` — clean (58 source files)
- **Next milestone:** Phase 5 — change impact analysis (now unblocked).


## Phase 5 — P1 — Change impact analysis

- **Priority:** P1 (primary product differentiator)
- **Status:** Verified
- **Problem statement:** After selecting any symbol, engineers need to know
  which callers, importers, subclasses, modules, and tests could be affected by
  modifying it, with explicit static-reachability paths and strict project
  isolation.
- **Implementation summary:**
  - **Fixture & hand-reviewed contract:** Created
    `backend/tests/fixtures/impact_pkg/` (16 files covering the
    `controller.handle -> service.run -> repository.fetch -> database.read`
    chain, `tests/test_service.py::test_run`, unrelated branch, 2-cycle,
    diamond with equal shortest paths, `INHERITS`, imported alias, same-named
    function in another module, and sibling symbols) plus
    `backend/tests/fixtures/impact_expected.json`.
  - **Backend traversal & API:**
    - `backend/graph_db/neo4j_client.py`: added `graph_read()` plus bounded
      single-hop queries `get_impact_node`, `get_structural_children_frontier`,
      and `get_dependency_frontier`. `graph_read()` is READ COMMITTED, not a
      frozen snapshot. Impact reads bracket the project revision; see the
      Phase 5 remediation section.
    - `backend/graph_db/impact_service.py`: added `ImpactAnalysisService` with
      project-scoped level-by-level BFS (`CALLS`, `IMPORTS`, `INHERITS`),
      depth defaults/caps (impact/tests default 3, callers/callees default 1,
      dependency-path default 10; all capped at 10), traversal work bounds
      (`MAX_TRAVERSAL_NODES=2000`, `MAX_STEP_EDGES=5000`), `Module`/`Class`
      seed ownership expansion (without incrementing dependency depth and
      without mid-traversal sibling leakage), deterministic tie-breaking,
      naming-heuristic test detection, and revision bracketing (a response is
      not a Neo4j snapshot; a torn read is retried or returned as HTTP 409).
    - `backend/api/routes/graph.py`: added `GET /graph/impact/{node_id:path}`,
      `GET /graph/callers/{node_id:path}`, `GET /graph/callees/{node_id:path}`,
      `GET /graph/dependency-path`, and
      `GET /graph/affected-tests/{node_id:path}`.
  - **Frontend explorer experience:**
    - `frontend/src/stores/impactStore.ts`: Zustand store with in-flight
      request cancellation / stale-response discarding, graph highlight sets,
      and per-project revision invalidation across live `graph_updated` and
      WebSocket reconnect `connected` messages (updates to other projects do
      not erase valid results).
    - `frontend/src/components/ImpactPanel.tsx`: Analyze impact action for
      functions, methods, classes, and modules; depth (1–10) and relationship
      filters; separated sections (direct callers/dependents, indirect,
      outgoing dependencies, affected modules, potentially affected tests with
      naming-heuristic badge); clickable path navigation via `focusNode`;
      loading, empty, truncated, unavailable, and retry states.
    - `frontend/src/stores/treeStore.ts`: fixed `focusNode` top-down ancestor
      expansion and `selectNode` React Flow selection flag; wired highlighting
      in `CircleNode.tsx` and `TypedEdge.tsx`, revision hooks in
      `useWebSocket.ts`, and sidebar layout in `App.tsx` / `App.css`.
- **Tests added:**
  - Backend: `tests/test_impact_unit.py` (4 tests),
    `tests/test_impact_integration.py` (3 disposable-Neo4j integration tests
    covering exact hand-reviewed fixture outcomes, diamond tie-breaking,
    cycles, aliases, inheritance, ownership expansion, slashed keys,
    pagination, validation errors, and revision bracketing under concurrent
    writes). Path edges keep stored directions and a `traversal` field.
  - Frontend: `src/stores/impactStore.test.ts` (4 tests),
    `src/components/__tests__/ImpactPanel.test.tsx` (3 tests), `focusNode`
    ancestor-expansion test in `src/stores/treeStore.test.ts`, and
    `frontend/e2e/impact-analysis.mjs` (7 Chromium E2E checks).
- **Verification commands & results:**
  - `(cd backend && .venv/bin/ruff check . && .venv/bin/mypy . && .venv/bin/python -m pytest -v -rs)` —
    ruff exit 0, mypy exit 0 (61 files), pytest exit 0 (**216 passed**, 0 skipped, 0 failed)
  - `(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)` —
    all exit 0 (**159 passed** across 17 test files, production build clean)
  - `(cd frontend && npm run test:e2e)` — exit 0 (**23/23 checks**: 16 in
    `e2e/live-graph.mjs` + 7 in `e2e/impact-analysis.mjs`)
  - `backend/.venv/bin/python scripts/verify_phase4_live.py` — exit 0 (all live
    WebSocket & restart catch-up checks passed)
- **Remaining limitations:**
  - Unresolved dynamic calls, reflection, monkey-patching, and runtime-only
    dispatch are excluded from static reachability.
  - Inherited `self.method()` calls resolve against the defining class rather
    than the MRO.
  - Affected-test identification uses a Python naming heuristic
    (`test_*.py`, `*_test.py`, `tests/`).
  - CLI startup Neo4j connection retry, CI automation for browser E2E, and PEP
    420 namespace packages remain in the backlog.
- **Commit SHAs:** `e51df7b` (incremental closure integrity & watcher retry),
  `7210015` (impact fixture & expected contract), `77a1a20` (impact service &
  routes), `5e0814a` (frontend ImpactPanel & E2E), plus final docs/config commit.
- **Next milestone:** Phase 5 remediation (independent review of `a89d414`),
  then Phase 6 source navigation. The "Phase 6 can safely start" note above
  was written before that review.

---

## Phase 5 remediation — Impact correctness (review of `a89d414`)

- **Priority:** P0 (blocking Phase 6)
- **Status:** Verified
- **Preflight (test-only, `749fa92`):** disposable Neo4j fixtures no longer
  share the fixed name `neurocode-it`. Each fixture uses a unique container
  name, a Docker-assigned loopback Bolt port, and the returned container ID
  for logs and `docker rm`. Docker unavailable still skips; a non-zero
  `docker run` fails the test with redacted stderr. Verified by two
  consecutive runs of
  `tests/test_incremental_integration.py::TestIncrementalLifecycle::test_noop_update_writes_nothing`
  (both exit 0) and by parallel runs of that test and
  `tests/test_differential.py::TestNamedDifferentialScenarios::test_caller_only_edits`
  (both exit 0, no leftover `neurocode-it` containers).
- **Step 1 — mixed revisions:** Verified.
  - **Reproduced before the fix:** `test_read_does_not_pair_old_revision_with_a_newer_caller`
    failed because a response marked revision 1 contained
    `one::new.py::another`, which the writer committed at revision 2 while
    the reader was paused inside the first `get_dependency_frontier` call.
  - **Fix:** `Neo4jClient.graph_read_checked` reads the project revision
    before graph work and again after the last lookup. Impact, callers,
    callees, dependency paths, and affected tests discard a torn attempt
    (including early returns, metadata lookups, and deletion) and retry up
    to 5 times. A mixed payload is never relabeled with the newer revision.
    Sustained writes raise `ImpactRetryableError`, mapped to HTTP 409
    `error.retryable: true`.
  - **Checks:** `ruff` clean and `mypy` clean on the touched modules.
    `pytest tests/test_impact_unit.py tests/test_impact_integration.py -q`
    — **12 passed** against disposable Neo4j 5.26.
- **Step 2 — stale initial results:** Verified.
  - **Reproduced before the fix:** four store tests failed. After
    `handleProjectRevision('impact', 2)` or `syncProjectRevisions({impact: 2})`
    during the first request, the store installed revision 1 with
    `isStale === false` and highlighted callers. `syncProjectRevisions({other: 4})`
    left `projectRevisions.impact` at 2. The mounted panel rendered `rev 1`
    and did not request a second analysis.
  - **Fix:** a response older than the revision learned for that project is
    discarded and not highlighted. `syncProjectRevisions` replaces the known
    project set (overlapping revisions stay monotonic; a returning project
    takes the snapshot value). `handleProjectRevision` does not restore a
    removed project. The panel refreshes once per node and learned revision,
    then shows a manual refresh when that attempt is still behind.
  - **Checks:** `eslint` clean on `impactStore.ts` and `ImpactPanel.tsx`.
    Vitest `impactStore.test.ts`, `ImpactPanel.test.tsx`, and
    `websocketRevisions.test.ts` — **23 passed**. `tsc -p tsconfig.app.json`
    clean.
- **Step 3 — ownership and dependency paths:** Verified.
  - **Reproduced before the fix:** selecting `one::library.py` returned
    `CALLS` `caller.py::run -> library.py::helper` followed by `CONTAINS`
    `library.py -> library.py::helper`. Walking both edges forward leaves
    the chain on the helper and then starts at the module, which the panel
    drew as `helper —[CONTAINS]→ helper`.
  - **Fix:** path edges keep stored endpoints and carry `traversal`
    (`forward` or `reverse`). Incoming ownership is walked from the symbol
    back to the container. The panel renders that arrow and does not invent
    a hop when two edges do not meet.
  - **Checks:** `ruff` and `mypy` on `impact_service.py`.
    `pytest tests/test_impact_integration.py::TestImpactIntegration::test_ownership_path_keeps_stored_directions_and_one_chain`
    and `test_hand_reviewed_fixture_expectations` against Neo4j 5.26.
    Vitest `ImpactPanel.test.tsx`. Chromium `e2e/impact-analysis.mjs`
    asserts the exact node and arrow sequence.
- **Step 4 — incomplete ownership traversal:** Verified.
  - **Reproduced before the fix:** `test_ownership_depth_reports_omitted_descendants`
    on Neo4j 5.26 found the stored `CALLS` edge from
    `one::deep.py::f0::f1::f2::f3::f4::f5::f6::f7` to `one::library.py::helper`.
    Depths 5 and 6 returned that helper with `truncated` false. Depth 8
    returned `outgoing == []` and `truncated` false. The panel test for a
    truncated empty payload rendered "No statically reachable dependents or
    dependencies found" and did not say that some dependents may be missing.
  - **Fix:** after six containment hops, `_expand_ownership_seeds` probes the
    remaining frontier. A structural child that is not already a seed sets
    `truncated` and is not added. A cycle back into the seed set does not.
    A truncated empty panel says some dependents may be missing. A complete
    empty panel still says none were found.
  - **Checks:** `ruff` and `mypy` clean on `impact_service.py`.
    `pytest` `TestOwnershipDepth` plus `tests/test_impact_unit.py` — **6 passed**
    in 7.98s. `TestOwnershipDepth` and
    `test_ownership_path_keeps_stored_directions_and_one_chain` — **2 passed**
    in 11.21s on Neo4j 5.26. Vitest `ImpactPanel.test.tsx` — **8 passed**.
    `npm run type-check` exit 0. Chromium `e2e/impact-analysis.mjs` exit 0,
    **10/10** checks, including the nested-module partial banner and the
    complete empty `CALLS` result.
- **Entry gate:** Passed. Phase 5's implementation summary no longer calls
  `graph_read()` a frozen snapshot. `docs/IMPACT_ANALYSIS.md` and
  `docs/API.md` already describe revision bracketing, stored path directions,
  and the ownership-depth truncation flag.
  - Ingestion and impact: `pytest` on `test_incremental_integration.py`,
    `test_differential.py`, `test_graph_updates.py`,
    `test_phase46_regressions.py`, `test_review_regressions.py`,
    `test_impact_integration.py`, and `test_impact_unit.py` — exit 0,
    **92 passed**, 0 failed, 122.31s.
  - Frontend store: Vitest `impactStore.test.ts`, `ImpactPanel.test.tsx`,
    and `websocketRevisions.test.ts` — **26 passed**.
  - Browser: `npm run test:e2e` exit 0. `e2e/live-graph.mjs` **16/16**.
    `e2e/impact-analysis.mjs` **10/10**.
- **Step 5 — exact source ranges:** Verified.
  - **Reproduced before the fix:** `test_indexed_symbols_keep_hand_counted_ranges`
    indexed the CRLF fixture on Neo4j 5.26 and found the module, but
    `module_id`, `relative_path`, and every byte field were null. Only
    `line_number` was stored for symbols.
  - **Fix:** classes, functions, methods, nested functions, variables, and
    modules store the owning module, a project-relative POSIX path, and an
    exclusive UTF-8 span. Decorators are inside the span. `line_number`
    stays on the `class` or `def` line. Packages stay null. Reindex of
    unchanged bytes rewrites the span through the same merge. The CONTAINS
    edge written for every symbol is part of the saved edge set, so that
    reindex does not bump the revision. Another project is left alone.
  - **Checks:** `ruff` and `mypy` clean on the touched modules.
    `pytest tests/test_source_ranges.py tests/test_canonical_graph.py::TestEdges::test_edge_set_matches_expected_exactly tests/test_impact_integration.py::TestImpactIntegration::test_hand_reviewed_fixture_expectations`
    — **5 passed** on Neo4j 5.26. The three range tests cover the
    hand-counted spans, an incremental edit, and the old-index backfill.
- **Step 6 — bounded local source API:** Verified.
  - **Reproduced before the fix:** `test_excerpt_matches_hand_counted_span`
    indexed the CRLF fixture on Neo4j 5.26 and `GET /graph/source/one::spans.py::café`
    returned **404** `{"detail":"Not Found"}`.
  - **Fix:** the route resolves the file from the indexed project and the
    symbol's relative path, reads those bytes once off the event loop, and
    checks the content hash and revision against that same buffer. Symlinks
    must stay inside the project root and the allowed parse roots. Success
    and error responses send `Cache-Control: no-store`. Absolute paths and
    source text are not logged.
  - **Checks:** `ruff` and `mypy` clean on `source_service.py`, `api/routes/graph.py`,
    and `api/main.py`. `pytest tests/test_source_api.py` — **13 passed** on
    Neo4j 5.26. The tests cover the hand-counted span, a slashed project key,
    duplicate filenames, symlinks outside the project and outside the allowed
    roots, a moved file, a stale hash followed by reindex, an expected
    revision, a second database connection, an index with null ranges,
    permission failure, oversized files, excerpt shrinking, and invalid UTF-8.
- **Step 7 — source viewer:** Verified.
  - Vitest `SourcePanel.test.tsx` — **7 passed**. The same run kept
    `ImpactPanel.test.tsx`, `SearchBar.test.tsx`, and
    `websocketRevisions.test.ts` green (**27 passed** across the four files).
    `npm run type-check` exit 0. The panel test covers the hand-written CRLF
    span (decorator, `café`, tab, rocket), a late response, preserved graph
    and impact state, a stale file, an unrelated project revision, the editor
    link, and focus restoration.
  - Chromium `e2e/impact-analysis.mjs` exit 0. It showed `alone()` and the
    multiline `fetch` body, kept the settled viewport and the impact result,
    saw `Cache-Control: no-store`, refreshed `label = "refreshed"` after the
    file committed, and cleared the excerpt when the symbol was removed.
    The earlier impact checks in that run also passed.
- **Step 8 — final verification:** Verified at `2e854c8`.
  - **Mypy, before the full suite:** `tests/test_source_api.py` typed the
    query helper as `**params: object`. `mypy` rejected that map for httpx.
    `2e854c8` types the parameters as `int` (`context_lines` and
    `expected_revision`). `pytest tests/test_source_api.py` covers that
    helper; those 13 tests are inside the full run below.
  - **Backend:** `ruff check .` exit 0. `mypy .` exit 0, 64 source files.
    `pytest -v -rs` exit 0, **239 passed**, 0 failed, 0 skipped, 76.43s.
    One warning: Starlette deprecates `httpx` through `starlette.testclient`.
    This run did not retry a Docker port publish.
  - **Frontend:** `npm ci` exit 0 (307 packages added, 308 audited, 0
    vulnerabilities). `fsevents@2.3.3` had its install script blocked by
    allowScripts. `npm run lint` exit 0. `npm run type-check` exit 0.
    `npm run test -- --run` exit 0, **18 files, 178 passed**, 2.13s.
    `npm run build` exit 0, 500 modules, built in 363ms.
  - **Browser:** `npm run test:e2e` exit 0 in 30.67s. `e2e/live-graph.mjs`
    **16/16**. `e2e/impact-analysis.mjs` **17/17**, including the source
    excerpt, the settled viewport, the impact result,
    `Cache-Control: no-store`, refresh after commit, and symbol removal.
    Node printed `DEP0190` for the existing `shell: true` spawn. The script
    still exited 0.
  - **Phase 4 live script:** `scripts/verify_phase4_live.py` exit 0 in
    16.19s. Revisions advanced 1 through 6, and the watcher resumed after
    restart. `PHASE 4 LIVE VERIFICATION: ALL CHECKS PASSED`.
  - **Git:** `git diff --check` exit 0. `git diff --check origin/main...HEAD`
    exit 0. At `2e854c8` the branch was **45** commits ahead of
    `origin/main`. `docs/PHASE_5_PROMPT.md` and `docs/PHASE_6_PROMPT.md`
    stay untracked.
- **Phase 6 Source Race Remediation:** Verified (`1fc4c41`).
  - **Reproduced before the fix:** `test_concurrent_reindex_does_not_mix_revisions_in_source_excerpt`
    failed against `0c7513c` because `source_service.read_source` read
    `p::spans.py::f` (`[0, 21)`) before reading the owning project revision;
    interleaving a full reindex to `b"# inserted\ndef f():\n    return 2\n"`
    produced HTTP 200 carrying `revision: 2` and the new hash, paired with the
    stale `[0, 21)` span and text `"# inserted\ndef f():\n "`.
  - **Fix:** `source_service.read_source` now captures the owning project and
    revision inside `graph_read()` before reading node/module metadata, reads
    the file bytes once per attempt, catches torn UTF-8 slice errors cleanly,
    and revalidates the project revision after reading the file (including on
    `SourceError` paths), retrying up to 5 times or returning `409 revision_conflict`
    (`retryable: true`). Explicit `expected_revision` mismatches always return
    `409`.
  - **Checks:** `tests/test_source_api.py` (**18 passed**, including 5 new
    tests covering mixed revisions, pinned `expected_revision=1` conflicts,
    concurrent removal, multibyte UTF-8 prefix shifts, bounded retry exhaustion,
    and stale disk bytes caught by concurrent reindex) + `test_source_ranges.py`
    (**3**) + `test_impact_unit.py` (**5**) + `test_impact_integration.py`
    (**9**) = **35 passed** in 24.48s on disposable Neo4j 5.26.

---

## Phase 7 — Git Comparison & Side-Labeled Impact

- **Priority:** P1
- **Status:** Verified
- **Implementation summary:**
  - **Contract & deterministic fixture (`975785c`):** Added
    `docs/GIT_COMPARISON.md`, `backend/tests/git_fixture.py`, and
    `backend/tests/test_git_comparison_contract.py` covering Base B, Main M1,
    Feature F1/F2, dirty checkout (staged vs disk override, deleted tracked,
    untracked, `.gitignore`d), slashed branches, detached HEAD, missing refs,
    unrelated histories, non-Git dirs, and subdirectory isolation.
  - **Isolated snapshot extraction (`f66af56`):** Added
    `backend/graph_db/git_snapshot.py` (`read_two_snapshots`,
    `list_project_git_refs`, `read_committed_blob_sync`,
    `verify_working_tree_digest_sync`) using read-only Git plumbing (`rev-parse`,
    `merge-base --all`, `ls-tree -r -z`, `cat-file --batch`), argument arrays,
    disabled optional locks/network/hooks, subtree scoping, canonical exclusions,
    symlink/submodule skipping, double-read working-tree drift verification
    (3 bounded retries), and file/byte/time/concurrency bounds.
  - **Canonical diffing & side-labeled impact (`16972fc`):** Added
    `backend/graph_db/git_compare.py` running `ProjectParser` in isolated temp
    dirs outside watched roots, position-/comment-independent Tree-sitter
    structural fingerprints (documenting that container fingerprints include
    child edits), conservative 1-to-1 move/rename matching, normalized
    `CALLS`/`IMPORTS`/`INHERITS` diffs, separate unresolved reference tracking,
    and Phase 5 `ImpactAnalysisService` over an in-memory `_SnapshotGraphClient`
    labeling every path `side: "base" | "target"`.
  - **Bound FastAPI contract (`b3c325d`):** Added
    `backend/graph_db/git_service.py` and routes `GET /graph/git/refs`,
    `POST /graph/git/compare`, and `POST /graph/git/source` in
    `backend/api/routes/graph.py` with `Cache-Control: no-store`, bounded
    expiring comparison sessions (16 entries / 600s TTL), branch-movement-immune
    pagination, working-tree digest re-verification, and bound historical/disk
    source excerpts.
  - **Frontend comparison workspace (`896f335`):** Integrated
    `GitComparePanel.tsx`, `gitCompareStore.ts`, `SourcePanel.tsx` side
    switcher, `App.tsx`, `ImpactPanel.tsx`, `useWebSocket.ts`, `api.ts`, and
    `graph.types.ts` with request cancellation, late-response dropping, pinned
    committed comparisons, working-tree invalidation, accessible badges/keyboard
    navigation, and preserved explorer viewport/selection/expansion.
  - **End-to-end verification & docs:** Added `frontend/e2e/git-comparison.mjs`
    to `npm run test:e2e`, updated `docs/API.md`, `docs/GIT_COMPARISON.md`,
    `CHANGELOG.md`, and `docs/IMPLEMENTATION_PROGRESS.md`.
- **Verification commands & results:**
  - **Backend:** `(cd backend && .venv/bin/ruff check . && .venv/bin/mypy . && .venv/bin/python -m pytest -v -rs)` —
    `ruff` exit 0, `mypy` exit 0 (**72 source files**), `pytest` exit 0
    (**259 passed**, 0 failed, 0 skipped, 1 `StarletteDeprecationWarning` on
    httpx, 81.99s; includes 20 new Phase 6/7 backend tests).
  - **Frontend:** `(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)` —
    all exit 0 (`npm ci`: 307 packages added, 308 audited, 0 vulnerabilities,
    `fsevents@2.3.3` install-script blocked warning; `vitest`: **20 files, 184
    passed**; `vite build`: 502 modules, 651ms).
  - **Browser:** `(cd frontend && npm run test:e2e)` — exit 0 in 1m0s
    (**51/51 checks**: `e2e/live-graph.mjs` **16/16**, `e2e/impact-analysis.mjs`
    **17/17**, `e2e/git-comparison.mjs` **18/18**; existing `DEP0190` warning
    from `live-graph.mjs`/`impact-analysis.mjs` `shell: true`).
  - **Phase 4 live script:** `backend/.venv/bin/python scripts/verify_phase4_live.py` —
    exit 0 in 17s (`PHASE 4 LIVE VERIFICATION: ALL CHECKS PASSED`).
- **Remaining limitations / gaps:**
  - Comparison snapshots are stored in-memory per API process (LRU 16, TTL 600s);
    multi-worker deployments would require external or shared session storage.
  - Conservative 1-to-1 rename matching leaves ambiguous duplicate definitions as
    `removed` + `added`.
  - Dynamic calls, MRO `self.method()` inheritance resolution, PEP 420 namespace
    packages, non-Python languages, and Phase 8 large-repo benchmarking remain
    out of scope.
- **Commit SHAs:** `1fc4c41` (Phase 6 source race), `975785c` (Phase 7 contract
  & fixture), `f66af56` (snapshot extraction), `16972fc` (canonical diff &
  side impact), `b3c325d` (FastAPI endpoints), `896f335` (frontend UI), plus
  E2E and docs commit (`3640fb8`).
- **Next milestone:** Phase 8 benchmarking (completed below).

---

## Phase 8 — Benchmarking, Correctness Hardening & Scale Optimization

- **Priority:** P0 (verification & performance hardening)
- **Status:** Verified
- **Handoff questions answered (measured on disposable local hardware):**
  1. **How much work does indexing a 10,000-file Python project require?**
     On a deterministic `10,000`-file synthetic codebase (`3,385,050 B`, `170,141`
     lines, `59,029` nodes, `105,641` edges), canonical parse + link takes
     `2,124.2 ms` median (`4,707.6 files/s`, `137.62 MiB` traced Python peak,
     `489.5–525.2 MiB` OS RSS). Empty Neo4j ingest (`neo4j:5.26-community`,
     `--memory 2g`, `358.4 MiB` `ON_HEAP` tx limit) completes in **`23.39 s`**
     across `62` read queries and `188` batched write queries (`15` bounded
     transactions, `888.8 MiB / 2 GiB` Neo4j container memory; baseline timed
     out at `60 s`). An unchanged full reindex completes in **`5.60 s`** (`5`
     reads, `0` writes), and a no-op restart watcher scan checks all `10,000`
     files in **`1.999 s`**.
  2. **How quickly can a developer see the effect of an edit?**
     Single-file incremental edits at `10,000` files take **`86.0–168.3 ms`**
     (`341.7 ms` on cold `comment_only`), end-to-end live watcher burst
     (debounce + edit + Neo4j commit + WebSocket update) completes in
     **`272.6 ms`**, warm Explorer/Search/Source queries take **`4.52–23.62 ms`**
     (source excerpt warm median **`7.94 ms`**, p95 **`10.43 ms`**), and
     depth-1/3/5 hub impact runs in **`63.33 / 273.94 / 327.53 ms`**.
  3. **Can the graph and Git comparison still be trusted at that scale?**
     Yes—within documented bounds. After 8 incremental edits, controlled failure
     and retry, and watcher bursts on the `10,000`-file graph, Neo4j matched a
     clean reference database cleanly across all **`59,028` nodes** and
     **`115,396` edges** (`monotone_revisions: True`, zero cross-project edges,
     zero duplicate IDs). High-degree Git comparisons retain all bounded
     traversal evidence up to `MAX_TRAVERSAL_NODES = 2,000`, deduplicate per
     side before slicing, surface `partial`/`truncated` separately from
     `has_more_*` pages, distinguish `removed_unresolved`/`added_unresolved`
     from resolution transitions, handle `5,000`-file snapshots in
     `903 ms + 3.63 s`, and deterministically reject `5,001` (`62.9 ms`) and
     `10,000` files (`45.8 ms`) with HTTP `413 snapshot_too_large`.

- **What was implemented:**
  - **Step 1 (`2b93acf`) — Full per-side Git impact aggregation & pagination:**
    Separated bounded traversal (`analyze_impact_full`) from `100`-item
    response slicing, deduplicated incoming/affected-test IDs per side before
    pagination, exposed `evidence_limit`/`evidence_offset`, `total_affected_tests`,
    `has_more_impact_evidence`, and explicit `partial` flags when traversal caps hit.
  - **Step 2 (`96537ab`) — Unresolved reference transition verification:**
    Required opposite-snapshot evidence before labeling `newly_resolved` or
    `became_unresolved`; emitted `added_unresolved` / `removed_unresolved` with
    original side locations and UI filter/badge support when evidence is absent
    or ambiguous.
  - **Step 3 (`ab137df`) & schema/harness hardening (`20f5f7d`, `1e36d7f`, `d81e50c`):**
    Added deterministic workload generator (`scripts/workload_generator.py`),
    repeatable benchmark runner (`scripts/benchmark_suite.py`) using disposable
    Docker Neo4j containers, serialized schema DDL with transient index retry
    so `node_name_search` initializes reliably (`32` indexes online), preserved
    incomplete-run/timeout diagnostics, and cleaned up strict `mypy` types in
    `scripts/benchmark.py`.
  - **Steps 4–5 (`694c2dc`, `ed9cc61`, `773504c`, `557618e`) — Measured
    bottleneck fixes:**
    - Label-indexed `1,000`-row `UNWIND` batch writes/deletes, bounded fresh
      ingest chunking (`>2,500` modules / `>25,000` edges, holding `revision=0`
      until commit + cleanup rollback), and unchanged-reindex skip (`694c2dc`).
    - Pre-indexed Git snapshot adjacency, off-event-loop diff/impact execution,
      single-pass CST skip for byte-identical paths, stripped cached file
      bytes / unreferenced locations, `MAX_CACHE_BYTES = 64 MiB` LRU eviction
      (`+219.85 MiB -> +6.97 MiB` 18-run RSS delta), and
      `MAX_CONCURRENT_COMPARES = 2` (`ed9cc61`).
    - Label-indexed `CALL { ... UNION ALL ... }` point lookups, batched
      `_apply_project_batch` baselines (`get_module_baselines_by_ids`),
      lightweight `get_module_content_hashes` + off-thread SHA-256 startup scan,
      and per-label `collect(...)` in `list_project_edges` (`773504c`).
    - Per-layout `new dagre.graphlib.Graph()` instance in `TreeGraph.tsx` and
      high-degree/`Removed unresolved` checks in `frontend/e2e/git-comparison.mjs` (`557618e`).
  - **Documentation & sanitized artifact:** `docs/BENCHMARKS.md`,
    `docs/benchmarks/phase8_results.json`, `docs/GIT_COMPARISON.md`,
    `docs/API.md`, `CHANGELOG.md`, and `docs/IMPLEMENTATION_PROGRESS.md`.

- **Verification commands & results (sequential runs, zero leaked containers):**
  - **Backend lint, types & tests:** `(cd backend && .venv/bin/ruff check . ../scripts/workload_generator.py ../scripts/benchmark_suite.py ../scripts/benchmark.py && .venv/bin/mypy . ../scripts/workload_generator.py ../scripts/benchmark_suite.py ../scripts/benchmark.py && .venv/bin/python -m pytest -v -rs)` —
    `ruff` exit 0, `mypy` exit 0 (**77 source files** including scripts),
    `pytest` exit 0 (**282 passed**, 0 failed, 0 skipped, 1 `StarletteDeprecationWarning` on httpx, 91.77s; includes `tests/test_benchmark_suite.py` and `tests/test_neo4j_schema.py`).
  - **Frontend install, lint, types, unit tests & build:** `(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)` —
    all exit 0 (`npm ci`: 307 packages added, 308 audited, 0 vulnerabilities,
    `fsevents@2.3.3` install-script blocked warning; `vitest`: **20 files, 187 passed** in 2.36s; `vite build`: 502 modules in 407ms).
  - **Browser E2E:** `(cd frontend && npm run test:e2e)` — exit 0 in 43s
    (**56/56 PASS checks**: `e2e/live-graph.mjs` **16/16**, `e2e/impact-analysis.mjs` **17/17**, `e2e/git-comparison.mjs` **23/23**; existing `DEP0190` Node warnings).
  - **Phase 4 live script:** `backend/.venv/bin/python scripts/verify_phase4_live.py` —
    exit 0 in 19s (`PHASE 4 LIVE VERIFICATION: ALL CHECKS PASSED`).
  - **CI smoke benchmark:** `backend/.venv/bin/python scripts/benchmark_suite.py smoke --require-neo4j ... --label ci_smoke` —
    exit 0 in 22s (`status=passed`).

- **Remaining prioritized bottlenecks (see `docs/BENCHMARKS.md` §6):**
  1. Snapshot temp-directory materialization & dual-thread Python GIL contention during `5,000`-file Git comparisons (`~3.63 s`, `240 ms` loop lag).
  2. Sequential APFS `path.read_bytes()` during `10,000`-file restart scan (`~2.00 s`).
  3. Partial reindex batches exceeding `>2,500` changed modules on stock `358.4 MiB` Neo4j heap.
  4. `get_declaring_importers` linear `declared_imports` scan at `50k+` files.

- **Commit SHAs:** `2b93acf` (Step 1), `96537ab` (Step 2), `ab137df` (Step 3),
  `20f5f7d` (Neo4j DDL serialization), `1e36d7f` (benchmark diagnostics & 10k refusal),
  `694c2dc` (Opt 1 Neo4j UNWIND & chunked ingest), `ed9cc61` (Opt 2 Git index & cache byte cap),
  `773504c` (Opt 3 indexed lookups & collect edges), `557618e` (TreeGraph & Chromium E2E),
  `d81e50c` (`scripts/benchmark.py` strict mypy types), and `c068456` (Phase 8 docs & results).
- **Next milestone:** Phase 9 local VS Code extension MVP (completed below).

---

## Phase 9 — Indexing Privacy/Relocation Fixes & Local VS Code Extension MVP

- **Priority:** P0 (Milestone MVP completion)
- **Status:** Verified
- **What was implemented:**
  - **Step 1 (`0dc3d5c`, `5f3f815`) — Private staged chunk ingestion & recovery:**
    Added explicit `published` (`false` while staging, `true` on atomic publish)
    and per-attempt `staging_token` CAS guards (`claim_staging_project`,
    `assert_staging_owner`, `publish_staged_project`, `cleanup_staged_project`,
    `purge_unpublished_project_children`) on `Neo4jClient` and `ingest.py`.
    Chunked error handling catches `BaseException` (including
    `asyncio.CancelledError`), propagates cancellation, keeps unpublished projects
    invisible across all readers (`list_projects`, `get_root_nodes`, `search_nodes`,
    `get_node_by_id`, `get_impact_node`, `source_service`, `git_snapshot`,
    `find_project_for_path`, `WatchService`, WebSocket `connected`), preserves
    legacy projects lacking `published`, recovers from interrupted cleanup / hard
    process death to `revision = 1`, prevents concurrent writers from deleting
    a winner's published graph, and preserves `FakeGraphStore` / mock compatibility
    (`backend/tests/test_ingest_recovery.py`, 5 tests).
  - **Step 2 (`9f24298`) — Checkout relocation refresh & watcher isolation:**
    Distinguished identical content at an identical normalized root (zero Neo4j
    writes) from changed checkout roots/metadata (`IngestStats.relocated`),
    refreshing `Project` metadata + `Package.path`/`Module.path` via batched
    UNWIND updates, bumping revisions on relocation, retiring orphaned watchers
    via `WatchService.sync_project_watcher`, invalidating cached Git comparisons
    (`GitComparisonService.invalidate_project`), and preserving old checkouts when
    relocation fails (`backend/tests/test_checkout_relocation.py`, 5 tests).
  - **Step 3 (`40ee6c7`) — UTF-16 position-to-symbol lookup & published project revision:**
    Added `GET /graph/symbol-at-position` (`backend/graph_db/position_service.py`)
    resolving 0-based UTF-16 coordinates (CRLF, tabs, decorators, nested classes/functions,
    non-BMP surrogate pairs, exclusive `[start_byte, end_byte)` bounds, module
    fallback) with Phase 6 revision consistency + SHA-256 verification and added
    `revision` to `ProjectResponse` (`backend/tests/test_symbol_position_api.py`, 4 tests).
  - **Steps 4–6 (`0f3897a`) — Local VS Code Extension & VSIX:**
    Created self-contained `extensions/vscode/` (`dist/extension.js` bundled via
    `esbuild`, zero backend/DB drivers embedded), strict Workspace Trust enforcement,
    local `file://` multi-root/nested project resolution with ambiguity prompts,
    dirty-buffer notice without silent save, generation-based cancellation,
    WebSocket `/ws` project-scoped stale detection, native Tree View with
    dependency chains in stored edge direction, revision-locked pagination past
    100 callers, SHA-256 + `expected_revision`-verified editor navigation, Vitest
    unit tests (9 tests), real VS Code `1.150.0` Extension Development Host E2E
    suite (`host-tests/`, 5 tests), and clean `31.1 KB` 6-file local VSIX
    verified in an isolated profile.

- **Benchmarks & 10,000-file chunk interruption at scale (same machine `macOS-26.6.2-arm64`, 10 CPUs, 16 GiB RAM, disposable `neo4j:5.26-community` `--memory 2g`):**
  - Baseline comparison reference (`docs/benchmarks/phase8_results.json`, measured at `557618e`, kept intact): empty 10k ingest `23,393.80 ms`, unchanged reindex `5,600.62 ms`, restart noop `1,999.04 ms`, source warm med `7.94 ms`.
  - Phase 9 re-runs (`0f3897a`):
    - **Smoke (`phase9_smoke`, 120 files):** exit `0` in `20s`, `status=passed`.
    - **Full (`phase9_full`, 10,000 files, n=3 parse/link, n=20 warm reads, n=5 impact):** exit `0` in `2m33s`, `status=passed`; `parse_and_link` `2,126.56 ms` (`4,702.44 files/s`, `137.62 MiB` traced), empty ingest **`23,012.08 ms`** (`202` writes, Neo4j `820.9 MiB / 2 GiB`), unchanged reindex **`4,750.72 ms`**, restart noop `1,962.93 ms` / offline `1,747.38 ms`, incremental 8-step + retry **`ref_eq=True`** (Neo4j `944.1 MiB / 2 GiB`), warm root `8.19 ms` (p95 `12.73 ms`), source excerpt warm med `7.28 ms`, hub impact d3 `325.17 ms` (`7` queries).
    - **10,000-file chunk interruption & recovery at scale:** `CancelledError` on chunk 3 (`3,691.02 ms`, cleanup skipped to simulate hard crash leaving `4,000` staged modules): `published=False`, `revision=0`, reader queries (`list_projects`, `get_root_nodes`, `get_node_by_id`, `get_project_revision`) all exposed `0` / `None`. Fresh client retry recovered to `revision=1` in **`21,064.86 ms`** (`65` reads, `238` writes, `10,000` modules, Neo4j `1.057 GiB / 2 GiB`, Python peak RSS `359.34 MiB`), followed by unchanged no-op reindex in `2,445.59 ms` (`5` reads, `0` writes, `revision=1`).

- **Verification commands & results (sequential runs, zero leaked containers):**
  - **Backend lint, types & tests:** `(cd backend && .venv/bin/ruff check . ../scripts/workload_generator.py ../scripts/benchmark_suite.py ../scripts/benchmark.py && .venv/bin/mypy . ../scripts/workload_generator.py ../scripts/benchmark_suite.py ../scripts/benchmark.py && .venv/bin/python -m pytest -v -rs)` —
    `ruff` exit 0, `mypy` exit 0 (**81 source files** including scripts), `pytest` exit 0 (**296 passed**, 0 failed, 0 skipped, 1 `StarletteDeprecationWarning` on httpx, 114.90s; +14 tests over the 282 baseline: `test_ingest_recovery.py` 5, `test_checkout_relocation.py` 5, `test_symbol_position_api.py` 4).
  - **Frontend install, lint, types, tests & build:** `(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)` —
    exit 0 (`npm ci`: 307 packages, 1 moderate audit notice, `fsevents@2.3.3` script warning; `vitest`: **20 files, 187 passed** in 2.23s; `vite build`: 502 modules in 414ms).
  - **Chromium E2E:** `(cd frontend && npm run test:e2e)` — exit 0 in 43s (**56/56 PASS**: `live-graph.mjs` 16/16, `impact-analysis.mjs` 17/17, `git-comparison.mjs` 23/23; existing `DEP0190` Node warnings).
  - **Phase 4 live script:** `backend/.venv/bin/python scripts/verify_phase4_live.py` — exit 0 in 16s (`PHASE 4 LIVE VERIFICATION: ALL CHECKS PASSED`).
  - **VS Code extension unit tests, lint, types & build:** `(cd extensions/vscode && npm ci && npm run lint && npm run type-check && npm test && npm run build && npm run build:host-tests)` —
    exit 0 (**9/9 Vitest unit tests** passed in 504ms; `esbuild` bundle `208.4 KB` dev / `94.6 KB` prod; `tsc --noEmit` & `eslint` clean).
  - **VS Code Extension Development Host E2E & VSIX packaging:** `(cd extensions/vscode && npm run test:host && npm run package)` —
    exit 0 (`5/5` real VS Code `1.150.0` Mocha host tests in 4s + `neurocode-local-0.1.0.vsix`, 6 files, `31.1 KB`, also verified activating cleanly in an isolated `--user-data-dir` / `--extensions-dir` profile).

- **Commit SHAs (`c068456..HEAD`):** `0dc3d5c` (Step 1), `9f24298` (Step 2),
  `40ee6c7` (Step 3), `0f3897a` (Steps 4–6 extension & host tests), `5f3f815`
  (mock-client compatibility in `ingest.py`), plus final Phase 9 docs commit.
- **Stopping point:** Local MVP complete; branch `feat/local-code-intelligence` left unpushed.

---
