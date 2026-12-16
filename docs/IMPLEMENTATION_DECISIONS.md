# NeuroCode Implementation Decisions Log

Chronological record of significant engineering decisions made on
`feat/local-code-intelligence`. Each entry records the decision, its
rationale, and what was rejected.

---

## D-001 — Phase 0: The deep parser is the canonical semantic target

**Decision:** `ProjectParser` (3-pass, project-wide symbol table,
import-qualified resolution) defines the canonical graph semantics. The
`TreeSitterParser` + `RelationshipExtractor` pair is a lower-level
file-parsing utility that must not be used as an independent ingestion
engine.

**Rationale:** Manual verification of every CALLS edge on
`examples/demo_pkg` shows the deep parser emits only statically verifiable
calls (10/10 correct) and leaves dynamic calls unresolved. The API path
emits 1 CALLS, 0 IMPORTS, and 1 heuristic INSTANTIATES edge — it cannot
serve as the correctness baseline.

**Rejected:** Making the API path canonical and "fixing up" the deep
parser. The API path's IDs are absolute paths (unstable across machines),
it discovers no packages, and its resolver ends in a global bare-name
fallback that misattributes same-named symbols.

## D-002 — Phase 0: Preserve the uncommitted branch work as Phase 1 input

**Decision:** The uncommitted edits to
`backend/parser/project_parser.py` (rewritten `_parse_from_import` using
tree-sitter field names, `__init__.py`-aware relative-import resolution,
module-level function qualification, import-rooted dotted-name resolution)
and the `pyproject.toml`/`requirements.txt` additions of
`tree-sitter-typescript`/`tree-sitter-go` are user work in progress. They
are kept uncommitted until Phase 1 adds focused regression tests, then
committed together as the Phase 1 parser-unification work.

**Rationale:** The edits are demonstrably correct on the demo fixture
(they are why deep-parser CALLS went 8 → 10, all verified). Committing
them without regression tests would violate the milestone protocol;
discarding them would destroy correct user work.

**Rejected:** Committing the edits immediately without tests; reverting
them to a pristine main state.

## D-003 — Phase 1: Canonical ID and node-ownership rules

**Decision:** Canonical node IDs are project-relative POSIX paths with
`::` scope chains (`pkg/mod.py::Class::method`). The Package node owns the
package's dotted name; `__init__.py` is a child module of its package, and
imports of a package name target the Package node.

**Rationale:** Two ingestion paths previously produced different
identities for the same file (absolute vs relative). Making the package the
owner of its dotted name removes the `qualified_to_id` collision and keeps
`__init__.py` from becoming an import hub.

**Rejected:** Keeping `__init__.py` as the import target (executes in
Python, but makes the navigational package node unreachable from IMPORTS
edges); escaping `::` inside ID components (no fixture path needs it; the
existing `generate_node_id` escape remains available for future use).

## D-004 — Phase 1: Resolution and non-speculation rules

**Decision:** Bare names resolve closure → module → imports, never other
modules' symbols. Wildcard imports bind nothing. Local definitions shadow
imports (common def-after-import layout). CALLS targets must be
function/method/class kinds. Unresolved calls and imports are tracked with
locations; heuristic INSTANTIATES edges are removed from canonical output.

**Rationale:** The spec forbids speculative relationships and global
bare-name matching. The old `RelationshipExtractor` fallback could
misattribute any same-named symbol; the capitalization heuristic for
INSTANTIATES invented edges.

**Rejected:** MRO-aware self-call resolution and `__all__`-aware wildcard
resolution (deferred; not required for correctness of the fixture set and
both need inheritance/type information that is easy to get wrong).

## D-005 — Phase 1: Incremental updates link through the canonical engine

**Decision:** `ChangeDetector` accepts an injected single-file parse
function; `POST /graph/parse` binds it to the canonical parser for the
indexed root. `POST /graph/update` re-parses changed files canonically and
links the full module set (cached unchanged + re-parsed changed) through
`ProjectParser.ingest`, filtering edges that touch affected modules.

**Rationale:** Incremental and full ingestion now share one engine and one
ID scheme, so their results agree by construction — verified by
`test_incremental_matches_full_parse`. The same `ingest` path is the
restart/recovery hook for Phase 3 persistence.

**Rejected:** Keeping the per-file `RelationshipExtractor` for updates
(would preserve the divergence this phase removes). Deriving the project
root from cached paths (ambiguous with multiple projects; the explicit
session root is honest about the Phase 3 persistence gap).

## D-006 — Phase 2: Project key from the git origin remote

**Decision:** The default project key is the normalized `origin` git
remote URL (`github.com/owner/repo`), with an explicit override and a
directory-name fallback. All node IDs are prefixed
`project_key::`. A `Project` node stores identity metadata and CONTAINS
root packages.

**Rationale:** The git remote is the only identity that is stable across
machines and checkouts without introducing configuration; the directory
fallback keeps non-git directories usable; the explicit override covers
monorepo subdirectories that must be indexed as separate projects.

**Rejected:** Hashing the root path (not stable across machines); a
mandatory explicit name (breaks zero-config UX); making the key optional
in IDs (two projects sharing a relative path would MERGE into one node,
violating isolation).

## D-007 — Phase 3: The indexing baseline lives in Neo4j

**Decision:** Persist the incremental-indexing baseline as node properties
(`Module.content_hash`, symbol `hash` fields, `Project.revision` /
`index_version`) instead of introducing a sidecar store (SQLite, Redis,
files). Incremental updates classify changes against the database,
resolve the project from `Project.root_path` on restart, and link only the
changed files plus their direct importers (importer closure).

**Rationale:** Local-first with zero new infrastructure; CLI and API
ingestion share the baseline by construction; the importer closure bounds
re-parsing to the files whose edges can actually change (cross-file calls
require imports, so direct importers are a sound closure). A single
transaction covers deletes, writes and the revision bump, so interrupted
indexing is exactly a failed transaction.

**Rejected:** Reconstructing full ModuleInfo from graph properties for
relinking (raw reference names are not stored; serialization machinery
for marginal benefit); reparsing the whole project after restart
(needless at 10k files); a separate metadata database (new moving parts,
drift risk).

## D-008 — Phase 3: Revision semantics

**Decision:** `Project.revision` starts at 1 on first full parse
(`ON CREATE SET`), survives re-parses, and increments once per committed
incremental update — inside the same transaction as the graph writes.
Full re-parses do not reset it.

**Rationale:** Monotonic revisions let clients detect missed updates
(Phase 4 reconnect recovery) and make "revision advanced" equivalent to
"the graph changed and committed". Bumping inside the transaction
guarantees a failed update never publishes a revision.

**Rejected:** Resetting revision on full parse (breaks monotonicity for
connected clients); UUID revisions (no ordering).

## D-009 — Phase 4: Watchers broadcast only after commit, clients compare revisions

**Decision:** The watch service runs debounced events through the same
incremental pipeline as `POST /graph/update` and broadcasts
`graph_updated` (revision + affected canonical module IDs) only after the
transaction commits. The WebSocket handshake reports current project
revisions; clients that see a higher server revision after reconnecting
perform a state-preserving refresh instead of trusting event streams.

**Rationale:** Broadcasting before commit would announce graphs that a
failed transaction never wrote; revision comparison gives reconnecting
(or briefly offline) clients a sound catch-up signal without replay logs.
Routing watcher events through the identical update path means there is
exactly one code path that mutates the graph.

**Rejected:** A client-side event replay queue (state complexity for no
extra correctness over revision comparison); starting watchers from an
on-disk config file (the database already records every indexed project);
resetting the client graph on update (destroys the exploration state the
product exists to preserve).

## D-010 — Phase 4.5: Incremental closure includes outgoing dependencies

**Decision:** The incremental linking closure is: changed modules +
their direct importers (incoming) + the direct dependencies of both
(outgoing, from stored IMPORTS edges and the freshly parsed import
statements). Package import targets expand by qualified-name prefix so
`import pkg` and `__init__.py` re-exports participate in resolution.

**Rationale:** The review's reproduction proved that changed modules
could not resolve their own references to unchanged dependencies: the
linker had no registry entries for them and silently dropped every
outgoing edge. Cross-file calls require imports, so direct importers and
direct dependencies are a sound and bounded closure; unrelated modules
are never touched.

**Rejected:** Reparsing the whole project on every edit (needless at
scale); persisting raw reference lists on nodes to relink from graph
properties alone (serialization machinery for marginal benefit — the
closure reads only the few files that can actually change the output
edges).

## D-011 — Phase 4.5: The database routes project ownership; reindex is reconciliation

**Decision:** Updates resolve the owning project per path from the
database (deepest root wins), split mixed batches per project, and never
rely on process-wide session state. Full ingestion is a reconciliation
(`store_project_index`) that deletes obsolete modules (with symbol
subtrees), packages and edges in the same transaction as the new writes,
guarded by on-disk existence, with a conditional revision bump.

**Rationale:** Single-session globals made every previously indexed
project un-updatable, and MERGE-only ingestion accumulated deleted files
forever — both directly reproduced against a real database. The
existence guard means a parse failure can never delete a live module, and
running deletion and creation in one transaction makes interrupted
ingestion exactly a failed transaction. The revision bumps only on real
change so equivalent reindexes do not desync connected clients.

**Rejected:** Tracking "last indexed project" per process (the review's
failing behavior); a separate cleanup job for obsolete entities (drifts
from ingestion); resolving projects by module-ID prefix lookup only
(moved checkouts and nested roots need the stored root paths too).
