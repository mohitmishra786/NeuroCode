# NeuroCode Change Impact Analysis

NeuroCode provides bounded, project-scoped **static reachability** analysis over
the persisted Neo4j knowledge graph so engineers can see which symbols, modules,
and potential tests **could be affected** by modifying a code element.

> **Important:** Impact analysis reports static graph reachability over
> confirmed relationships (`CALLS`, `IMPORTS`, `INHERITS`). It **never** predicts
> definite runtime breakage and does not claim a branch will execute at runtime.

## Supported Relationships and Directions

All traversal queries operate strictly on the canonical edges emitted by
`ProjectParser`:

| Edge Type | Stored Direction | Meaning in Impact Analysis |
|---|---|---|
| `CALLS` | `caller -> callee` | Incoming: callers that depend on the target. Outgoing: callees the target invokes. |
| `IMPORTS` | `importing_module -> target` | Incoming: modules importing the target module, package, or symbol. Outgoing: imported dependencies. |
| `INHERITS` | `subclass -> base_class` | Incoming: subclasses extending the base class. Outgoing: base classes extended by the target. |

Structural containment (`CONTAINS` / `DEFINES`) is **excluded** from general
dependency traversal so sibling symbols are never treated as callers or callees
merely because they share a module or class.

## Module and Class Ownership Expansion

When the selected starting node is a **Module** or a **Class**:

1. **Seed expansion:** Traversal starts from the selected node plus its owned
   descendants reachable via `CONTAINS` / `DEFINES` (`Module -> Class -> Method`,
   `Module -> Function`, `Class -> Variable`, etc.). Expansion follows at most
   `MAX_OWNERSHIP_DEPTH = 6` containment hops. When the frontier at that limit
   still has a structural child that was not seeded, `truncated` is `true` and
   those descendants are omitted. A chain that ends on the sixth hop with no
   further child stays complete (`truncated` remains `false`). A child that
   points back at an existing seed is a cycle, not an omitted descendant.
2. **No mid-traversal containment:** Structural edges are expanded **only** from
   the starting container at depth 0, never from reached nodes later in the
   traversal. Unrelated sibling functions inside a caller or callee module are
   never pulled in.
3. **Depth semantics:** `depth` counts dependency hops (`CALLS`, `IMPORTS`,
   `INHERITS`) from or to the seed set. Structural ownership steps do **not**
   increment `depth`, so direct callers of a class method still appear at
   `depth = 1` when inspecting the owning class or module.
4. **Path explanation:** When an impact path enters or leaves through an owned
   symbol, the returned `path` includes the real `CONTAINS`/`DEFINES` edges
   with their stored endpoints (`container -> symbol`). Each edge has
   `traversal`: `forward` walks source to target, and `reverse` walks target
   to source. Incoming paths walk ownership in reverse so the chain is
   `caller —CALLS→ symbol ←CONTAINS— container` and the symbol appears once.
   Outgoing paths walk ownership forward, then the dependency. The response
   never stores a backwards containment edge. `via_owned_symbol` identifies
   the owned anchor. `depth` still counts only dependency hops.
5. **Start exclusion:** The starting node (and, for container selections, its
   owned seed symbols) is excluded from its own impact results.

## Traversal Bounds, Determinism, and Consistency

- **Depth bounds:** `GET /graph/impact/{node_id}` and
  `GET /graph/affected-tests/{node_id}` default to `max_depth = 3` (max `10`).
  `GET /graph/callers/{node_id}` and `GET /graph/callees/{node_id}` default to
  `max_depth = 1` (direct callers/callees, max `10`).
  `GET /graph/dependency-path` defaults to `max_depth = 10` (max `10`).
- **Cycle-safe bounded BFS:** Traversal runs level-by-level inside Neo4j
  without enumerating exponential paths on cyclic or dense graphs. Each
  reachable node is visited once at its minimum dependency depth and capped at
  `MAX_TRAVERSAL_NODES = 2000` and `MAX_STEP_EDGES = 5000` per step (`truncated`
  is set `true` when hit).
- **Deterministic tie-breaking:** Equal-depth ties (such as diamond call graphs)
  are broken deterministically by direct-vs-owned priority, then lexicographical
  comparison of canonical node IDs and edge types along the path. Results are
  ordered by `(depth, id)`.
- **Project isolation:** Every node ID is prefixed with `project_key::`. Start,
  end, and every intermediate edge are constrained to the same project prefix.
  Cross-project `dependency-path` queries and mismatched `?project=` filters are
  rejected with HTTP `400`.
- **Revision consistency:** Neo4j community read transactions are READ
  COMMITTED, so a single `graph_read()` transaction does not freeze the
  graph for the whole attempt. Each impact read loads the project revision
  before any graph lookup and again after the last lookup, including early
  returns and follow-up node metadata. If the revision changed, the attempt
  is discarded and repeated in a fresh transaction (up to 5 times). A
  successful response pairs one revision with only the graph state observed
  at that revision. It is never relabeled with a newer revision. If every
  attempt races a commit, the API returns HTTP 409 with
  `error.retryable: true` and does not return a mixed result. Deleting or
  replacing a symbol during the read is handled the same way.

## Affected-Test Identification (Naming Heuristic)

`GET /graph/affected-tests/{node_id}` and the `affected_tests` section of
`GET /graph/impact/{node_id}` filter reachable incoming dependents using a
**naming heuristic** (`detection_method: "naming_heuristic"`):

- Test modules whose filename matches `test_*.py` or `*_test.py`
- Test functions/methods whose name starts with `test_` inside a test file or a
  `tests/` / `test/` directory
- Test classes whose name starts with `Test` inside a test file or `tests/` /
  `test/` directory

Helper functions in test utilities (e.g. `tests/helpers.py`) are not labeled as
tests unless reached as transitive callers of a `test_*` function.

## Limitations

1. **Dynamic calls and reflection:** Unresolved dynamic calls (`getattr`,
   callbacks passed through containers, monkey-patching, runtime dispatch) do not
   produce static edges and are excluded.
2. **Inherited `self.method()` resolution:** `ProjectParser` resolves
   `self.method()` against the defining class rather than the full MRO.
3. **Wildcard imports:** `from pkg import *` emits a module-level `IMPORTS` edge
   only; individual re-exported symbols are not guessed.
4. **Namespace packages:** PEP 420 namespace packages without `__init__.py` are
   not modeled.
5. **Heuristic test matching:** Custom test runner patterns outside Python's
   `test_*` / `*_test.py` / `tests/` conventions are not matched.
6. **Source text:** Impact responses name symbols and paths. They do not
   include file text. The explorer loads a bounded excerpt with
   `GET /graph/source/{node_id:path}`. A file that changed since indexing
   returns a stale state instead of highlighting the stored coordinates.
