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
