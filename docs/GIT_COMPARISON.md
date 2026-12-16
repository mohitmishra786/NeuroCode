# NeuroCode Git Comparison Contract

NeuroCode compares two versions of an indexed Python project locally, without
network Git operations, without executing code from the compared repository, and
without mutating either the Git checkout or the live Neo4j knowledge graph.

## 1. Comparison Modes and Selectors

Every comparison operates on one already-indexed project (`project`) and two
endpoints (`base`, `target`):

| Mode | `base` | `target` | Effective Endpoints |
|---|---|---|---|
| `commits` | Commit SHA / tag / ref | Commit SHA / tag / ref | Both resolved once to 40-char commit SHAs |
| `branches` | Local branch name | Local branch name | Both resolved once to `refs/heads/<name>` commit SHAs |
| `merge_base` | Ref or commit A | Ref or commit B | Effective base is `git merge-base A B`; effective target is resolved B |
| `working_tree` | Ref or commit | Live working tree (optional label) | Effective base is resolved commit SHA; effective target is working-tree digest |

### Selector Rules

- Branch names with slashes (e.g. `feature/change-impact`) and detached `HEAD`
  (when using `HEAD` or a commit SHA) are supported.
- All selectors are validated before invoking Git (no leading `-`, no control
  characters, no `..` ref traversal tricks, no shell interpolation; Git runs
  with argument arrays and optional writes/hooks/filters disabled).
- Selectors resolve to immutable commit IDs (or a verified working-tree
  manifest digest) **once** per comparison request. Both `requested` and
  `resolved` identities are returned.
- **Equal endpoints** (`base_sha == target_sha`) return an empty diff with zero
  changes.
- **Reversed endpoints** (`target..base`) produce exact inverse additions and
  removals.
- **Merge-base failures:**
  - Unrelated histories (no common ancestor) fail explicitly (`422 no_merge_base`).
  - Criss-cross histories with multiple merge bases fail explicitly
    (`422 ambiguous_merge_base`) rather than picking arbitrarily.
- **Missing refs / non-Git projects** fail explicitly (`404 ref_not_found` /
  `422 not_git_repository`).

## 2. Snapshot Identity and Project Scoping

Three distinct identity spaces are kept strictly separate:

1. **Git snapshot ID:** 40-character commit OID (`git rev-parse --verify`).
2. **Working-tree digest:** SHA-256 over the sorted `(relative_path, content_sha256)`
   manifest of included working-tree files.
3. **Live Neo4j revision:** monotonic integer `Project.revision` in the live
   database (never altered by Git comparisons).

### Subdirectory Scoping

When an indexed project's `root_path` is a subdirectory of a Git repository
(e.g., `repo/packages/svc_a` while `repo/packages/svc_b` is a sibling):

- File discovery is restricted to `repo_relative_prefix` (`packages/svc_a/`).
- Sibling directories outside that subtree are never parsed or reported.
- Node IDs keep the indexed project's `project_key` and project-relative POSIX
  paths (`project_key::app/service.py::run`), even when parsed from an isolated
  temporary snapshot directory.
- Overlapping indexed projects remain independent.

## 3. Snapshot Materialization and Working-Tree Semantics

### Committed Snapshots

- Read-only Git plumbing (`rev-parse`, `merge-base`, `ls-tree -r -z`,
  `cat-file --batch`) extracts blobs via NUL-delimited paths and batched reads.
- Only regular non-symlink `.py` blobs (`100644` / `100755`) honoring canonical
  `ProjectParser` exclusions (`__pycache__`, `.git`, `.venv`, `venv`,
  `node_modules`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `build`,
  `dist`, `*.egg-info`, `.tox`) are included.
- Symlinks (`120000`) and Git submodules (`160000` gitlinks) are excluded and
  counted in snapshot diagnostics (`skipped_symlinks`, `skipped_submodules`).

### Working-Tree Snapshots

- Combines tracked files (`git ls-files -z`) and non-ignored untracked files
  (`git ls-files --others --exclude-standard -z`), filtered by canonical
  exclusions and `.py` suffix.
- **Actual disk content wins:** if a file is staged in the Git index and edited
  again on disk, the working-tree snapshot reads the current disk bytes without
  touching the Git index.
- Tracked files deleted on disk (`not path.exists()`) are excluded as removals.
- Symlinks pointing outside the project root, non-regular files, and submodules
  are excluded.
- Paths with spaces, non-ASCII Unicode, and CRLF line endings are preserved
  byte-for-byte.
- **Drift protection:** the working tree manifest is hashed before reading,
  parsed from the read bytes, and re-verified after reading. Concurrent edits,
  additions, or deletions retry within a bounded limit (`3` attempts) and
  otherwise return `409 working_tree_changed` (`retryable: true`).
- Incomplete reads or parse failures abort explicitly so unreadable files are
  never misreported as deletions.

## 4. Resource Limits

Default operational bounds (configurable/documented):

| Resource | Default Limit | Failure |
|---|---|---|
| Max Python files per snapshot | `5,000` | `413 snapshot_too_large` |
| Max single file bytes | `1,048,576` (1 MiB) | `413 snapshot_too_large` |
| Max total bytes per snapshot | `52,428,800` (50 MiB) | `413 snapshot_too_large` |
| Max comparison payload items | `2,000` per collection (paginated) | Bounded + `total` reported |
| Git / parse timeout | `30s` per snapshot | `504 comparison_timeout` |
| Bounded working-tree drift retries | `3` attempts | `409 working_tree_changed` |
| Cached comparison TTL / capacity | `600s` / `16` snapshots (LRU) | `409 comparison_expired` |

Temporary directories are always cleaned up on success, error, and cancellation.

## 5. Canonical Parsing, Fingerprints, and Rename Matching

Each snapshot is parsed with the canonical `ProjectParser` (producing the exact
same nodes, IDs, packages, and `CALLS` / `IMPORTS` / `INHERITS` edges as clean
full indexing, including links from unchanged importers).

### Structural Fingerprinting

- **Line-shift and comment invariance:** Python symbols carry a
  position-independent structural fingerprint computed from Tree-sitter syntax
  tokens (excluding `comment` nodes, formatting whitespace, and source byte/line
  coordinates).
- Included components:
  - **Functions / methods:** name, async/generator flags, decorators (names +
    arguments), parameter names/types/defaults/splats, return annotation,
    literals, calls/identifiers, nested definitions, and AST structure.
  - **Classes:** name, base classes, decorators, class/instance variables,
    methods, nested classes, and body AST structure.
  - **Variables:** name, type annotation, value AST tokens.
  - **Modules:** imports, top-level statements/definitions.
- **Parent-child semantics:** modifying a child symbol (e.g. a method) updates
  the child's own structural fingerprint **and** propagates to its enclosing
  class/module container fingerprint. Reports separate direct symbol edits from
  pure location shifts (`moved` / `line_shift`).

### Conservative Rename Matching

1. Exact canonical IDs are matched first (`project::path::scope`).
2. Unmatched removed/added modules (file moves) and unmatched removed/added
   symbols within the same kind are matched conservatively **one-to-one** only
   when a unique unambiguous match exists (exact structural fingerprint match
   first, then unique `(kind, signature)` match inside a confirmed moved
   module).
3. Ambiguous duplicates (e.g. two removed and two added modules defining
   identical symbols) are **not** guessed; they remain `removed` and `added`
   with `rename_ambiguous: true` noted in diagnostics.
4. Same-named symbols in different scopes are never merged across scopes.
5. Confirmed file/symbol moves normalize base endpoints before edge diffing so a
   pure move does not invent spurious dependency additions/removals.

## 6. Relationship Diffing and Side-Labeled Impact

- Directed `CALLS`, `IMPORTS`, and `INHERITS` edges are compared using normalized
  `(source_id, target_id, relationship_type, meaningful_properties)` identities
  (excluding line numbers, which are retained separately as before/after
  location evidence).
- Unchanged files whose import/call resolution changed (e.g. target appeared,
  disappeared, or redirected) are reported accurately.
- Unresolved references are tracked separately from confirmed edges across four
  explicit categories: `became_unresolved` (resolved in base, unresolved in
  target), `newly_resolved` (unresolved in base, resolved in target),
  `added_unresolved` (newly introduced unresolved reference with no resolved
  base counterpart), and `removed_unresolved` (deleted or scope-removed
  unresolved reference with no resolved target counterpart, preserving the
  original base `source_id`, `relative_path`, and `line_number`). Resolution
  transitions require opposite-snapshot evidence matching kind, owning scope,
  reference name, and normalized import/self binding under confirmed move
  mappings.
- Results are deduplicated and deterministically sorted.
- **Impact evaluation:**
  - `removed` symbols and `removed` edges: reverse impact evaluated in the **base**
    graph (`side: "base"`).
  - `added` symbols and `added` edges: reverse impact evaluated in the **target**
    graph (`side: "target"`).
  - `modified` symbols: evaluated on **both** `base` and `target` sides.
  - Reuses Phase 5 bounded BFS semantics (`max_depth` default 3, cap 10;
    `MAX_TRAVERSAL_NODES = 2000`; `MAX_STEP_EDGES = 5000`; `MAX_OWNERSHIP_DEPTH = 6`;
    cycle-safe, deterministic tie-breaking, truncation flag, and naming-heuristic
    `affected_tests` without claiming tests will fail at runtime).
  - Summary impact and affected-test counts are computed from the full
    traversal-bounded sets (deduplicated per side, never summed across
    overlapping subjects) before presentation pagination. When a hard traversal
    cap prevents an exact total, `truncated` and `partial` are marked `true`.

## 7. Pagination, Bound Source Reads, and Privacy

- Comparison results are bound to `(comparison_id, project, base_resolved, target_resolved)`
  so pagination (`limit`/`offset` for top-level collections, `evidence_limit`/`evidence_offset`
  for per-subject `incoming`/`outgoing`/`affected_tests` evidence) and source
  reads never drift when a branch moves or a working tree changes. All retained
  impact nodes on any page remain bound for `POST /graph/git/source`.
- Source excerpts for a comparison (`POST /graph/git/source`) verify the active
  comparison snapshot, read the base blob for removed symbols, target blob/disk
  for added symbols, and requested `side` (`base` or `target`) for modified or
  moved symbols. Working-tree source reads verify the current file SHA-256
  against the comparison manifest and reject drift with `409 working_tree_changed`.
- Responses send `Cache-Control: no-store`. Comparison payloads never include
  raw source text, and errors/logs never leak absolute filesystem paths, raw
  Git stderr, or file contents.

## 8. Hand-Verified Before/After Example

In the deterministic test fixture (`backend/tests/git_fixture.py`):

- **Base `B`** (`main` before `M1`):
  - `tests/test_flow.py::test_legacy_flow` —`CALLS`→ `app/legacy_client.py::call_legacy` —`CALLS`→ `core/legacy.py::legacy_helper`
  - `app/repository.py::fetch` —`CALLS`→ `core/legacy.py::target_a` (via `target_a as selected_target`)
  - `core/models.py::CustomHandler` —`INHERITS`→ `core/models.py::BaseHandler`
  - `app/movable.py` defines `keep_me` and `evolve_me`
- **Feature `F2`** (`feature/change-impact`):
  - `core/legacy.py::legacy_helper` is **removed**, `new_helper` is **added**, `core/legacy.py::ping` is **renamed** to `heartbeat` (while `app/repository.py::ping` stays untouched)
  - `app/repository.py` redirects `target_a` → `target_b`
  - `core/models.py::CustomHandler` changes base to `AltHandler`
  - `app/movable.py` moves to `app/relocated.py` (`keep_me` is `moved`, `evolve_me` is `modified` with `path_changed: true`; `app/consumer.py::consume -> keep_me` stays normalized with zero spurious edge diff)
  - `core/dup_one.py` / `core/dup_two.py` replaced by `core/dup_alpha.py` / `core/dup_beta.py` stay `removed` + `added` (`rename_ambiguous_count > 0`)
- **Side-labeled impact:**
  - `core/legacy.py::legacy_helper` (`side: "base"`): incoming dependents are `app/legacy_client.py::call_legacy` (depth 1) and `tests/test_flow.py::test_legacy_flow` (depth 2, `affected_tests`)
  - `core/legacy.py::target_b` (`side: "target"`): incoming dependents include `app/repository.py::fetch` (depth 1), `app/service.py::run` (depth 2), `app/controller.py::handle` (depth 3), and `tests/test_flow.py::test_handle_flow` (depth 4)

## 9. Rename Uncertainty, Unsupported Cases, and Cleanup

- **Rename uncertainty:** Conservative one-to-one matching refuses to guess when
  multiple unmatched modules or symbols share identical structural/rename
  fingerprints (e.g., duplicate `dup_worker` definitions across two modules).
  Those remain `removed` + `added` and increment `rename_ambiguous_count`.
- **Unsupported cases:**
  - Remote-tracking refs (`refs/remotes/...`), network `git fetch`, and Git range
    selectors (`a..b`, `HEAD:path`, option-prefixed strings)
  - Symlinks and Git submodules/gitlinks (skipped and counted)
  - Non-UTF-8 Python source files (`422 unsupported`)
  - Criss-cross histories with multiple merge bases (`422 ambiguous_merge_base`)
  - Unrelated histories with no common ancestor (`422 no_merge_base`)
  - Non-Git directories (`422 not_git_repository`)
  - Non-Python languages and dynamic runtime dispatch
- **Cleanup behavior:** Every snapshot materialization runs inside a
  `tempfile.TemporaryDirectory(prefix="neurocode-git-snap-")` outside watched
  roots and deletes the directory in `finally` on success, error, timeout, and
  task cancellation. In-memory comparison entries are bounded to 16 entries,
  64 MiB (`MAX_CACHE_BYTES`) of estimated retained footprint (cached snapshots
  strip raw file bytes and retain bound symbol locations only), and evict
  automatically after 600s. Expensive snapshot extraction and comparison stages
  run under a bounded concurrency semaphore (`MAX_CONCURRENT_COMPARES = 2`), while
  pagination hits (`comparison_id`) stay lock-free.

## 10. Reproducible Local Demo

Run the self-contained Chromium end-to-end Git comparison walkthrough (boots
disposable Neo4j, FastAPI, Vite, and a temporary multi-branch Git repo):

```bash
cd frontend
node e2e/git-comparison.mjs
```

Or run the full backend Git comparison unit/API tests:

```bash
cd backend
.venv/bin/python -m pytest tests/test_git_comparison_contract.py tests/test_git_snapshot.py tests/test_git_compare.py tests/test_git_api.py -v -rs
```
