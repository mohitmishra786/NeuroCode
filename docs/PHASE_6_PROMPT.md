# NeuroCode implementation prompt — Correct impact results and add source navigation

Continue on `feat/local-code-intelligence` in `mohitmishra786/neuro-code`. The independently reviewed revision is `a89d414`. Implement the following steps in order. Complete the four corrections first, then build source navigation in the same session. Stop after Phase 6.

## Working agreement

- Read `AGENTS.md`, the current implementation tracker, `docs/INDEXING.md`, `docs/IMPACT_ANALYSIS.md` and `docs/API.md`. Inspect `git status -sb`, `git log -10 --oneline` and local diffs. Preserve existing edits, including untracked handoff prompts. Do not stage them automatically.
- Work on one change at a time. Show a failing regression test before each fix, verify the observed failure, implement the fix, run targeted checks and make a focused local commit. Update `docs/IMPLEMENTATION_PROGRESS.md` with actual results. Keep the existing branch. Do not push, create a PR, merge or deploy without explicit permission.
- Use disposable databases and temporary projects. The test fixtures clear the configured database. Keep production and personal data out of tests. Avoid concurrent runs with shared ports, paths or Docker names. Use unique resources and clean up only those owned by the current run.
- The supplied suite already covers the two incremental read failures previously observed. Keep both directions green, including revision, baseline, retry and clean-index equivalence. Do not reimplement those fixes.
- The independent checks below were run outside the repository. Recreate permanent tests from these instructions. No temporary files are required.

## Preflight — Make test runs reproducible

Two independent runs at the reviewed revision hit Docker exit 125 while starting the fixed-name `neurocode-it` container in `backend/tests/conftest.py`. The first had 213 passes and 3 setup errors, the second 197 passes and 19 setup errors in another module. Exit 125 alone does not identify the cause.

Give each fixture a unique container name, let Docker allocate a loopback port, read back the assigned port and use the returned container ID for readiness diagnostics and cleanup. Surface startup stderr with sensitive values redacted. Keep skip-on-unavailable behavior distinct from a container launch failure. Verify two consecutive runs and parallel isolated test modules. Avoid sleeps as a substitute for readiness. Make this a separate test-only commit.

## Step 1 — Prevent mixed revisions in impact responses

**Reproduced on real Neo4j 5.26.** A response marked revision 1 contained a caller first committed at revision 2. A single transaction in `Neo4jClient.graph_read()` did not establish the consistency promised in the docs. The current concurrency test uses sleeps and can miss the critical interval.

Add a deterministic integration test in `backend/tests/test_impact_integration.py`. Use the existing isolated client fixture, disable watchers and use a separate writer client connected to that same disposable database.

1. Index project `one` with `library.py` defining `helper()` and `caller.py` importing and calling it from `run()`. Assert revision 1 and the exact caller ID.
2. Pause the first call to `get_dependency_frontier` after the reader has obtained the revision. Use an explicit synchronization barrier or a one-shot wrapper around the original method. Avoid timing-dependent sleeps.
3. Before allowing traversal to continue, create `new.py` containing `from library import helper` and `def another(): return helper()`. Commit through `graph.apply_file_changes([new_path], writer)`. Verify the write reached revision 2. Close the writer in a finally block.
4. Analyze `one::library.py::helper` with CALLS only. A successful response must pair revision 1 with only `one::caller.py::run` or revision 2 with both that caller and `one::new.py::another`. Reject any mixed pair. Confirm a subsequent fresh read sees revision 2.

Fix the shared read logic in `backend/graph_db/impact_service.py` and `backend/graph_db/neo4j_client.py`. Cover impact, callers, callees, affected tests and dependency paths, including early returns and metadata lookups. One approach is to read the project version before any graph-dependent work and again after the final lookup, discard inconsistent results, and repeat the entire operation in a fresh transaction. Use bounded attempts and an explicit retryable response under sustained writes. Never relabel a mixed result with the newest revision. Account for deletion or replacement during the read. If you choose serialization, design the barrier test so the writer cannot deadlock the reader. Test with independent clients and multiple writes.

## Step 2 — Reject stale frontend results during initial loading

**Reproduced in Vitest.** The store knew project revision 2 while exposing a revision 1 result with `isStale === false`. The sequence counter alone does not cover graph changes during an initial request.

Extend `frontend/src/stores/impactStore.test.ts` using the existing `makeResponse` helper. Start with no result and `projectRevisions: {impact: 1}`. Mock `api.getImpact` with a deferred promise. Run this sequence.

```typescript
const pending = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
useImpactStore.getState().handleProjectRevision('impact', 2);
resolveFirst(makeResponse({ revision: 1 }));
await pending;
```

Assert that revision 1 cannot be displayed or highlighted as current. Verify a successful revision 2 refresh in the mounted panel. Repeat for reconnect via `syncProjectRevisions`, two consecutive revision events, switching projects, a removed project, an unrelated project's update, and clearing the panel mid-request. A late response must never resurrect cleared results. Keep revisions monotonic for an existing project and avoid refresh loops or a stuck loading state. Test project removal and re-addition separately from ordinary out-of-order notifications.

Inspect `frontend/src/stores/impactStore.ts`, `frontend/src/hooks/useWebSocket.ts` and `frontend/src/components/ImpactPanel.tsx`.

## Step 3 — Display ownership and dependency evidence accurately

**Reproduced with the same two-file fixture.** Selecting `one::library.py` returns these actual edges in the incoming result.

```text
caller.py::run   --CALLS----> library.py::helper
library.py       --CONTAINS-> library.py::helper
```

These edges converge on the helper. Concatenating their targets as a single forward path creates a fictitious self-containment step. The current expected JSON repeats this representation.

- Keep stored edge directions intact. Represent the caller-to-helper dependency path and owner-to-helper containment chain separately, or provide explicit traversal directions and render a reverse arrow for the ownership step. Preserve existing clients or document and test a migration.
- The user should see that run calls helper and that library owns helper. The helper must appear once in the displayed chain. All three targets must be clickable and highlight the correct real nodes and edges.
- Apply the same rules to nested classes and methods, direct symbol selections, outgoing results and multiple dependency hops. Ownership does not increment dependency depth. Maintain existing sibling exclusions.
- Review `_traverse`, `impact_expected.json`, the API types, highlight computation and path rendering together. For each returned path verify endpoint continuity under the documented model and actual edge membership in Neo4j. Add a browser assertion for the exact node and arrow sequence. Never fabricate a reverse CONTAINS edge.

## Step 4 — Report incomplete ownership traversal

**Reproduced on real Neo4j.** A module containing eight nested functions has a stored CALLS edge from its innermost function to an imported helper. Module-level CALLS analysis returned an empty outgoing list and `truncated=false`.

Generate the fixture with the following source, alongside the same library module.

```python
source = "from library import helper\n"
source += "".join("    " * i + f"def f{i}():\n" for i in range(8))
source += "    " * 8 + "return helper()\n"
(tmp_path / "deep.py").write_text(source)
```

First verify the innermost CALLS relationship directly in the database. Then analyze `one::deep.py`. Inspect `MAX_OWNERSHIP_DEPTH` and `_expand_ownership_seeds`. Either traverse all reachable owned symbols within a bounded node budget or detect omitted descendants and expose truncation. Test just below, exactly at and beyond the limit. The exact-limit case with no omitted descendants should remain complete. Verify that the UI distinguishes partial results from no dependents. Preserve cycle protection, project filters and deterministic ordering.

**Entry condition for Phase 6.** All four regressions must have permanent tests and pass. Run the existing ingestion, impact, frontend store and browser checks. Record the results. Update any inaccurate snapshot or path guarantees in the documentation before continuing.

## Step 5 — Persist exact source ranges

The product goal is to click a search result, graph node or impact path and immediately inspect the correct local definition without losing the graph context.

1. Trace source locations from `backend/parser/project_parser.py` through `backend/parser/models.py`, `backend/graph_db/ingest.py` and the Neo4j write methods. At the reviewed commit the parser collects detailed spans but the symbol writes mainly persist the starting line.
2. Store a project-scoped owning module ID and exact location for supported classes, functions, nested definitions, methods and variables. Use project-relative POSIX paths in public responses. Define whether decorators are included and how modules, packages and missing ranges behave. Never guess a symbol's range from the next symbol name.
3. Specify byte offsets, line numbering, column units and exclusive end semantics. Convert parser byte offsets correctly for browser text rendering and editor links. Test non-ASCII identifiers, emoji before a selection, multiline signatures, tabs, CRLF, decorators and a final line without a newline. Respect the existing parser's encoding support and return a clear unsupported state when necessary.
4. Ensure full indexing, incremental changes, CLI ingestion and restart recovery produce matching ranges. Plan a non-destructive backfill or explicit reindex path for older indexes with unchanged content hashes. Do not clear unrelated projects.

## Step 6 — Add a bounded local source API

Implement `GET /graph/source/{node_id:path}` using existing FastAPI patterns and typed responses. Accept an optional expected revision and a bounded context size. Define a stable response with project key, canonical node ID, project revision, relative file path, language, requested definition range, returned excerpt range and source text. Return enough information to highlight the exact selection.

- Resolve the project and owning file from indexed metadata. Verify project membership and reuse the configured allowed-root checks. Resolve symlinks and check containment under both the indexed project and allowed roots. Never accept an arbitrary filesystem path as the source of truth. Avoid exposing absolute local paths, raw exceptions or source contents in logs.
- Read without blocking the event loop. Bound file reads, response bytes and context lines. Apply the persisted content hash and revision checks to the same bytes used for the excerpt. If the on-disk file changed before indexing, return a recoverable stale state instead of highlighting outdated coordinates.
- Document distinct outcomes for missing symbols, unavailable files, unsupported nodes, permission failures, oversized files, and revision conflicts. Never send source to external providers. Prevent source responses from entering persistent browser caches by default.
- Test real HTTP requests using a disposable Neo4j database. Cover project keys containing slashes, duplicate filenames across projects, out-of-root symlinks, moved files, stale hashes, rapid edits, restarts and the old-index migration path. Validate excerpt text and exact spans against hand-authored expected values.

## Step 7 — Build the source viewer

Integrate with the current React explorer, Zustand selectors and API client. Prefer a focused source panel using the existing visual language.

- Offer View source from node details, search navigation and impact results. Preserve the analyzed target, expanded branches, zoom, pan and search state when opening and closing the panel.
- Show the project-relative filename, line numbers, selected range and surrounding context. Provide local syntax highlighting, copy selection, copy relative path, copy symbol reference and an explicit user-initiated editor action where the local checkout can be mapped safely. Keep code as escaped text. Do not assume the backend and browser have identical filesystem paths.
- Provide accessible keyboard controls, focus restoration, loading, empty, stale and retry states. Cancel superseded requests. Invalidate on the owning project's revision change. A late response for another selection must never overwrite the current excerpt.
- Test source selection and highlighting in Vitest and real Chromium. Navigate from controller to service to repository, inspect a multiline method, edit it while the panel is open, verify refresh after commit, then rename or remove it. Assert the exact displayed lines and preserved graph state. Test an unrelated project update and a delayed response.

## Step 8 — Verify and hand off

Run the final checks from the repository root. Record exit codes, counts, skipped tests and any retries. If Docker startup fails, capture stderr and confirm the full suite works in isolation. The shared fixture currently uses a fixed container name. Prefer unique run-specific names and clean up by container ID. Never remove an unrelated running container.

```bash
(cd backend && .venv/bin/ruff check . && .venv/bin/mypy .)
(cd backend && .venv/bin/python -m pytest -v -rs)
(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)
(cd frontend && npm run test:e2e)
backend/.venv/bin/python scripts/verify_phase4_live.py
git diff --check
git diff --check origin/main...HEAD
git status -sb
```

Update `docs/API.md`, `docs/IMPACT_ANALYSIS.md`, `docs/INDEXING.md`, `docs/UI.md`, `CHANGELOG.md` and the progress tracker. Include the source contract, an example, migration steps, verified browser behavior and limitations. Report each fix with its regression test and commit. Assess Phase 7 readiness without starting it.
