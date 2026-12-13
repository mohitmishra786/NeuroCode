# NeuroCode engineering review

## Product decision

Keep developing NeuroCode for a specific task. A developer opening an unfamiliar Python project should be able to select a function, trace its callers across packages and jump to the relevant source lines. Local processing and a progressively expanded tree are useful for teams working with private code. The strongest reason to keep using the product would be reliable answers to change impact questions. A misleading graph costs more time than a text search.

## What the demo reveals

I parsed the six Python files under `examples/demo_pkg` using both paths, counting the relationships emitted before database writes.

| Entry point | Modules | CALLS | IMPORTS | INHERITS |
| --- | ---: | ---: | ---: | ---: |
| `ProjectParser.parse_project` used by `scripts/parse_deep.py` | 6 | 8 | 4 | 1 |
| `TreeSitterParser.parse_file` followed by `RelationshipExtractor` used by the API | 6 | 1 | 0 | 1 |

These counts show disagreement. They do not establish which edges are correct. The deep parser also emits two packages and uses root-relative module IDs. The API uses absolute file paths for module IDs. The same file can therefore acquire two identities when switching ingestion paths. The default CLI script `scripts/parse_codebase.py` also uses the file parser.

## Recommended work in order

1. **Make the graph reproducible.** Create a hand-reviewed fixture of expected edge endpoints and source lines for the demo. Add cases for aliases, relative imports, same-named functions and unresolved dynamic calls. Use one project-relative ID scheme scoped to a repository across the CLI, API and incremental parser. Compare sorted node and edge sets across entry points and across two checkout directories. Reindex existing databases when changing ID format.
2. **Make incremental updates survive restart.** The API cache is per process. A project imported by the CLI or before a restart has no in-memory baseline for detecting a deleted file. Persist project roots, file hashes and the last committed revision. Compare the graph after edit, rename, delete and restart with a fresh parse. Preserve the old revision on failed writes.
3. **Connect the watcher to the browser.** The file watcher and WebSocket broadcasting helpers exist separately. Start and stop the watcher with project lifecycle, reuse the update service, then broadcast changed IDs and a revision after commit. Invalidate the corresponding browser cache entries. Test that an expanded branch refreshes without losing the selected node and reconnecting catches missed revisions.
4. **Measure large projects before optimizing.** The Neo4j bulk methods still issue queries per symbol or edge. Incremental updates resolve relationships across cached modules. Record query count, peak memory and p50/p95 duration for initial import, one edit, root expansion and search on 100, 1,000 and 10,000 files. Compare batched UNWIND writes and reverse dependency indexing against the same expected graph. The six-file demo cannot validate the targets in [Benchmarks](BENCHMARKS.md).
5. **Test the product with real onboarding tasks.** Ask five engineers to locate an entry point, identify affected callers and find the owning module in unfamiliar repositories. Compare completion time and wrong answers with their existing editor workflow. Use the results to decide whether to prioritize impact analysis, source navigation or setup improvements. Defer more languages until Python results are dependable.

## Maintenance

Keep dependency-only updates small. The grouped frontend update combines TypeScript, React, jsdom and test runner migrations. Upgrade the Node runtime in CI and Docker together before moving to Vitest 5. Remove the minimatch override when the ESLint dependency chain accepts a patched release. Keep the full backend type and lint checks blocking so coroutine mistakes are caught before merge.
