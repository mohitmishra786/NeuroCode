# Benchmarks & Performance Guide

**Last updated:** 2026-12-15

**Machine-readable results artifact:** [phase8_results.json](benchmarks/phase8_results.json)

## 1. Key Scale & Trust Takeaways

- **Indexing a 10,000-file Python project (`3.39 MiB`, `170,141` lines, `59,029` nodes, `105,641` relationships):**
  - Canonical parse + link (`parse_and_link`): median **`2,124.2 ms`** (`4,707.6 files/s`, `137.62 MiB` traced Python peak, `489.5 MiB`–`525.2 MiB` OS RSS; 3 repetitions).
  - Empty Neo4j ingest (`2g` container, default `358.4 MiB` `ON_HEAP` tx limit): **`23.39 s`** across `62` read queries and `188` batched write queries (`15` bounded transactions; `888.8 MiB / 2 GiB` Neo4j container memory). Baseline timed out at 60 s (`TransactionTimedOutClientConfiguration`).
  - Unchanged full reindex: **`5.60 s`** (`5` read queries, `0` write queries) when no files or source ranges are missing.
- **Developer edit latency at 10,000 files:**
  - Single-file edits (`leaf_body`, `shared_dependency`, `delete_file`, `rename_file`, `package_init_change`): **`86.0–168.3 ms`** (`341.7 ms` for `comment_only` cold warmup), down from `1,336–1,623 ms` after Opt 1.
  - End-to-end live watcher burst (`debounce 80 ms` + edit + commit + WebSocket broadcast): **`272.6 ms`** (down from `1,552.3 ms` after Opt 1).
  - Restart no-op scan (`10,000` SHA-256 reads): **`1.999 s`** (`1.766 s` with offline edit catch-up).
  - Bound source excerpt read: warm median **`7.94 ms`** (p95 **`10.43 ms`**, 20 samples).
- **Graph & Git comparison trustworthiness at scale:**
  - Clean reference Neo4j graph comparison after 8 incremental edit scenarios + controlled read failure/retry + watcher burst matched **`True`** across all **`59,028` nodes** and **`115,396` edges** (`monotone_revisions: True`, zero cross-project edges, zero duplicate IDs).
  - High-degree Git comparisons retain all traversal-bounded evidence (up to `MAX_TRAVERSAL_NODES = 2,000`), deduplicate per side before pagination, surface `partial`/`truncated` separately from `has_more_*` pages, distinguish `removed_unresolved`/`added_unresolved` from resolution transitions, accept snapshots up to `5,000` files (`5000_files` in `3.63 s` compare + `903 ms` extract), and deterministically refuse `5,001` (`62.9 ms`, `413 snapshot_too_large`) and `10,000` files (`45.8 ms`, `413 snapshot_too_large`).

## 2. Reproducible Benchmark Commands

All suite runs allocate isolated temp directories, ephemeral loopback Neo4j containers (`neo4j:5.26-community`, `--memory 2g`), and ownership records that clean up only run-owned resources on exit or error. Never run against a user's persistent database.

```bash
# 1. Fast CI-suitable smoke run (120 files; add --skip-neo4j for parser/Git-only CI)
backend/.venv/bin/python scripts/benchmark_suite.py smoke --require-neo4j \
  --out-dir /tmp/neurocode-bench-out --label smoke_120

# 2. Medium run with Git snapshot boundary (1,000 files + 5,000/5,001 boundary & refusal)
backend/.venv/bin/python scripts/benchmark_suite.py run --preset medium --require-neo4j \
  --with-git-boundary --max-stage-seconds 180 \
  --out-dir /tmp/neurocode-bench-out --label medium_1000

# 3. Opt-in full 10,000-file benchmark (all 7 workloads + 10k Git over-limit refusal)
backend/.venv/bin/python scripts/benchmark_suite.py run --preset full --require-neo4j \
  --max-stage-seconds 180 \
  --out-dir /tmp/neurocode-bench-out --label full_10000

# 4. Generate deterministic workload without running suite / compare two result JSONs / clean up
backend/.venv/bin/python scripts/benchmark_suite.py setup --dest /tmp/neurocode-wl --preset smoke --seed 42
backend/.venv/bin/python scripts/benchmark_suite.py compare /tmp/before.json /tmp/after.json
backend/.venv/bin/python scripts/benchmark_suite.py cleanup /path/to/.ownership-<run_id>.json

# 5. Legacy small-project sampled CLI (explicitly labeled sample parse)
backend/.venv/bin/python scripts/benchmark.py examples/demo_pkg --skip-neo4j
```

## 3. Environment & Measurement Protocol

- **Hardware / OS:** `macOS-26.6.2-arm64-arm-64bit`, Apple Silicon `arm64`, 10 CPUs, `16.0 GiB RAM`
- **Runtimes:** Python `3.11.17`, Node `v26.12.0`, Docker `neo4j:5.26-community` (`--memory 2g`, default `358.40 MiB` `dbms.memory.transaction.total.max`)
- **Revisions compared:**
  - Corrected correctness baseline: `1e36d7f` (with fixes `2b93acf`, `96537ab`, `ab137df`, `20f5f7d`, `1e36d7f`)
  - Optimized benchmark head: `557618e` (`694c2dc`, `ed9cc61`, `773504c`, `557618e`), followed by `d81e50c` (`scripts/benchmark.py` strict `mypy` annotations only; CI smoke benchmark re-verified on `d81e50c`)
- **Timing & percentile methodology:** Monotonic `time.perf_counter()` wall time. `parse_and_link` and `impact` report every repetition (`n=3` and `n=5`, medians only—no percentiles from small samples). Warm Explorer/Search/Source checks run `n=20` warm queries after 1 cold run and compute p95 using the **R-7 linear interpolation** estimator (`numpy`/SciPy default). Memory separates Python traced allocations (`tracemalloc`), OS process RSS (`resource.getrusage`), and Neo4j container usage (`docker stats --no-stream`). Fixture generation and reference graph comparisons run strictly outside timed windows.

## 4. Before / After Results (Baseline `1e36d7f` vs Optimized `557618e`)

### A. Smoke (`120` files, seed=42, `33,378` B, `581` nodes, `1,107` edges)

| Workload | Baseline (`1e36d7f`) | Optimized (`557618e`) | Notes |
|---|---|---|---|
| Parse & link (med, `n=3`) | `22.50 ms` | `23.62 ms` | Canonical CST + linkparity `True` |
| Empty Neo4j ingest | `3,646.75 ms` (`1,790` writes) | **`1,557.72 ms`** (**`21` writes**) | `-57.3%` latency, **85x fewer writes** |
| Unchanged reindex | `2,276.22 ms` (`1,690` writes) | **`198.48 ms`** (**`0` writes**) | `-91.3%` latency |
| Restart catch-up (noop / offline) | `49.18 ms` / `309.68 ms` | `88.55 ms` / `478.29 ms` | Small fixed threadpool dispatch overhead |
| Source excerpt (cold / warm med `n=20`) | `56.31 ms` / `6.39 ms` | `113.40 ms` / `8.03 ms` (`p95 10.16 ms`) | Indexed label lookup |
| Hub impact depth 3 (med `n=5`) | `20.03 ms` (`7` queries) | `24.89 ms` (`7` queries) | Tiny graph; Bolt round-trip dominated |
| Clean reference graph equality | `True` | `True` | `rev=12`, watcher burst `210.64 ms` |

### B. Medium (`1,000` files, seed=42, `325,947` B, `5,601` nodes, `10,291` edges) + `5,000`/`5,001` Git Boundary

| Workload | Baseline (`1e36d7f`) | Optimized (`557618e`) | Notes |
|---|---|---|---|
| Parse & link (med, `n=3`) | `202.65 ms` (`4,935 files/s`) | `209 ms` class (`12.93 MiB` traced) | `manifest` exact parity `True` |
| Empty Neo4j ingest | `39,600.58 ms` (`16,894` writes) | **`2,780.22 ms`** (**`26` writes**) | **`-93.0%` (`14.2x` faster)** |
| Unchanged reindex | **FAILED** (60 s tx timeout) | **`613.75 ms`** (**`0` writes**) | Baseline hit `TransactionTimedOutClientConfiguration` |
| Downstream Neo4j stages (restart/explorer/impact/incr) | **Blocked** by reindex failure | **ALL PASSED** (`ref_eq=True`, watcher burst `213.36 ms`) | Unblocked by Opt 1 |
| Git high-degree (`1,000` files) compare | `976.69 ms` (`lag 69.94 ms`) | **`751.75 ms`** (`lag 58.07 ms`) | `-23.0%` |
| Git boundary (`5,000` files) extract + compare | `962.43 ms` + `4,879.81 ms` | `903.02 ms` + **`3,630.23 ms`** | `-25.6%` compare time (`lag 240.4 ms` GIL during dual parse) |
| Git over-limit (`5,001` files) | `413` in `84.41 ms` | `413` in `62.89 ms` | Exact `snapshot_too_large` refusal |
| Git cache RSS delta (18 runs, 16 cap) | `+219.85 MiB` (`230.48 -> 450.33`) | **`+6.97 MiB`** (`149.28 -> 156.25`) | **`-96.8%` RSS growth** (`tracemalloc 283.8 -> 29.5 MiB`) |

### C. Full (`10,000` files, seed=42, `3,385,050` B, `170,141` lines, `59,029` nodes, `105,641` edges)

| Workload | Baseline (`1e36d7f`) | Optimized (`557618e`) | Notes |
|---|---|---|---|
| Parse & link (med, `n=3`) | `2,123.82 ms` (`4,708 files/s`, `137.62 MiB` traced) | `2,124 ms` class (`4,708 files/s`) | Deterministic `ProjectParser` |
| Empty Neo4j ingest (`2g` container) | **FAILED** (60 s tx timeout) | **`23,393.80 ms`** (`188` writes, `15` bounded tx) | `888.8 MiB / 2 GiB` Neo4j |
| Unchanged reindex | **Blocked** | **`5,600.62 ms`** (`5` reads, `0` writes) | `-67.1%` vs Opt 1 (`17.05 s`) via `collect()` |
| Restart catch-up (noop / offline edit) | **Blocked** | **`1,999.04 ms`** / **`1,766.43 ms`** | Content-hash query + off-thread SHA-256 |
| Explorer root / expand / search (warm med `n=20`) | **Blocked** | `8.12 ms` / `23.62 ms` / `4.52 ms` | Search p95 `6.79 ms` |
| Source excerpt (warm med / p95 `n=20`) | **Blocked** | **`7.94 ms`** / **`10.43 ms`** | Down from `47.63 ms` in Opt 1 (`6.0x` faster) |
| Impact hub depth 1 / 3 / 5 (med `n=5`) | **Blocked** | `63.33 ms` / `273.94 ms` / `327.53 ms` | Exact counts (`82` / `103` / `111`, `12` tests) |
| Incremental 1-file edit (`leaf_body` / `shared_dependency`) | **Blocked** (after Opt 1: `1,623 ms` / `1,379 ms`) | **`126.99 ms`** / **`96.88 ms`** | **12.8x–14.2x faster** via `get_module_baselines_by_ids` |
| Incremental live watcher burst + WS broadcast | **Blocked** (after Opt 1: `1,552 ms`) | **`272.60 ms`** (`revision=12`) | **5.7x faster**; **<0.3s** on 10k files |
| Clean reference graph equality | **Blocked** | **`True`** (`59,028` nodes, `115,396` edges) | `1,013 MiB / 2 GiB` Neo4j peak |
| Git comparison (`10,000` files) | `413` in `55.92 ms` | `413` in `45.84 ms` | Correctly refused above `5,000`-file limit |

## 5. Optimizations Implemented & Trade-offs

1. **Label-indexed batched `UNWIND` writes/deletes & bounded fresh ingest (`694c2dc`):**
   - Grouped `Module`/`Class`/`Function`/`Variable`/`Package` writes and edges into `1,000`-row `UNWIND` batches with explicit label `MATCH`es via transaction-scoped label resolution (`_tx_node_labels` + indexed `CALL { ... }` fallback), eliminating $O(E \times N)$ unlabeled scans and skipping `reconcile_module_symbols` on brand-new modules.
   - Added bounded transaction chunking (`>2,500` modules or `>25,000` relationships) for fresh ingests (`old_revision == 0`), holding `Project.revision = 0` until the final commit and deleting partial data on error, plus an unchanged-reindex fast-path guarded by `has_missing_source_ranges()` so legacy range backfill stays intact.
   - *Trade-off:* Bounded chunking applies only to initial empty ingests; partial reindexes exceeding Neo4j's `358.4 MiB` `ON_HEAP` single-transaction limit still require chunking or raising Neo4j JVM heap.
2. **Pre-indexed snapshot adjacency, single-pass CST skip, cache byte cap & concurrency bound (`ed9cc61`):**
   - Indexed forward/reverse dependency adjacency and structural children once per `_ParsedSnapshotGraph`, moved graph matching + `ImpactAnalysisService` off the asyncio loop thread, skipped redundant second CST parsing for byte-identical paths across snapshots, stripped raw file `content` bytes and pruned unreferenced `SnapshotSymbolLocation` entries from cached entries, and enforced `MAX_CACHE_BYTES = 64 MiB` alongside `MAX_CONCURRENT_COMPARES = 2`.
   - *Trade-off:* Bound historical source lookups must read blobs on demand from Git (already fast: `~9–10 ms`). Two parallel `ProjectParser` worker threads on 5,000 files still induce `~240 ms` Python GIL/GC stalls on the monitoring loop.
3. **Label-indexed point lookups, slice baselines, lightweight startup hashes & batched edge lists (`773504c`):**
   - Replaced unlabeled `MATCH (n {id: ...})` in `get_node_by_id` and `get_impact_node` with label-indexed `CALL { ... }` seeks, added `get_module_baselines_by_ids` for `_apply_project_batch`, added `get_module_content_hashes` + `asyncio.to_thread` disk hashing for startup catch-up, dropped redundant `list_module_ids` in `store_project_index`, and switched `list_project_edges` to per-label `collect(...)` (eliminating 115k individual PackStream Bolt frames).
   - *Trade-off:* Assumes project nodes share only the 6 canonical labels (`Project`, `Package`, `Module`, `Class`, `Function`, `Variable`).
4. **Fresh per-layout dagre graph (`557618e`):**
   - Replaced the module-level `dagreGraph` singleton in `TreeGraph.tsx` with a fresh `new dagre.graphlib.Graph()` per layout pass so collapsed/deleted nodes never leak in layout calculations.

## 6. Prioritized Remaining Bottlenecks

1. **Snapshot disk materialization & dual-thread GIL contention during 5,000-file Git comparisons (`~3.63 s`, `240 ms` loop lag):** `SnapshotData.materialized_directory()` writes and unlinks 10,000 temp files across both sides while `ProjectParser` runs in threads competing on Python's GIL. Moving snapshot parsing to a pre-warmed process pool or parsing from in-memory byte maps would eliminate temp-file I/O and cut event-loop GIL stalls below `5 ms`.
2. **Re-parsing full closure + target modules vs cached ASTs during startup no-op scan (`~2.00 s` at 10,000 files):** Sequential `path.read_bytes()` hashing over 10,000 files is I/O-bound on macOS APFS; bounded threadpool stat+hash batching (still verifying full SHA-256) can parallelize disk reads.
3. **Large incremental batch (`>2,500` changed modules on `old_revision > 0`) under default `358.4 MiB` Neo4j heap:** Single-tx rollback handles typical edits (`1–1,000` files), while massive whole-repo rewrites (`>7,500` modified files) exceed stock `512 MiB` Neo4j heap unless heap/off-heap tx memory is configured or staging-prefix swap is implemented.
4. **`get_declaring_importers` linear `Module.declared_imports` scan (`~4.7 ms` at 1k, scaling linearly at 10k):** Indexing declared import strings (or normalizing an import-target property/relationship) would keep newly-added module resolution $O(1)$ at 50k+ files.
