# NeuroCode API Documentation

## Base URL

```text
http://localhost:8000
```

## Authentication

**Development / local-only:** no general authentication required.

- Set `API_KEY` to require a Bearer token on destructive operations (`DELETE /graph/clear`).
- `POST /graph/parse` is restricted to directories listed in `API_ALLOWED_PARSE_PATHS`.
  - When unset, the backend **defaults to the process current working directory** (`os.getcwd()` via settings).
  - Prefer setting an explicit allowlist in any shared/deployed environment.
- Rate limiting keys the **TCP peer address** by default. Set `API_TRUSTED_PROXIES` (IPs/CIDRs) only when behind a known reverse proxy before trusting `X-Forwarded-For`.
- **Do not** expose this API on the public internet without additional auth and network controls.

---

## Health Check

### GET /health
Check system health status.

**Response:**
```json
{
  "status": "healthy",
  "version": "0.1.0",
  "neo4j": "connected"
}
```

---

## Graph Operations

### Project scoping

All node IDs are prefixed with a stable project key:
`project_key::relative/path.py::Class::method`. The key is the normalized
git `origin` remote (`github.com/owner/repo`), the root directory name for
non-git projects, or an explicit value passed as `project` (API) /
`--project` (CLI). Two checkouts of the same repository therefore produce
identical IDs, and unrelated projects sharing a relative path stay
isolated. `INDEX_VERSION` (currently 2) is stored on each Project node.

**Migration:** databases indexed by earlier versions (absolute-path or
unscoped relative IDs) are not deleted automatically. Re-run
`POST /graph/parse` for each project to reindex under scoped IDs, or
`DELETE /graph/clear` first for a clean slate.

**Renames:** renaming a file or moving a symbol changes its ID by design;
the old node disappears on the next incremental update (both paths
supplied) or full reindex. Identity is not tracked across renames in 0.x.

### GET /graph/projects
List all indexed projects.

### GET /graph/root
Get all root-level modules. Add `?project=<key>` to restrict to one project.

**Parameters:**
- `project` (query, optional): project key

### GET /graph/root
Get all root-level modules. Add `?project=<key>` to restrict to one project.

**Parameters:**
- `project` (query, optional): project key

**Response:**
```json
{
  "nodes": [
    {
      "id": "github.com/owner/repo::pkg",
      "name": "pkg",
      "type": "package",
      "qualified_name": "pkg",
      "child_count": 5
    }
  ],
  "total": 10
}
```

### GET /graph/node/{node_id}
Get a single node by ID. Node IDs may contain path separators; use the
`:path` form (or percent-encode the ID).

**Response:**
```json
{
  "id": "uuid",
  "name": "ClassName",
  "type": "class",
  "qualified_name": "module.ClassName",
  "line_number": 42,
  "docstring": "Class description",
  "child_count": 3
}
```

### GET /graph/node/{node_id}/children
Get immediate children of a node.

**Parameters:**
- `node_id` (path): Parent node ID
- `limit` (query, optional): Max results (default: 1000)

**Response:**
```json
{
  "parent_id": "uuid",
  "children": [...],
  "total": 5
}
```

### GET /graph/node/{node_id}/ancestors
Get ancestor path for breadcrumbs.

**Response:**
```json
{
  "node_id": "uuid",
  "ancestors": [
    {"id": "...", "name": "root_module", "type": "module"},
    {"id": "...", "name": "ParentClass", "type": "class"}
  ]
}
```

### GET /graph/node/{node_id}/references
Get nodes that reference or are referenced by this node.

**Response:**
```json
{
  "node_id": "uuid",
  "references": [
    {
      "id": "...",
      "name": "other_function",
      "type": "function",
      "relationship_type": "CALLS",
      "direction": "outgoing"
    }
  ],
  "total": 3
}
```

### POST /graph/parse
Parse a codebase and populate the graph.

Uses the canonical ProjectParser pipeline — the same engine, node IDs and
relationships as the CLI scripts. Node IDs are project-relative POSIX paths
(`pkg/module.py`, `pkg/module.py::Class`, `pkg/module.py::Class::method`),
and Package nodes are created for directories with `__init__.py`.

**Migration note:** graphs indexed by older versions used absolute
filesystem paths as module IDs and contained no Package nodes. Re-run
`POST /graph/parse` (or `DELETE /graph/clear` first) to reindex with
canonical IDs.

**Request Body:**
```json
{
  "path": "/path/to/python/project",
  "recursive": true
}
```

**Response:**
```json
{
  "status": "completed",
  "modules_parsed": 50,
  "relationships_created": 200,
  "errors": []
}
```

### POST /graph/update
Update graph for changed files.

Each path is routed to the indexed project that owns it (resolved from
the database, deepest root wins, so several projects update
independently in any order and after restarts). Changed files are
re-parsed with the canonical parser and re-linked with their importers
and dependencies, so incremental results match a full re-parse exactly;
batches spanning multiple projects are split and applied per project.
Paths outside every indexed project are rejected with 400.

**Request Body:**
```json
{
  "paths": ["/path/to/changed/file.py"]
}
```

**Response:**
```json
{
  "status": "completed",
  "files_updated": 1,
  "nodes_added": 0,
  "nodes_modified": 1,
  "nodes_removed": 0,
  "revision": 2,
  "errors": []
}
```

If any required input in a project batch (a changed file, an unchanged
importer, or an unchanged dependency in the linking closure) fails to read or
parse, that project's batch aborts before any writes so its previous graph,
baselines, and revision remain untouched. The endpoint returns
`status: "incomplete"` with the failing path(s) in `errors` (and when a batch
spans multiple projects, healthy projects still commit independently).

---

## Source excerpts

### GET /graph/source/{node_id:path}

Reads one indexed symbol from the local checkout. The node id is the only
path input. The file is resolved from the indexed project root and the
symbol's project-relative path. Symlinks are resolved and must stay inside
both that root and `API_ALLOWED_PARSE_PATHS`.

The response is not stored in a persistent browser cache
(`Cache-Control: no-store`). The body never includes an absolute path.
Source text is not sent to an external service.

**Query parameters:**

- `context_lines` (int, optional): whole lines to add around the definition, `0..20` (default `0`)
- `expected_revision` (int, optional): client-known project revision. A mismatch is **409** and includes no source text

Lines are 1-indexed. Columns and `start_byte` / `end_byte` are UTF-8 byte
offsets. Ends are exclusive. `selection_start` and `selection_end` are UTF-8
byte offsets into `text`. `definition` is the stored symbol span.
`excerpt` is the returned window, which shrinks toward the definition when
the window would exceed the response limit. Decorators are inside the span.

**Example:** `GET /graph/source/one::spans.py::café?context_lines=0`

```json
{
  "project": "one",
  "node_id": "one::spans.py::café",
  "revision": 1,
  "relative_path": "spans.py",
  "language": "python",
  "content_hash": "<sha256 of the file bytes>",
  "definition": {
    "start_line": 3,
    "start_column": 0,
    "end_line": 9,
    "end_column": 18,
    "start_byte": 31,
    "end_byte": 130
  },
  "excerpt": {
    "start_line": 3,
    "start_column": 0,
    "end_line": 9,
    "end_column": 18,
    "start_byte": 31,
    "end_byte": 130
  },
  "text": "@wrap\r\ndef café(\r\n\tname: str\r\n) -> str:\r\n    def inner():\r\n        return NAME\r\n    return inner()",
  "selection_start": 0,
  "selection_end": 99
}
```

| Status | `error.code` | When |
|---|---|---|
| 404 | `not_found` | Symbol is not in the index |
| 404 | `unavailable` | Indexed file was moved or deleted |
| 403 | `outside_root` | Resolved path leaves the project or the allowed roots |
| 403 | `permission_denied` | File is not readable |
| 409 | `revision_conflict` | `expected_revision` does not match, or the revision moved during the read. `retryable` is true and `revision` is current |
| 409 | `stale_source` | On-disk bytes do not match the indexed content hash. `retryable` is true. No excerpt is returned |
| 413 | `too_large` | File or definition exceeds the read limit |
| 422 | `unsupported` | Package, missing range, or bytes that are not UTF-8 |

An older index with no stored range returns **422** `unsupported`. Reindexing
the same bytes fills the range and does not bump the revision. After a real
edit, reindex or `POST /graph/update`, then request the source again.

---

## Impact Analysis

See [IMPACT_ANALYSIS.md](IMPACT_ANALYSIS.md) for static reachability
semantics, ownership expansion, deterministic tie-breaking, and documented
limitations.

Impact, callers, callees, dependency-path, and affected-tests reads compare
the project revision before and after their graph lookups. A response always
pairs `revision` with one committed state. When concurrent writes keep the
revision moving for every bounded attempt, the endpoint returns **409**:

```json
{
  "error": {
    "retryable": true,
    "message": "Project 'impact' changed during each of 5 impact reads; retry the request",
    "project": "impact"
  }
}
```

Missing nodes are **404**. Project mismatches and malformed filters are
**400**. Invalid depths are **422**.

Each `path` edge keeps the direction stored in Neo4j (`source_id` to
`target_id`). `traversal` is `forward` or `reverse`. `reverse` is how an
incoming result walks a real `CONTAINS` or `DEFINES` edge from the owned
symbol back to its container. Clients that join edges by assuming every
next source is the previous target must follow `traversal` instead.

### GET /graph/impact/{node_id:path}
Bounded incoming dependents and outgoing dependencies with edge-path evidence.

**Query Parameters:**
- `max_depth` (int, optional): Traversal depth, `1..10` (default: `3`)
- `relationships` (string, optional): Comma-separated `CALLS`, `IMPORTS`, `INHERITS` (default: all three; `relationship` is accepted as an alias)
- `project` (string, optional): Expected project key (rejects mismatches with `400`)
- `limit` (int, optional): Page size `1..500` (default: `100`)
- `offset` (int, optional): Pagination offset `>= 0` (default: `0`)

**Example Request:**
`GET /graph/impact/impact::repository.py::fetch?max_depth=2&relationships=CALLS`

**Example Response:**
```json
{
  "node": {
    "id": "impact::repository.py::fetch",
    "name": "fetch",
    "type": "function",
    "qualified_name": "repository.fetch",
    "file_path": "repository.py",
    "line_number": 4
  },
  "project": "impact",
  "revision": 1,
  "max_depth": 2,
  "relationships": ["CALLS"],
  "semantics": "static_reachability",
  "disclaimer": "Static reachability over confirmed CALLS, IMPORTS, and INHERITS edges; indicates code that could be affected and never predicts definite runtime breakage.",
  "incoming": [
    {
      "id": "impact::service.py::run",
      "name": "run",
      "type": "function",
      "qualified_name": "service.run",
      "file_path": "service.py",
      "line_number": 4,
      "depth": 1,
      "relationship_types": ["CALLS"],
      "path": [
        {
          "source_id": "impact::service.py::run",
          "target_id": "impact::repository.py::fetch",
          "relationship_type": "CALLS",
          "traversal": "forward"
        }
      ],
      "via_owned_symbol": null,
      "reason": "Calls repository.fetch (depth 1)",
      "confidence": "confirmed"
    },
    {
      "id": "impact::controller.py::handle",
      "name": "handle",
      "type": "function",
      "qualified_name": "controller.handle",
      "file_path": "controller.py",
      "line_number": 4,
      "depth": 2,
      "relationship_types": ["CALLS"],
      "path": [
        {
          "source_id": "impact::controller.py::handle",
          "target_id": "impact::service.py::run",
          "relationship_type": "CALLS",
          "traversal": "forward"
        },
        {
          "source_id": "impact::service.py::run",
          "target_id": "impact::repository.py::fetch",
          "relationship_type": "CALLS",
          "traversal": "forward"
        }
      ],
      "via_owned_symbol": null,
      "reason": "Transitively depends on repository.fetch via CALLS -> CALLS (depth 2)",
      "confidence": "confirmed"
    }
  ],
  "outgoing": [
    {
      "id": "impact::database.py::read",
      "name": "read",
      "type": "function",
      "qualified_name": "database.read",
      "file_path": "database.py",
      "line_number": 1,
      "depth": 1,
      "relationship_types": ["CALLS"],
      "path": [
        {
          "source_id": "impact::repository.py::fetch",
          "target_id": "impact::database.py::read",
          "relationship_type": "CALLS",
          "traversal": "forward"
        }
      ],
      "via_owned_symbol": null,
      "reason": "Called by repository.fetch (depth 1)",
      "confidence": "confirmed"
    }
  ],
  "affected_modules": [
    {
      "id": "impact::service.py",
      "name": "service",
      "file_path": "service.py",
      "min_depth": 1,
      "impacted_count": 1,
      "relationship_types": ["CALLS"],
      "reason": "Contains or represents 1 reachable dependent(s) (min depth 1)"
    }
  ],
  "affected_tests": [
    {
      "id": "impact::tests/test_service.py::test_run",
      "name": "test_run",
      "type": "function",
      "qualified_name": "tests.test_service.test_run",
      "file_path": "tests/test_service.py",
      "line_number": 4,
      "depth": 2,
      "relationship_types": ["CALLS"],
      "path": [
        {
          "source_id": "impact::tests/test_service.py::test_run",
          "target_id": "impact::service.py::run",
          "relationship_type": "CALLS",
          "traversal": "forward"
        },
        {
          "source_id": "impact::service.py::run",
          "target_id": "impact::repository.py::fetch",
          "relationship_type": "CALLS",
          "traversal": "forward"
        }
      ],
      "via_owned_symbol": null,
      "reason": "Transitively depends on repository.fetch via CALLS -> CALLS (depth 2)",
      "confidence": "confirmed"
    }
  ],
  "total_incoming": 3,
  "total_outgoing": 1,
  "has_more_incoming": false,
  "has_more_outgoing": false,
  "limit": 100,
  "offset": 0,
  "truncated": false,
  "summary": {
    "direct_incoming": 1,
    "indirect_incoming": 2,
    "outgoing": 1,
    "affected_modules": 3,
    "affected_tests": 1
  },
  "limitations": [
    "Unresolved dynamic calls (getattr, reflection, monkey-patching, dynamic dispatch) are not included."
  ]
}
```

### GET /graph/callers/{node_id:path}
Incoming `CALLS` paths (direct callers by default: `max_depth=1`, max `10`, paginated via `limit`/`offset`).

### GET /graph/callees/{node_id:path}
Outgoing `CALLS` paths (direct callees by default: `max_depth=1`, max `10`, paginated via `limit`/`offset`).

### GET /graph/dependency-path
Shortest deterministic directed path between two symbols in the same project.

**Query Parameters:**
- `from` (string, required): Source canonical node ID
- `to` (string, required): Target canonical node ID
- `max_depth` (int, optional): `1..10` (default: `10`)
- `relationships` (string, optional): Comma-separated `CALLS`, `IMPORTS`, `INHERITS`
- `project` (string, optional): Expected project key

Returns `found: false` and empty `path`/`nodes` when unreachable within `max_depth`; returns `400` across distinct projects or malformed filters, and `404` when either endpoint is missing.

### GET /graph/affected-tests/{node_id:path}
Reachable tests identified by Python naming heuristics (`detection_method: "naming_heuristic"`), supporting `max_depth` (default `3`, cap `10`), `relationships`, `project`, `limit`, and `offset`.

### DELETE /graph/clear
Clear all data from the graph.

---

## Search

### GET /search
Full-text search across nodes.

**Parameters:**
- `q` (query, required): Search query
- `limit` (query, optional): Max results (default: 50)
- `type_filter` (query, optional): Filter by type
- `project` (query, optional): Restrict results to one project key

**Response:**
```json
{
  "query": "search_term",
  "results": [
    {
      "id": "uuid",
      "name": "matching_name",
      "type": "function",
      "score": 0.95
    }
  ],
  "total": 5
}
```

### GET /search/suggest
Get autocomplete suggestions.

**Parameters:**
- `q` (query, required): Partial query
- `limit` (query, optional): Max suggestions (default: 10)

---

## WebSocket

### WS /ws
Real-time updates connection.

**Client Messages:**
```json
{"type": "heartbeat"}
```

**Server Messages:**
```json
{"type": "connected", "projects": [{"id": "github.com/owner/repo", "name": "repo", "revision": 6}]}
{"type": "graph_updated", "project": "github.com/owner/repo", "added_count": 1, "modified_count": 0, "removed_count": 0, "affected_modules": ["github.com/owner/repo::pkg/mod.py"], "revision": 7}
```

Revisions are tracked per project: reconnecting clients compare each
project's server revision with the last one they handled (newer
`graph_updated` revisions for the same project are applied; duplicates
and out-of-order deliveries are ignored), and a higher server revision
means missed events, triggering a refresh that preserves the view state.
