# NeuroCode Phase 8 — Correct Git comparison results and measure large repositories

Continue on `feat/local-code-intelligence` in `mohitmishra786/neuro-code`. Reviewed HEAD was `3640fb8`. Complete the two independently reproduced corrections below before measuring performance. Then implement a repeatable benchmark suite, measure the current system, optimize demonstrated bottlenecks and rerun identical workloads. Stop after Phase 8.

A successful handoff answers three questions. How much work does indexing a 10,000-file Python project require? How quickly can a developer see the effect of an edit? Can the graph and Git comparison still be trusted at that scale?

## Working agreement

- Read `AGENTS.md`, `docs/IMPLEMENTATION_PROGRESS.md`, `docs/INDEXING.md`, `docs/IMPACT_ANALYSIS.md`, `docs/GIT_COMPARISON.md` and `docs/API.md`. Inspect status, recent history and diffs. Check for intervening fixes. Keep all existing edits and untracked prompts intact. Stage your files explicitly.
- Work one step at a time. For each defect first demonstrate a failing permanent regression, explain the evidence, make a focused fix, rerun targeted checks and commit locally. Keep performance measurements separate from correctness fixes. Continue through final verification. No push, PR, merge, deployment or later roadmap features.
- Use generated projects, temporary Git histories and disposable Neo4j only. Never clear the user's configured database. Allocate isolated ports, directories and container names. Record ownership and clean up only resources created by the run, including on failure. Keep generated repositories, databases, profiles and large raw logs out of Git.
- Preserve canonical parsing, project isolation, exact source ranges, failure atomicity, revision consistency, watcher recovery, Git immutability and frontend state. Do not raise limits, skip cases, relax assertions or suppress errors to improve numbers.

## Step 1 — Fix silent impact undercounting in Git comparisons

Reproduced with real Git commits and the project's snapshot parser and comparison service. Reuse the temporary project lookup helpers in `backend/tests/test_git_compare.py`. The project key was `cmp`. No external reproduction script is needed.

1. In a temporary Git repository commit only `test_core.py`. Generate its complete contents as follows, first with value 1 and then with value 2 in a second commit. Use local test author configuration.

   ```python
   def contents(value: int) -> str:
       return f"def core():\n    return {value}\n" + "".join(
           f"def test_{j:03}():\n    return core()\n" for j in range(125)
       )
   ```

2. Use `read_two_snapshots` in commits mode with the two full SHAs. Call `compare_snapshots` with default depth. On each side the subject `cmp::test_core.py::core` has total_incoming 125, but incoming and affected_tests each contain 100. All four summary counts for impacted nodes and affected tests equal 100. Both subject and global truncated flags are false. The expected four counts are 125.
3. Trace `ImpactAnalysisService.analyze_impact` in `backend/graph_db/impact_service.py` and the impact loop in `backend/graph_db/git_compare.py`. The default 100-item response page is used to populate distinct-ID sets. Outer pagination in `git_service.py` pages whole subjects and cannot retrieve missing evidence within a subject.
4. Separate bounded traversal from presentation pagination. Aggregate the full distinct incoming and affected-test IDs per side before slicing. Do not sum overlapping subjects or repeatedly traverse for each page. Preserve Phase 5 public defaults. Make all retained evidence accessible through bounded pages or an explicit continuation design, including outgoing evidence. Surface real traversal truncation separately from more pages. If a hard cap prevents an exact total, label the result as partial in the API and UI.
5. Test 99, 100, 101, 125 and more than 500 callers, overlap between two changed symbols, high outgoing degree, empty results and a real traversal cap. Verify stable order, exact unions, disjoint pages, correct side labels and access to the last caller. Test API pages with a small limit and the React view with more than one page. Verify source navigation for a caller beyond position 100. Keep the existing bounded snapshot and response guarantees.

## Step 2 — Distinguish removed unresolved references from resolved ones

Second independent reproduction using the same two-commit setup and filename. Commit `b"def f():\n    return missing()\n"` then `b"def f():\n    return 0\n"`, using actual newlines in the file. Neither commit defines `missing`. The comparison reported one `newly_resolved` call at line 2, with zero edges added. The reference disappeared. No resolution occurred.

- Inspect `norm_unres` and the set differences in `git_compare.py`. A reference leaving the unresolved set alone cannot prove it resolved. Likewise a newly introduced unknown call need not have lost a prior resolution.
- Require corresponding evidence in the opposite snapshot before asserting a resolution transition. Match kind, owning scope, reference and binding with confirmed move mappings. Handle aliases, repeated references and line shifts. Use neutral added/removed unresolved categories when evidence is absent or ambiguous. Keep the original side and path for removed evidence.
- Cover the reproduction and reverse direction, removal of the containing function, a real resolution when a definition appears, its inverse, renamed files, import aliases and an unrelated call in the same scope. Assert exact categories, counters and locations. Propagate the contract through API models, TS validation, filters, labels, tests and documentation. Verify a deleted reference is never displayed as fixed.
- Rerun Git, impact and source tests. Record the corrected commit as the baseline for performance work. Do not benchmark the incorrect first-page behavior as equivalent work.

## Step 3 — Build a deterministic workload generator

Inspect `scripts/benchmark.py` first. Its sample parse loop takes only 100 files and swallows exceptions. Preserve useful small-project commands, label sampled measurements accurately and make failed or incomplete runs visible. Add a scalable CLI and tests using repository conventions.

- Generate exact Python file counts including initializers. Provide a fast smoke case, 1,000 and 10,000 files. Use a fixed seed, stable relative paths, explicit project key and a versioned manifest. Record bytes, lines, node and edge counts by type, expected unresolved references, workload parameters and a reproducible content digest independent of the temporary root.
- Include nested packages, imports and aliases, classes, inheritance, tests, independent branches, cycles, diamonds, high fan-in and fan-out, and two projects with matching relative paths. Choose named probes with hand-derived expected answers. Calculate workload expectations from generation rules independently of production parsing. Verify identical seeds on different paths.
- Generate an edit plan for a comment, leaf body, shared dependency, added previously missing module, deleted file, rename, package initializer change, burst of edits and edits while offline. Include a controlled failure and retry. Generate Git history for small, broad and high-degree changes. Keep fixture creation outside timed operations.
- Provide reproducible commands for setup, smoke, full run, comparison of two result files and cleanup. Fail safely on occupied destinations. Add fast deterministic tests for generator counts, digests, timing aggregation, incomplete runs and result comparison.

## Step 4 — Measure before optimizing

Run the corrected baseline first. Start small and progress to 10,000 files. Use the same machine, settings, seed and workload for the final run. Keep the benchmark driver identical across revisions. If the driver needs a change, rerun the baseline with it. Use an isolated checkout or exported tree if necessary. Never switch or reset the user's working tree.

| Workload | Evidence to record |
|---|---|
| Discovery, read/hash, canonical parse and linking | Actual files and bytes processed, nodes and relationships, wall time, throughput, peak memory |
| Empty database ingest and unchanged reindex | End-to-end duration, query and write counts, transaction sizes, revisions, exact graph equality |
| Restart with no changes and with offline edits | Separate database readiness, watcher baseline scan, files read and reparsed, time until caught up, retained memory |
| Incremental updates and watcher burst | Changed files, closure size, reads, reparses, writes, latency to commit and WebSocket notification, duplicate events |
| Explorer and source | Root, expansion, search, exact source excerpt, response sizes, cold and warm latency, browser render and selection preservation |
| Impact | Leaf, hub, cycle and diamond at representative depths, calls and paths, query counts, truncation, latency and memory |
| Git comparison | Extraction, parsing, matching, impact, serialization, first and subsequent pages, source lookup, cache retention and eviction |

The current Git snapshot limit is 5,000 files per side, 1 MiB per file and 50 MiB total per side. Verify actual constants. Run eligible comparisons below and at the boundary. Test over-limit refusal separately, including 10,000 files. Do not present a fast refusal as successful comparison throughput. The live index and startup scan still require the 10,000-file run.

- Record commit, dirty state, command, timestamp, seed, hardware, OS, runtime and dependency versions, Neo4j version and resource configuration. Redact personal paths, remote URLs and secrets. Separate tool startup and fixture generation from measured work.
- Save versioned machine-readable samples plus a concise Markdown report. Use monotonic wall time. Separate cold process, fresh database and warm repetitions. State what caches were actually reset. Record raw samples, failures, skips, timeouts and caps. Use repeated runs and medians. Use at least 20 observations for p95 latency and state the estimator. For costly full runs report every observation and avoid percentile claims from tiny samples.
- Measure Python, database and browser memory separately where supported. State units and measurement technique. Avoid treating Python allocations as total RSS. Include event-loop responsiveness while comparisons run and memory after repeated comparisons, eviction and cleanup. Profile separately from uninstrumented timings.
- Validate results outside the timed interval. Compare incremental state with a clean reference in a separate disposable database, including ownership, edges, hashes, ranges, duplicates and dangling records. Assert monotone revisions separately. Verify no-op and failure paths preserve state. Keep long edit sequences intact until the reference comparison. Check graph correctness before counting a sample as successful.
- Set explicit time and memory stop conditions before large runs. On resource exhaustion preserve diagnostics, identify the failing stage, reduce the case to investigate and retry after addressing it. State the largest verified scale and any blocked workloads. Never extrapolate missing results.

## Step 5 — Optimize measured bottlenecks

Rank observed costs by developer-visible delay and memory. Profile the dominant paths. Make one evidence-backed optimization at a time. Rerun focused correctness tests and compare the same samples after each change. Keep improvements supported by measurements and document trade-offs.

Investigate these hypotheses only where measurements support them.

- Snapshot frontier methods in `git_compare.py` scan edge sets for each frontier. Compare with once-per-snapshot forward, reverse and ownership adjacency indexes. Preserve tie-breaking, edge direction, cycle handling, traversal budgets and deterministic results.
- Check if concurrent comparison limits cover the expensive parse, diff and impact stages. Measure event-loop delay, cancellation and queued work. Check cache size in bytes as well as entry count. Avoid unbounded concurrency or retained source data.
- Profile startup hashing, repeated discovery, importer closure and Neo4j round trips. Prefer bounded batches and indexed project-scoped lookups where justified. Never rely solely on timestamp or size to skip valid changes. Preserve atomic updates and rollback.
- Inspect browser rendering and payload size before changing store behavior. Preserve selected nodes, expansion, viewport and stale-response handling.

Add stable regression checks based on work counts, bounded allocations or query counts where practical. Avoid hardware-dependent wall-clock assertions in ordinary CI. Define any performance budgets from the measured baseline and explain the rationale. Report regressions as well as gains.

## Step 6 — Verify and hand off

Add a fast smoke command suitable for CI and document the opt-in full benchmark. Run both. Include a Chromium check that the Git UI exposes the full high-degree impact count and correctly labels a removed unresolved reference. Keep all existing browser checks.

Run the following from the repository root, plus the new benchmark commands. Use only disposable services. Record individual exit codes, counts, warnings and skips.

```sh
(cd backend && .venv/bin/ruff check . && .venv/bin/mypy . && .venv/bin/python -m pytest -v -rs)
(cd frontend && npm ci && npm run lint && npm run type-check && npm run test -- --run && npm run build)
(cd frontend && npm run test:e2e)
backend/.venv/bin/python scripts/verify_phase4_live.py
git diff --check
git diff --check origin/main...HEAD
git status -sb
git log --oneline 3640fb8..HEAD
```

At the reviewed commit the independent existing suites passed 259 backend tests, 184 frontend tests and 51 Chromium checks. The two new cases above were outside those suites. Reconcile coverage changes. Run tests for scripts explicitly if backend discovery excludes them.

Update `docs/IMPLEMENTATION_PROGRESS.md`, Git comparison and API docs, changelog and a performance guide. Include a compact sanitized results artifact, reproduction commands, before/after table with sample counts, memory, correctness and limits, and a prioritized list of remaining bottlenecks. Explain every unverified claim or skipped workload. End with local commit IDs and readiness for the next phase. Leave the branch unpushed.
