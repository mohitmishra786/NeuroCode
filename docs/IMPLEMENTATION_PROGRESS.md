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
- **Commit SHA:** (this milestone's docs commit recorded below)
- **Next milestone:** Phase 1 — unify parsing engines (canonical pipeline =
  `ProjectParser` semantics for CLI, API, deep, streaming, incremental,
  tree).
