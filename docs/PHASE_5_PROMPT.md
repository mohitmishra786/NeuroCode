# NeuroCode implementation prompt — Preserve graph integrity, then build impact analysis

Work in `mohitmishra786/neuro-code` on `feat/local-code-intelligence`. The reviewed commit is `553929a`. Read this entire prompt, then implement one step at a time. Begin with the failing incremental update cases. Continue into Phase 5 once the integrity checks pass. Stop after Phase 5 and report the results.

## Working agreement

- Inspect `git status -sb`, `git log -12 --oneline`, `git diff`, and the current branch before editing. Keep newer work intact. If the branch has advanced, reproduce each issue at the current head before changing it.
- Read `AGENTS.md`, `docs/INDEXING.md`, `docs/IMPLEMENTATION_DECISIONS.md`, and the Phase 4.6 and Phase 5 sections of `docs/IMPLEMENTATION_PROGRESS.md`.
- Preserve existing tests and the single feature branch. Make focused local commits after each verified step. Keep the tracker current with exact commands, outcomes, limitations and commit references. Do not push, open a PR, merge, or change external services without authorization.
- Use an isolated Neo4j 5.26 test database and disposable projects. The test fixtures clear their database. Check for existing containers and temporary paths first. Use unique names and ports for concurrent runs. Clean up only resources you created.
- Keep the work local and Python-first. Leave Git comparisons, other languages, MCP, editor extensions and broader performance work for their own phases.

## Step 1 — Reproduce lost edges during an incremental update

At `553929a`, the reviewer reproduced all nine previous fixes. The normal suite passed with 202 backend tests, 151 frontend tests, 16 browser checks, Ruff, strict mypy, ESLint, TypeScript and the production build. Two additional real Neo4j cases failed. Both exposed the same defect.

The test `test_incremental_closure_read_failure` in `backend/tests/test_phase46_regressions.py` submits an unchanged `gamma.py`. The content hash check returns early. Its simulated parser failure can go unused, and a broad exception handler can conceal unrelated failures.

In `backend/api/routes/graph.py`, inspect `_apply_updates` and its nested `_parse_closure`. A required importer or dependency can fail to parse. The code logs the exception and continues, replaces symbols and edges from an incomplete set, and commits the edited file's new hash. A retry sees matching bytes and skips repair.

### Reproduction matrix

Use the existing `p46_client`, `_make_fixture_project`, and `ingest` helpers. The fixture's `alpha.py` imports `helper` from `gamma.py` and calls it from `Alpha.call_helper`. Use project key `one`.

| File edited with a comment | File whose parse raises OSError | Observed losses at 553929a |
| --- | --- | --- |
| gamma.py | alpha.py | IMPORTS from alpha to helper and CALLS from call_helper to helper |
| alpha.py | gamma.py | Both edges above plus IMPORTS from alpha to the gamma module |

In both directions the revision advanced from 1 to 2 despite the failure. Retrying the same path after restoring the parser returned an empty result.

Strengthen the existing regression test with both cases. Use this test outline as a starting point. Adapt the explicit failure assertion to the contract you implement.

```python
@pytest.mark.parametrize(
    ("edited", "unreadable"),
    [("gamma.py", "alpha.py"), ("alpha.py", "gamma.py")],
)
async def test_incremental_closure_read_failure(
    p46_client: Neo4jClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edited: str,
    unreadable: str,
) -> None:
    from tests.test_differential import snapshot

    root = tmp_path / "one"
    _make_fixture_project(root)
    await ingest(p46_client, root, "one")
    before = await snapshot(p46_client, "one")
    path = root / edited
    path.write_text("# comment only\n" + path.read_text())
    original = ProjectParser.parse_source
    hits: list[str] = []

    def fail_once_per_attempt(self: ProjectParser, file: Path) -> ModuleInfo:
        if file.name == unreadable:
            hits.append(file.name)
            raise OSError("transient read failure")
        return original(self, file)

    with monkeypatch.context() as patch:
        patch.setattr(ProjectParser, "parse_source", fail_once_per_attempt)
        with pytest.raises(IncompleteIngestionError):
            await graph.apply_file_changes([path], p46_client)

    assert unreadable in hits
    assert await snapshot(p46_client, "one") == before
    result = await graph.apply_file_changes([path], p46_client)
    assert len(result) == 1
    assert result[0][1].revision == before["revision"] + 1
    assert await graph.apply_file_changes([path], p46_client) == []
```

Import `ModuleInfo` from `parser.models` and `IncompleteIngestionError` from `graph_db.ingest`. Before patching the implementation, verify the failure occurs for the intended reason. Record the actual lost edges, revision and retry result. Also compare persisted module baselines before and after failure. After successful retry, compare the full graph with a clean reference using `snapshot` and `comparable` from `tests/test_differential.py`. Capture the retry result before any clean reindex can mask the defect.

## Step 2 — Make incomplete updates safe to retry

1. Treat failure to read or parse a required input as an incomplete update for that project. This includes changed files, unchanged importers and unchanged dependencies needed during linking. Keep the distinction between a confirmed deletion, an unresolved import that never existed, and a required file that temporarily cannot be read.
2. Abort the affected project batch before destructive writes. Reuse the existing incomplete-ingestion contract where practical. Keep the prior nodes, edges, properties, hashes, declaration metadata and revision unchanged. Never commit part of a project batch or use an unconditional full reparse as a fallback.
3. Propagate a specific incomplete result or exception with failed paths through the update service and REST route. Preserve existing successful API responses. Ensure an incomplete batch cannot be reported as completed or silently treated as a no-op.
4. Inspect `backend/watcher/service.py`, including startup catch-up. Ensure a transient failure is retried with bounded backoff or equivalent recovery, even if no new filesystem event arrives. Coalesce duplicate events, cancel pending work at shutdown and report exhausted retries. Broadcast only committed revisions. A successful retry should produce one notification.
5. For a batch spanning two projects, preserve per-project isolation. A failure in one project must not hide another project's successful commit or prevent its notification. Test both project orderings.
6. Add coverage for one failed file in a multi-file project batch, a real deletion, a failure followed by a process restart, and a watcher retry without another edit. Verify the injected failure actually executed. Avoid catch-all exception assertions.

Run from `backend/` with Docker available. Run suites sequentially if they share a fixed container name.

```bash
.venv/bin/python -m pytest tests/test_phase46_regressions.py -k incremental_closure_read_failure -vv
.venv/bin/python -m pytest tests/test_phase46_regressions.py tests/test_differential.py tests/test_incremental_integration.py -v -rs
.venv/bin/ruff check .
.venv/bin/mypy .
```

**Phase 5 entry condition.** Both failure directions must preserve the graph and revision. Retrying unchanged edited bytes must repair the update exactly once and match a clean reference. The prior nine reproductions must remain green. Skipped Neo4j checks do not establish this condition. Record the evidence, commit the fix, then continue.

## Step 3 — Define the impact analysis contract with a hand-reviewed fixture

The user selects a symbol and asks which code could be affected by changing it. Show the dependency path behind every result. Describe static reachability and its limitations. Never predict definite runtime breakage from a graph edge.

Create `backend/tests/fixtures/impact_pkg/` and an independently written expected-results file. Include a call chain, an unrelated branch, a cycle, a diamond with two equally short paths, inheritance, an imported alias, a same-named function in another module, and a test file calling the service. Index a second project with identical relative paths to verify isolation.

Use an explicit example where `controller.handle` calls `service.run`, which calls `repository.fetch`, which calls `database.read`. Have `tests/test_service.py::test_run` call `service.run`. For a CALLS-only query starting at `repository.fetch`, verify these exact outcomes.

| Query | Expected result |
| --- | --- |
| Incoming depth 1 | service.run |
| Incoming depth 2 | service.run, controller.handle and test_run |
| Outgoing depth 1 | database.read |
| Shortest path from handle to read | handle → run → fetch → read |
| Potentially affected tests | test_run with the path through service.run |
| Unrelated branch or second project | No results from either |

Define expected canonical IDs, edge directions and paths by hand. Separate module imports from direct function calls. Specify how class and module selections include owned symbols, how those paths are explained, and how ownership steps affect reported depth. Avoid treating sibling symbols as callers merely because they share a container.

## Step 4 — Implement bounded, project-scoped graph queries and API routes

Reuse the Neo4j client, canonical IDs, FastAPI dependencies and Pydantic response conventions. Put traversal logic in one reusable service. Implement the routes planned in the tracker.

| Route | Purpose |
| --- | --- |
| `GET /graph/impact/{node_id:path}` | Incoming impact and outgoing dependencies with evidence |
| `GET /graph/callers/{node_id:path}` | Incoming CALLS paths |
| `GET /graph/callees/{node_id:path}` | Outgoing CALLS paths |
| `GET /graph/dependency-path?from=...&to=...` | Shortest directed path between two symbols |
| `GET /graph/affected-tests/{node_id:path}` | Reachable tests identified by documented naming conventions |

- Validate project membership for the start, end and every intermediate node. Test slash-containing IDs, missing nodes, mismatched projects and malformed filters.
- Support CALLS, IMPORTS and INHERITS using their stored directions. Verify which other relationships the canonical parser actually emits before exposing them. Exclude structural containment from dependency traversal except for explicit ownership expansion.
- Default impact depth to 3 and cap it at 10. Make caller and callee endpoints direct by default. Validate limits, pagination and allowed relationship types. Bound traversal work as well as response size. Avoid enumerating every possible path on cyclic or dense graphs.
- Return each reachable result once at minimum depth. Exclude the starting node from its own impact. Break ties deterministically using canonical IDs and edge types. Order by depth then ID. Define truncation and empty-result behavior.
- Return project, committed revision, node identity, source location when available, depth and an ordered path of actual directed edges. Keep results and revision consistent during concurrent writes.
- Label affected-test detection as a naming heuristic. Document unresolved dynamic calls and any other analysis limitations.
- Add real Neo4j integration tests for exact path endpoints, cycles, deterministic ordering, equal shortest paths, pagination, depth limits, isolation and changes after a new revision. Test the actual HTTP responses as well as the service.

## Step 5 — Build the explorer experience

Add `frontend/src/components/ImpactPanel.tsx` and a focused Zustand store or equivalent existing store integration. Use the existing API client, theme, node selection, and `focusNode` navigation.

- Provide an Analyze impact action for a selected function, method, class or module. Show direct callers, indirect callers, outgoing dependencies, affected modules and potential tests separately.
- Offer depth and relationship filters, clickable paths, graph highlighting and a clear action. Show why each result is included. Do not imply a source location or dependency is known if it is missing.
- Preserve viewport, unrelated expansions and selection during analysis. Make controls keyboard accessible. Include loading, empty, truncated, unavailable and retry states.
- Discard stale responses after a selection or filter change. Invalidate results on a newer revision of the same project, including after reconnect. An update to another project must not erase valid results.
- Add Vitest coverage and drive the real app in Chromium against disposable Neo4j. Select the repository function, verify the exact depth-1 and depth-2 results, navigate a path, change a caller, observe the revised results, clear analysis and verify the explorer remains usable.

## Step 6 — Verify and hand off

Run the full suite at final HEAD. Check exit codes individually and show failures or skips. Use isolated test paths, ports and container names for scripts that otherwise reuse fixed resources.

```bash
(cd backend && .venv/bin/ruff check . && .venv/bin/mypy . && .venv/bin/python -m pytest -v -rs)
(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)
(cd frontend && npm run test:e2e)
backend/.venv/bin/python scripts/verify_phase4_live.py
git status -sb
git diff --check
git diff --check origin/main...HEAD
```

Update `docs/API.md`, `docs/INDEXING.md`, `docs/IMPACT_ANALYSIS.md`, `CHANGELOG.md`, and the implementation tracker. Include an example impact response and the observed failure and retry behavior. Report exact commands, test counts, skipped checks, commit IDs, remaining limitations, and whether Phase 6 can safely start.

Keep CLI startup retry, automation in CI and PEP 420 support in the backlog unless a demonstrated dependency requires them for this milestone.
