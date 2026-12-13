# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
(0.x = early API may break).

## [Unreleased]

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
