# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
(0.x = early API may break).

## [Unreleased]

### Added

- **Phase 9 — Partial Ingest Privacy, Checkout Relocation & Local VS Code Extension:**
  - Private staged chunk ingestion (`Neo4jClient.claim_staging_project`,
    `assert_staging_owner`, `publish_staged_project`, `cleanup_staged_project`,
    and `published = false` filtering across all Neo4j/API/source/watcher/WebSocket
    readers) so cancelled or interrupted large initial ingests stay invisible,
    recover cleanly to `revision = 1` on retry, protect legacy projects, and
    isolate concurrent writers per attempt token.
  - Checkout relocation detection and refresh (`store_project_index`,
    `Neo4jClient.bulk_update_module_paths`, `bulk_update_package_paths`,
    `WatchService.sync_project_watcher`, `GitComparisonService.invalidate_project`)
    so reindexing identical files from a new root updates ownership, bumps
    revisions, moves active watchers, isolates superseded roots, and preserves
    zero Neo4j writes on genuine unchanged same-root reindexes.
  - `GET /graph/symbol-at-position` (`backend/graph_db/position_service.py`)
    converting 0-based UTF-16 VS Code positions (CRLF, tabs, decorators,
    nested symbols, non-BMP surrogate pairs) to canonical indexed symbols with
    Phase 6 consistency/SHA-256 verification, plus `ProjectResponse.revision` on
    `GET /graph/projects`.
  - Self-contained local VS Code extension (`extensions/vscode/`) with native
    Tree View (`Change Impact`), editor context commands (`Analyze Active Python
    Symbol`, `Show Callers`, `Show Callees`, `Show Potentially Affected Tests`,
    `Select Indexed Project`, `Refresh`), revision-locked pagination, dependency
    path inspection, verified UTF-16 source navigation, Workspace Trust enforcement,
    WebSocket stale invalidation, Vitest unit tests, real VS Code Extension
    Development Host E2E tests, local VSIX packaging (`artifacts/*.vsix`), and
    `docs/VSCODE_EXTENSION.md`.

- **Phase 8 — Benchmarking & Scale Hardening:**
  - Deterministic multi-scale workload generator (`scripts/workload_generator.py`)
    producing exact file counts (`120` smoke, `1,000` medium, `10,000` full) with
    nested packages, aliases, cycles, diamonds, high fan-in/fan-out, companion
    overlapping-path shadow projects, analytical ground-truth manifests, 8-step +
    failure/retry edit plans, and Git commits (`small`, `broad`, `high_degree`).
  - Repeatable benchmark CLI (`scripts/benchmark_suite.py`) supporting `setup`,
    `smoke`, `run`, `compare`, and `cleanup` over disposable `neo4j:5.26-community`
    containers, separating read vs write Neo4j queries, Python `tracemalloc` / RSS
    / container memory, event-loop lag probing, R-7 p95 (`n>=20`), failure
    diagnostic preservation, and clean-reference graph equality verification.
  - Step 1 pagination & traversal separation in Git comparisons: `analyze_impact_full`,
    per-side deduplication before slicing, `evidence_limit`/`evidence_offset`,
    `total_affected_tests`, `has_more_impact_evidence`, and explicit `partial`
    flags when bounded traversal caps prevent exact totals.
  - Step 2 unresolved reference evidence matching (`became_unresolved`,
    `newly_resolved`, `added_unresolved`, `removed_unresolved`) preserving base
    locations and UI filters/badges so deleted references never appear as fixed.
  - Performance documentation and sanitized benchmark results artifact in
    `docs/BENCHMARKS.md` and `docs/benchmarks/phase8_results.json`.

### Changed & Optimized

- **Batched label-indexed Neo4j ingestion (`backend/graph_db/neo4j_client.py`, `ingest.py`):**
  - Serialized schema DDL execution with transient index retry so full-text
    indexes (`node_name_search`) initialize reliably on cold containers.
  - Switched `bulk_create_packages`, `bulk_create_nodes`, `bulk_create_relationships`,
    and `bulk_delete_edges` to `1,000`-row `UNWIND` batches with label-indexed `MATCH`,
    added bounded transaction chunking (`revision=0` staging + rollback cleanup)
    for fresh ingests >2,500 modules, added an unchanged-reindex skip preserving
    legacy range backfill, and switched `list_project_edges` to per-label `collect(...)`.
- **Fast incremental edits, startup catch-up, and source reads (`api/routes/graph.py`, `watcher/service.py`):**
  - Replaced full-repo baseline loads on single-file edits with batch-scoped
    `get_module_baselines_by_ids`, added lightweight `get_module_content_hashes`
    with off-thread hashing for startup scans, and label-indexed `get_node_by_id`
    and `get_impact_node`.
- **Bounded Git comparison memory, concurrency, and traversal (`git_compare.py`, `git_service.py`):**
  - Pre-indexed snapshot adjacency (`structural_children_by_src`, `incoming_by_dst`,
    `outgoing_by_src`), offloaded diff/impact work off the asyncio event loop,
    skipped duplicate CST walks on byte-identical files, stripped pinned source
    bytes / pruned unreferenced locations in cached comparisons, and added
    `MAX_CACHE_BYTES = 64 MiB` and `MAX_CONCURRENT_COMPARES = 2`.
- **Frontend layout stability (`TreeGraph.tsx`):** Replaced module-level `dagreGraph`
  singleton with a per-layout instance so collapsed/removed nodes do not accumulate.

### Added (Earlier Phases)

- **Phase 7 — Git Comparison & Side-Labeled Impact:**
  - Read-only Git and working-tree snapshot extraction (`backend/graph_db/git_snapshot.py`)
    using argument arrays, NUL-delimited paths, batched blob reads, subtree
    scoping, canonical exclusions, symlink/submodule skipping, bounded
    working-tree drift retries, and strict file/byte/time/concurrency limits
  - Canonical snapshot diffing (`backend/graph_db/git_compare.py`) using
    `ProjectParser`, position- and comment-independent Tree-sitter structural
    fingerprints, conservative 1-to-1 rename/move matching, normalized
    `CALLS`/`IMPORTS`/`INHERITS` edge diffs, separate unresolved-reference
    tracking, and Phase 5 reverse impact labeled with `side: "base" | "target"`
  - Bound comparison session store and typed FastAPI endpoints
    (`backend/graph_db/git_service.py`, `GET /graph/git/refs`,
    `POST /graph/git/compare`, `POST /graph/git/source`) with `Cache-Control: no-store`,
    pinned committed pagination, working-tree digest verification, and
    bound historical/working-tree source excerpts
  - Frontend comparison workspace (`GitComparePanel.tsx`, `gitCompareStore.ts`,
    `SourcePanel.tsx` side switcher, `App.tsx`, `ImpactPanel.tsx`,
    `useWebSocket.ts`) with request cancellation, pinned committed diffs,
    working-tree invalidation, accessible badges/keyboard support, and
    preserved explorer viewport/selection/expansion
  - Deterministic Git fixture, contract/snapshot/diff/API tests, Vitest
    store/component tests, Chromium E2E walkthrough (`frontend/e2e/git-comparison.mjs`),
    and documentation in `docs/GIT_COMPARISON.md` and `docs/API.md`
- **Source viewer:** a dialog opened from the node details, search results,
  and impact rows. It shows the project-relative file, line numbers, and
  the symbol's byte range, and it leaves the graph, search, and impact
  state in place. A late response for another symbol is discarded.
- **Local source excerpts:** `GET /graph/source/{node_id:path}` returns the
  indexed symbol's UTF-8 span, an optional line window, and the bytes those
  coordinates were checked against. Responses send `Cache-Control: no-store`.
  A changed file, a revision mismatch, a symlink that leaves the project, a
  missing range, and an unreadable or oversized file each have their own
  status and no excerpt.
- **Source ranges:** classes, functions, methods, nested functions,
  variables, and modules store the owning module, a project-relative
  path, and an exclusive UTF-8 byte span. Decorators are inside the
  span. `line_number` stays on the `class` or `def` line. Packages have
  no span. Reindexing unchanged bytes fills ranges missing from an older
  index and does not bump the revision or touch another project.
- **Phase 5 — Change Impact Analysis:**
  - Reusable bounded traversal service (`backend/graph_db/impact_service.py`)
    with revision bracketing (`Neo4jClient.graph_read_checked()`) so a
    response's paths and `revision` come from one committed project state
  - New REST endpoints: `GET /graph/impact/{node_id:path}`,
    `GET /graph/callers/{node_id:path}`, `GET /graph/callees/{node_id:path}`,
    `GET /graph/dependency-path`, and `GET /graph/affected-tests/{node_id:path}`
    with depth bounds (1–10), relationship filtering (`CALLS`, `IMPORTS`,
    `INHERITS`), pagination, module/class ownership expansion, deterministic
    diamond tie-breaking, and naming-heuristic affected-test detection
  - Hand-reviewed impact fixture (`backend/tests/fixtures/impact_pkg/` and
    `impact_expected.json`), unit tests, and disposable-Neo4j integration tests
  - Explorer UI: `ImpactPanel.tsx`, `impactStore.ts`, graph highlighting in
    `CircleNode` / `TypedEdge`, clickable `focusNode` path navigation, and
    per-project revision invalidation across live updates and WebSocket reconnects
  - Chromium E2E impact analysis scenario (`frontend/e2e/impact-analysis.mjs`)
  - Documentation in `docs/IMPACT_ANALYSIS.md` and `docs/API.md`

### Fixed

- **Source excerpts no longer mix revisions:** `source_service.read_source`
  now captures the owning project and revision inside `graph_read()` before
  reading node or module metadata, reads the file bytes once, and revalidates
  the project revision after the file read (including on `SourceError` paths),
  retrying up to 5 times on concurrent commits or returning `409 revision_conflict`.
  Explicit `expected_revision` mismatches always return `409`, and split UTF-8
  slice errors on torn reads are caught and discarded cleanly.
- **Deep ownership no longer looks like a module with no callees:** module
  and class expansion follows at most six containment hops. If a further
  owned symbol remains, impact results set `truncated` and the panel says
  some dependents may be missing instead of reporting that none were found.
- **Impact paths no longer join ownership onto the previous target:**
  returned edges keep the stored `CONTAINS` direction. Incoming results walk
  that edge in `reverse` so the chain is caller, owned symbol, then container,
  and the symbol appears once. Outgoing results walk ownership forward.
- **Impact reads no longer mix revisions:** a Neo4j read transaction does not
  freeze the graph. Impact, callers, callees, dependency-path, and
  affected-tests queries re-check the project revision after the last lookup,
  discard a torn attempt, and return HTTP 409 (`error.retryable: true`) when
  every bounded attempt races a commit. A mixed graph is never labeled with
  the newer revision.
- **Incomplete incremental closure safety:** `_apply_updates` / `_parse_closure`
  no longer swallow read/parse failures on changed files or unchanged closure
  importers/dependencies; incomplete project batches abort before Neo4j writes,
  `POST /graph/update` returns `status: "incomplete"` with `errors`, multi-project
  batches isolate failures per project, and `WatchService` retries transient
  failures with bounded backoff (including startup catch-up), coalesces
  duplicate events, reports exhausted retries, and cancels pending retries at
  shutdown
- `treeStore.focusNode` now walks ancestor containers top-down and `selectNode`
  updates React Flow's `selected` state so programmatic path navigation selects
  nested symbols reliably
- **Independent-review remediation (four reproduced integration
  failures):** incremental updates no longer drop the changed module's
  outgoing dependency relationships (a comment-only edit used to delete
  every edge to its imports); every update path is routed to its owning
  indexed project from the database (indexing a second project no longer
  blocks updates to the first, and restarts/watchers use the same
  routing); full reindexing now reconciles obsolete entities — deleted
  files, removed symbols, renamed-away packages and obsolete edges — in
  the same transaction as the new writes, guarded by on-disk existence;
  and Project→root-package CONTAINS links are created after packages are
  stored (root queries previously returned `root_count` 0)
- Six further defects found while driving the real stack: the expand
  route omitted child counts (nothing beyond level two could be
  expanded); a single Neo4j connection attempt at startup degraded the
  API permanently against containerized databases (now a bounded retry
  window); changes made while the backend was down are now caught by a
  startup baseline scan; response validators rejected backend JSON nulls
  (the graph never rendered against the real API); the WebSocket URL is
  derived from the configured API base instead of hardcoded port 8000;
  and reconnect recovery rebuilt the graph with duplicate-suffixed node
  IDs, losing expansion and selection state
- Graph revisions now advance on reindex only when the graph actually
  changed; equivalent reindexes no longer bump

### Added

- Live file watching: watchers resume for every indexed project at
  startup and start on new ingestion; debounced events flow through the
  incremental pipeline and broadcast `graph_updated` with the committed
  revision and affected modules. Directory moves are expanded to their
  files; editor atomic saves and duplicate events collapse. The frontend
  applies targeted updates (affected branches re-expand; selection,
  viewport, zoom, search and breadcrumbs preserved) and recovers missed
  events via revision comparison on reconnect instead of resetting the
  graph
- Persistent incremental indexing: the baseline (project identity, file
  content hashes, symbol hashes, dependencies, revision, index version)
  lives in Neo4j, so updates work after restarts and CLI/API ingestion
  share one baseline. Updates re-parse only changed files and their direct
  importers, commit atomically with a revision bump, and roll back cleanly
  on failure (`POST /graph/update` now reports the committed `revision`)
- Disposable-Neo4j integration suite
  (`tests/test_incremental_integration.py`): index → restart → modify /
  rename / delete / new-file update matches a clean reindex; no-op writes
  nothing; failed transactions roll back and retry; unchanged files are
  not reparsed; repeated indexing has no duplicates; same-path projects
  stay isolated
- `docs/INDEXING.md` documenting the baseline, closure linking, rename
  semantics and migration
- Project-scoped graph identities: all node IDs are prefixed with a stable
  project key (normalized git origin remote, directory name, or explicit
  `--project` / `project` value); two checkouts of one repository produce
  identical IDs and unrelated projects stay isolated in one database
- `Project` nodes recording root path, remote URL, index version
  (`INDEX_VERSION = 2`) and last-indexed timestamp; `GET /graph/projects`
  endpoint; `?project=` filters on `/graph/root` and `/search`
- `--project` option on the CLI parse scripts and `project` field on
  `POST /graph/parse`
- Canonical parser golden fixtures (`backend/tests/fixtures/canonical_pkg`)
  with a hand-derived expected graph covering relative imports (levels 1-3),
  aliases, re-exports, identical filenames, shadowing, constructors,
  self/cls calls, nested classes/functions, static/class methods, circular
  imports, wildcard imports, dynamic access and syntax-error files
- 34 canonical-graph, streaming-equivalence and incremental-equivalence
  tests (`tests/test_canonical_graph.py`, `tests/test_graph_updates.py`)
- Unresolved call/import tracking with source locations; graph validation
  (no dangling edge endpoints)

### Changed

- **Unified parsing:** CLI, REST API, deep parser, incremental indexing,
  streaming parser and the tree endpoint now all use the canonical
  `ProjectParser` pipeline; `TreeSitterParser` + `RelationshipExtractor`
  are no longer used for graph ingestion
- Node IDs are project-scoped relative paths everywhere (previously the
  API path used absolute filesystem paths); reindex existing databases
  (never auto-deleted; see docs/API.md migration note)
- All node routes accept IDs containing path separators (`:path`
  converters, ordered so specific routes match first)
- `__init__.py` modules are child modules of their package; imports of a
  package name target the Package node
- Nested classes/functions get full scope-path IDs and correct parents
- Removed `--max-depth` / `--include-variables` from the CLI so CLI and API
  results are identical by construction

### Fixed

- Bare-name calls no longer match same-named symbols in other modules
- Wildcard imports no longer create speculative symbol edges; heuristic
  `INSTANTIATES` edges removed from canonical output
- Streaming parser preserves cross-chunk references (single shared symbol
  table, one final link)
- Package/module qualified-name collision for `__init__.py` packages

### Removed

- Heuristic INSTANTIATES edges from canonical ingestion (capitalization
  heuristic could misattribute calls)

### Added (pre-existing)

- MIT `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`
- GitHub Actions CI (backend pytest/ruff, frontend lint/type-check/test)
- Dependabot config for npm, pip, and GitHub Actions
- `examples/demo_pkg` sample project for first-run
- `make demo` / `scripts/first_run.sh` one-command path to first graph
- Graph legend, empty-state setup CTA, health banners, WebSocket wiring in App
- Parse path allowlist enforcement (`API_ALLOWED_PARSE_PATHS`)
- CLI entrypoint `cli_main:main` (`neurocode`)
- Docs: `BENCHMARKS.md`, `UI.md`, `llms.txt`, launch drafts under `docs/launch/`
- Positioning README (persona, pitch, ReactFlow stack truth, competitor table)
- Neo4j Docker image pin to `5.26-community` LTS

### Fixed

- README claimed Sigma.js; actual renderer is ReactFlow
- Placeholder `your-org/neurocode` clone URLs
- `RelationshipType` TypeScript definition was corrupted

### Changed

- Performance table labeled as goals; measurements live in `docs/BENCHMARKS.md`
- Edge stroke contrast increased on dark canvas

## [0.1.0] — TBD

Initial public alpha tag when pre-launch exit criteria are met (see `docs/launch/PRE_LAUNCH_EXIT.md`).
