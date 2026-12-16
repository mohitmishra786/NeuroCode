# NeuroCode final implementation prompt — Finish the local Python MVP

This is the last implementation prompt for this milestone. Execute Steps 1–7 in one continuous effort. Finish with a single delivery report. Do not generate a Phase 10 prompt, ask the user to choose the next task, or turn optional improvements into new prerequisites.

## Scope and stopping point

- Finish the two indexing fixes, the local VS Code extension, its installable VSIX, verification and documentation. The user already chose this scope. Resolve routine implementation decisions independently and record material assumptions in the final report.
- When a check fails, diagnose it, fix defects that affect this scope and rerun the relevant checks. Keep going through independent work if one check is blocked. Ask for input only when a specific missing decision or permission genuinely prevents completion and no authorized alternative exists.
- Keep MCP, new languages, a general web project picker, publishing, further performance targets and unrelated enhancements outside this milestone. Record incidental findings briefly in the final report. Do not start another roadmap cycle.
- The local MVP is complete when both regressions are fixed, the editor workflow works in a real host, the local VSIX is installable, the required checks pass and the docs describe how to use it. If a required check remains blocked, name the exact gap and distinguish verified functionality from unverified claims. Do not claim production readiness.

Continue on `feat/local-code-intelligence` in `mohitmishra786/neuro-code`. The reviewed revision was `c068456`. Resolve two reproduced Phase 8 regressions first. Then deliver a local VS Code extension that answers “If I change the Python function under my cursor, what depends on it and which tests should I inspect?”

## Working agreement

Read `AGENTS.md`, `docs/IMPLEMENTATION_PROGRESS.md`, `docs/INDEXING.md`, `docs/IMPACT_ANALYSIS.md`, `docs/API.md` and `docs/BENCHMARKS.md`. Inspect branch, status, recent history and diffs. Preserve existing edits and all untracked prompts. Keep the same branch, stage only your changes and make focused local commits. No push, PR, release, extension publication or later roadmap work.

Work through these steps in order. For each defect reproduce it in a permanent failing test, record the observed behavior, fix it and rerun targeted checks. Use real disposable Neo4j, isolated temporary projects, ports, profiles and unique container names. Clean up only your own resources. Do not clear a configured personal database. No broad skips, weakened checks, suppressed type errors or increased resource limits. Update the tracker with evidence. Continue through verification without waiting for routine decisions.

## Step 1 — Keep partially ingested graphs private and recover after interruption

At the reviewed revision a cancelled first index exposed an incomplete project. A successful retry left its persisted revision at zero. Recreate the following with `source_client` and `_index` from `backend/tests/test_source_api.py` or equivalent real database fixtures.

1. In a temporary directory create `a.py`, `b.py` and `c.py` containing `def f(): return 1` with a final newline. Use project key `cmp`. In the test only, monkeypatch `graph_db.ingest._CHUNKED_MODULE_LIMIT` and `_INGEST_MODULE_CHUNK` to 1. This exercises the real large-project path at small scale.
2. Wrap the instance's `bulk_create_nodes`. Delegate the first call to the original. On the second call raise `asyncio.CancelledError`. Verify the exception propagates. Before retry, `db.list_projects()` returned project cmp at revision 0 and `db.get_root_nodes("cmp")` returned `cmp::a.py`. Both should expose no published graph.
3. Restore the original method and reindex the same project. In the reproduction the Project row still had revision 0. Assert the response, stored revision and reader-visible graph agree at revision 1. Compare IDs, ownership, edges, hashes and ranges with an independent clean index. Assert the next real edit advances to 2.
4. Add deterministic barriers before publication. From a separate reader check scoped and unscoped project listing, roots, search, node/children, impact and source while ingestion is paused. Also check watcher startup, path ownership and revision notifications. A partial project must never appear ready. Keep a second healthy project visible and unchanged throughout.
5. Cover cancellation during relationship batches, an ordinary write failure, an interrupted cleanup and a simulated process death leaving persisted staging records. Recreate the client before retry. Exercise a crash after the last data chunk but before publication, followed by an identical retry. Test concurrent attempts for one key so one writer cannot delete another's successful result.

Inspect `backend/graph_db/ingest.py` and `neo4j_client.py`. The chunk loop commits multiple transactions. Its exception handler misses asyncio cancellation. The fallback assumes revision zero implies a new node, while `create_project` initializes revision only on creation. Fix visibility, publication and recovery together. Use explicit staging ownership and an atomic publication rule, or another design demonstrated by the tests. Preserve cancellation propagation. Ensure cleanup is bounded, idempotent and scoped. Handle abandoned state even when no cleanup ran. Distinguish genuinely unpublished records from legacy projects. Do not rely on a single UI filter or make existing-project updates partially visible. Keep the stock 2 GiB container budget.

## Step 2 — Refresh checkout ownership when graph contents are identical

Second independent reproduction using the same fixtures and disabled watcher.

1. Create separate directories A and B, each with identical `m.py` containing `def f(): return 1` plus newline. Index A and then B using the same explicit project key `cmp`. Both parses must complete.
2. Remove only A's temporary `m.py`. Call `_get(db, "cmp::m.py::f")`. At the reviewed revision the project still pointed at A and the response was HTTP 404 with code `unavailable`. B is intact. Expect HTTP 200 and the exact function text from B.
3. Trace the unchanged-reindex return in `store_project_index`. Distinguish identical content at an identical root from changed project metadata. Refresh the root, name, applicable version and persisted absolute paths as needed. Preserve canonical IDs. Audit watcher registration, baseline lookups, stale caches, Git snapshot lookup and source reads. Define revision and invalidation behavior for relocation explicitly. Preserve zero graph writes on a genuine unchanged same-root reindex.
4. Test A → B → A, equivalent normalized paths, same Git origin in two checkouts, CLI → API, restart and two independent projects. Verify updates in the current root advance the correct project. Old-root edits must not corrupt it. With watchers enabled prove new-root notification and old-root isolation. Include an incomplete relocation that preserves the prior valid checkout.

Run both regression groups, differential indexing, restart, source, Git and watcher tests before starting the extension. Run a small chunked smoke case now and the production-size check in Step 7.

## Step 3 — Resolve an editor position to the indexed symbol

Inspect existing routes and models before adding an endpoint. The editor needs a project-scoped lookup by relative file path and cursor position. Reuse an equivalent route if available. Otherwise implement a small typed read-only API, for example `GET /graph/symbol-at-position`, documented in OpenAPI and `docs/API.md`.

- Accept an exact project key, project-relative path, zero-based line and UTF-16 character offset, plus an optional expected revision. Define the response with canonical node ID, kind, qualified name, relative path, revision, content hash and selection range. Include the position units explicitly. Expose the published revision through project discovery if needed. At the reviewed revision `ProjectResponse` omitted it.
- Resolve candidates for one indexed file with a bounded query. Reuse canonical ownership and Phase 6 consistent-read and hash checks. Do not parse the workspace again, infer IDs from filenames or download the entire graph. Never accept a client-specified server root. Return metadata only.
- Convert VS Code UTF-16 coordinates to indexed UTF-8 byte positions correctly. Honor exclusive ends, CRLF, tabs, decorators, nested functions, methods and non-BMP characters. Select the innermost supported containing definition deterministically. Document behavior for whitespace, gaps, ambiguous spans, invalid coordinates, module scope and files with no definition.
- Cover revision changes during lookup, stale disk bytes, unindexed and unpublished projects, duplicate relative paths in two projects and a project key containing slashes. Reject outside-root files. Use structured errors with an actionable retry path. Keep existing source and impact contracts compatible.

## Step 4 — Build a small local VS Code client

Use a self-contained TypeScript package such as `extensions/vscode/` with strict types, its own lockfile, lint, tests, build, debug configuration and packaging scripts. Keep the web frontend independently buildable. Verify supported VS Code APIs against the selected engine and installed typings. Use the native Tree View, commands and editor navigation. Avoid a duplicate graph renderer, parser, database driver or bundled backend.

- Provide commands to select an indexed project, analyze the active symbol, show callers, show callees, list potentially affected tests and refresh. Add Python editor context actions and a discoverable view. Use the existing impact, callers, callees, affected-tests and source contracts. Keep expensive work user-initiated.
- Default to the existing local API. Expose a user-controlled endpoint setting with clear documentation. Do not send source text, credentials, repository remotes or telemetry. Honor Workspace Trust and avoid automatic backend startup, indexing or executing workspace content. Show actionable guidance when the backend is offline or the project has never been indexed.
- Match canonical local roots to workspace folders, supporting multi-root windows, nested projects and identical filenames. Use the deepest valid owner and prompt explicitly if ambiguous. Store a choice per workspace folder. Revalidate when projects move or disappear. Decline unsupported remote filesystems or mismatched roots with an explanation.
- For a dirty document explain that analysis uses the indexed saved version. Provide explicit save-and-retry or wait-for-index guidance. Never silently save. Validate the active document version, indexed bytes and revision before applying results. Ignore cancelled or stale responses after a file, cursor, project or revision change. Dispose listeners, sockets and in-flight work.
- Use bounded requests with timeout and cancellation. Support project-specific revision refresh via the existing WebSocket contract or an equivalent tested invalidation mechanism. Revalidate after reconnect. Keep unrelated projects' results intact. Avoid request loops and full graph fetches.

## Step 5 — Make impact evidence navigable

Render the selected qualified symbol, project, indexed revision and depth. Group direct callers, indirect dependents, callees and possible tests. Include relationship type, depth, file and line, and make the dependency chain inspectable in its correct stored direction. Label test detection as heuristic. Distinguish no matches, incomplete traversal, additional pages and stale data.

Use the actual API totals and paging flags. Verify a 125-caller fixture can reach caller 125. Deduplicate results by canonical identity within each group. Never combine pages from different revisions. On selection open the verified workspace file and reveal the exact definition using UTF-16 editor ranges. Refuse stale or mismatched locations. Preserve user edits and focus appropriately. Provide keyboard-accessible commands, descriptive labels and status messages independent of color.

## Step 6 — Verify in a real Extension Development Host

Add deterministic unit tests for API parsing, route encoding, workspace resolution, position conversion, stale-response handling, pagination, timeouts, cancellation and cleanup. Include separate projects with the same relative paths, a delayed response after switching tabs and a stale revision during pagination.

Run an actual VS Code Extension Development Host with an isolated user profile and extensions directory against temporary Python projects, FastAPI and disposable Neo4j. Use the installed VS Code executable if suitable. Automate activation, command execution, tree contents, selection and the final editor URI and range. Cover a nested method with Unicode text, a dependency path, an affected test, a caller on page two, a dirty buffer, save and reindex, removal or rename, backend restart and project switching. Assert no user file changes except deliberate fixture edits. Report separately what unit tests and real host tests exercised.

Build a local VSIX, inspect its contents and verify it activates in an isolated profile. Exclude credentials, local settings, fixtures, logs, backend code, unneeded dependencies and generated repositories. Do not publish or commit the binary. Document installation, API setup, workspace mapping, supported environments, shortcuts, privacy behavior, limitations and a reproducible demo.

## Step 7 — Verify the whole branch and report evidence

Run these checks sequentially from the repository root, plus the extension's install, lint, type check, tests, build, host integration and packaging commands. Inspect test resource names before running. Record actual counts and skips.

```sh
(cd backend && .venv/bin/ruff check . && .venv/bin/mypy . && .venv/bin/python -m pytest -v -rs)
(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)
(cd frontend && npm run test:e2e)
backend/.venv/bin/python scripts/verify_phase4_live.py
git diff --check
git diff --check origin/main...HEAD
git status -sb
git log --oneline c068456..HEAD
```

Check the three Phase 8 scripts explicitly if backend type checking omits them. Run the smoke benchmark with `--require-neo4j` and a unique output directory. Repeat the 10,000-file ingest, no-op reindex and clean-reference comparison using the documented Phase 8 workload and resource limits. Exercise a real chunk interruption and restart at scale. Record visibility, persisted revisions, query counts, memory, timing and cleanup. Compare with `docs/benchmarks/phase8_results.json`, whose optimized run identifies `557618e`. Report hardware differences and sample counts. Keep the original artifact intact.

The supplied baseline had 282 backend tests, 187 frontend tests and 56 browser checks. The two independent reproductions in Steps 1 and 2 were outside that suite. Explain coverage changes. Mark real host or database checks unverified if unavailable. Do not claim a benchmark from a previous run as a new result.

Update the implementation tracker, indexing and API docs, extension guide, README and changelog. End with one self-contained delivery report stating whether the local MVP meets the criteria above. Include the final commit, both defects before and after, the VSIX path and install command, a short example of analyzing a Python function, verification outcomes, any limitations and the final Git status. Leave the branch local and stop. No follow-up prompt or request to continue.
