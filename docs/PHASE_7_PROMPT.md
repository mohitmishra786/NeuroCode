# NeuroCode Phase 7 — Compare Git revisions and explain dependency changes

Continue on `feat/local-code-intelligence` in `mohitmishra786/neuro-code`. The reviewed baseline is `0c7513c`. First correct the independently reproduced Phase 6 source race. Then implement Git comparison through the UI. Stop after Phase 7.

The user should be able to answer “What changed on this branch, who depended on the removed code, and what might be affected now?” Every answer must be traceable to the exact version of the code it describes.

## Working agreement

- Read `AGENTS.md`, `docs/IMPLEMENTATION_PROGRESS.md`, `docs/INDEXING.md`, `docs/IMPACT_ANALYSIS.md` and `docs/API.md`. Inspect status, local diffs and recent commits. If HEAD advanced, check which tasks still apply. Preserve existing work and all untracked prompt files. Never reset or stash user changes.
- Work sequentially. For each step write the smallest meaningful failing test, record its actual failure, implement, run targeted checks and inspect the diff. Make focused local commits of your own changes only. Update the tracker with evidence and remaining gaps. Continue through verification without waiting for routine approval. No push, PR, merge or deployment.
- Use temporary Git repositories, disposable Neo4j and uniquely allocated test resources. Check cleanup paths before running existing browser scripts. Never clear a personal database. Avoid weakening assertions, suppressing type errors, broad test exclusions or generating expected values from the implementation.
- Keep the local-first design. No network Git operations, code execution from the compared repository, new language support, general project picker or Phase 8 benchmarking work.

## Step 1 — Fix mixed revisions in live source excerpts

I reproduced this at `0c7513c` with a temporary pytest against real Neo4j. Recreate the test permanently in `backend/tests/test_source_api.py` using its existing fixtures. It requires no external test file.

1. With the watcher disabled, index project `p` containing `spans.py` with bytes `b"def f():\n    return 1\n"`. The node is `p::spans.py::f`.
2. Wrap `db.get_node_by_id` once. After the original method reads that function, save its result, restore the original method, replace the file with `b"# inserted\ndef f():\n    return 2\n"` and await a real full reindex under the same key. Return the saved row to the pending request. Use a deterministic barrier or equivalent hook if the implementation changes. Assert the interleaving actually ran.
3. Call `_get(db, key)` without an expected revision or context. The observed HTTP 200 carried revision 2 and the new hash, but selected bytes [0,21) and returned `"# inserted\ndef f():\n "`. The correct revision 2 selection is [11,32), lines 2–3, text `"def f():\n    return 2"`.
4. Inspect `backend/graph_db/source_service.py`. The first node read precedes the initial revision read. The final revision check misses a commit in that interval. Capture owner and revision before consuming any range, read all metadata consistently and revalidate the revision after reading the file. Review the impact service's bounded retry strategy. A transaction alone is insufficient evidence of repeatable reads. Preserve one byte buffer per attempt for hash and excerpt.
5. Require a coherent retry result or a retryable 409. An explicit expected revision 1 must conflict after the commit. A fresh request for revision 2 must succeed with exact hash, range, text and selection. Exercise concurrent removal, repeated changes, stale disk bytes and a multibyte prefix. No mixed result, split UTF-8 exception, unbounded retry or stale selection. Preserve no-store and current error contracts. Run source, ranges and impact tests against real Neo4j before proceeding.

## Step 2 — Write the comparison contract and a real Git fixture

Define a short contract in `docs/GIT_COMPARISON.md`. Use temporary repositories created by tests with local author configuration and deterministic commits. Hand-write expected symbols, edge tuples, counts and example paths. Include these cases in separately inspectable commits.

| History | Required observation |
|---|---|
| Base B | A test calls a controller, which calls a service, which calls a repository function. Include a class hierarchy, unrelated same-named symbol and a second package. |
| Main advances from B | Main-only addition appears in direct main-to-feature comparison and disappears from merge-base-to-feature comparison. |
| Feature advances from B | Insert comments above a function, change a body without changing its signature, add and remove functions, rename a function, redirect an aliased import and call, change a base class. |
| Later feature commit | Rename a file, update references, retain an unchanged symbol, edit another and include ambiguous duplicate definitions in different modules. |
| Dirty checkout | Stage a version, edit it again, delete a tracked file, add an untracked Python file and an ignored file. Verify actual disk content wins and the index survives. |

Test equal endpoints, reversed comparison, a branch with a slash, detached HEAD, missing refs, unrelated histories, a non-Git project and an indexed subdirectory with an unrelated sibling. Capture HEAD, symbolic branch, refs, index entries, staged and unstaged diffs, untracked file bytes and worktree list before and after success, failure and cancellation. Assert the live graph, project revision, baseline and watcher notifications remain unchanged.

## Step 3 — Read two isolated snapshots

- Start with an indexed project key. Resolve the existing allowed root on the server. Scope all files to its repository-relative subtree and keep the original project key even for temporary materializations. Handle overlapping projects independently.
- Support commit vs commit, local branch vs local branch, merge base of two refs vs target tip, and committed ref vs working tree. Resolve selectors to immutable commit IDs once per request. Return both requested and effective endpoints. Handle missing or multiple merge bases explicitly. Distinguish Git IDs, working-tree digests and live Neo4j revisions.
- Prefer read-only Git object access with argument arrays, NUL-delimited paths and batched blob reads. Validate supported selectors, disable optional writes and avoid shell interpolation, checkout, stash, reset, fetch, filters, external diff drivers and hooks. Do not change Git configuration. Keep blocking work off the API event loop.
- For the working tree, combine tracked and nonignored untracked files, honoring the canonical indexing exclusions. Include staged-only changes and unstaged overrides. Handle deletions explicitly. Exclude symlinks and submodules with documented behavior. Handle spaces, Unicode and CRLF. Never follow paths outside the project.
- Freeze a manifest of relative paths and content hashes. Recheck for concurrent edits, additions and deletions. On drift retry within a bound or return a clear conflict. Fail incomplete reads or parses explicitly so they never appear as deletions. Bound time, file count, individual and total bytes, response size and concurrent work. Document defaults and test at and beyond limits. Clean up on every exit.

## Step 4 — Compare canonical graphs and compute impact

Use `backend/parser/project_parser.py` and existing canonical linking logic for each complete snapshot. An isolated temporary directory outside watched roots is acceptable. Normalize all paths back to the indexed project. Never ingest historical nodes into the user's live graph. Prove parity against canonical clean indexing on the same fixture, including links from unchanged importers.

- Match canonical identities first. Record added, removed and modified symbols separately from location shifts. Use a position-independent Python structural fingerprint that includes decorators, defaults, annotations, bases and bodies. Check the existing hash semantics before reuse. Test whitespace, comments, literals, signature changes and nested definitions. Document whether parent changes include child edits.
- For file moves preserve both IDs and report matching evidence. Use conservative one-to-one rename matching. An ambiguous function rename may stay a removal and addition. Never merge same-named symbols across scopes. Normalize confirmed moves when comparing edges so a pure move does not invent dependency changes.
- Compare directed CALLS, IMPORTS and INHERITS including meaningful properties. Retain before/after locations as evidence. Exclude line shifts from dependency identity. Report changed callers and callees, including unchanged files whose resolution changed. Distinguish unresolved references from confirmed edges. Define deduplication and stable sort order.
- Evaluate reverse impact in the base graph for removals and old relationships, and the target graph for additions and new relationships. Evaluate modifications on both sides. Reuse Phase 5 traversal semantics, depth bounds, ownership evidence, cycle handling, deterministic paths, truncation flags and affected-test heuristic. Label the side for every path. Test a removed function with a former caller and a newly redirected call. Show potential effects without claiming tests will fail.
- Assert exact totals independent of pagination, inverse add/remove behavior on reversal and an empty diff for identical graphs. Keep raw source out of comparison payloads.

## Step 5 — Expose a typed FastAPI contract

Follow `backend/api/routes/graph.py` and existing dependency injection. Suggested routes are `GET /graph/git/refs`, `POST /graph/git/compare` and `POST /graph/git/source`. Check route ordering and document final names. Use typed request and response models with explicit project, comparison mode, selectors, snapshot identities, summary, change rows, evidence, impact and limits.

Bind pagination and source reads to the same immutable comparison, project and side. A moving branch must never change page two. Use bounded expiring snapshots or deterministic reconstruction with digest verification. Reject expired or changed working-tree results with actionable refresh guidance. Test wrong-project requests, unknown symbols and missing historical objects.

Reuse Phase 6 excerpt semantics for the selected snapshot, including byte ranges, context limits, hash verification and no-store. Removed symbols must open the base blob even if the live path is gone or reused. Added symbols open the target. Modified symbols offer both. Never silently substitute the live source endpoint. Accept only identifiers bound to the comparison. Keep absolute paths, raw Git stderr and file content out of errors and logs.

## Step 6 — Build the comparison view

Integrate with `frontend/src/App.tsx`, the existing API client, types, Zustand stores, ImpactPanel and source viewer. Provide a project-scoped entry point, base and target selectors, commit input, merge-base option and working-tree target. Show resolved IDs and make the direction clear.

Show totals, filterable changes, old and new paths, relationship direction, impacted dependencies and clickable evidence. Use accessible text and icons alongside color, keyboard navigation, visible focus and announced loading/error states. Distinguish empty results, unavailable Git, incomplete comparison, stale data and truncation.

Cancel obsolete requests and ignore late results after project, selector or side changes. Keep committed comparisons pinned. Invalidate working-tree results when relevant edits are detected and check the digest even if no watcher event arrived. Preserve the explorer's viewport, selection, expansion and search. Never insert deleted historical nodes into the live store. Test rapid selector changes and a delayed source response after switching sides.

## Step 7 — Verify the workflow end to end

Add a real Chromium scenario to `npm run test:e2e` with temporary Git history, FastAPI and disposable Neo4j. Compare divergent branches in both modes, inspect a deleted function and its former caller, switch sides on a modification, inspect a renamed file and compare a dirty checkout. Edit again and prove stale working-tree excerpts cannot be displayed as current. Verify keyboard operation, unchanged repository state, preserved explorer state and no unexpected browser errors.

Run the following from the repository root. Run expensive suites sequentially. Record each exit status and actual counts, including skips and warnings.

```sh
(cd backend && .venv/bin/ruff check . && .venv/bin/mypy . && .venv/bin/python -m pytest -v -rs)
(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)
(cd frontend && npm run test:e2e)
backend/.venv/bin/python scripts/verify_phase4_live.py
git diff --check
git diff --check origin/main...HEAD
git status -sb
git log --oneline 0c7513c..HEAD
```

The reported Phase 6 baseline was 239 backend tests, 178 frontend tests and 33 browser checks. Reconcile changes in coverage. Skipped Docker tests leave real integration verification outstanding. Diagnose failures and rerun affected suites plus the final checks after fixes.

Update the tracker, API docs, comparison guide and changelog. Include a reproducible local demo, one hand-verified before/after example, resource limits, rename uncertainty, unsupported cases and cleanup behavior. Report the source race before and after, commits, exact verification results, outstanding limitations and readiness for Phase 8. Leave the branch local.
