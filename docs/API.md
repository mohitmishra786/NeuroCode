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
