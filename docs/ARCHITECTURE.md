# NeuroCode Architecture

## System Overview

NeuroCode transforms Python codebases into interactive, explorable knowledge graphs with real-time updates and smooth navigation. The visualization uses a hierarchical tree layout with circle nodes that can be incrementally expanded.

```
┌─────────────────────────────────────────────────────────────────┐
│                         Frontend (React)                         │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────────────┐ │
│  │TreeGraph │  │ TreeStore│  │  Search  │  │    WebSocket     │ │
│  │(ReactFlow│  │ (Zustand)│  │  Panel   │  │    Handler       │ │
│  │ + dagre) │  │          │  │          │  │                  │ │
│  └────┬─────┘  └────┬─────┘  └────┬─────┘  └────────┬─────────┘ │
└───────┼─────────────┼─────────────┼─────────────────┼───────────┘
        │             │             │                 │
        └─────────────┴─────────────┴─────────────────┘
                              │
                    REST API + WebSocket
                              │
┌─────────────────────────────┼───────────────────────────────────┐
│                         Backend (FastAPI)                        │
│  ┌──────────┐  ┌──────────┐  │  ┌──────────┐  ┌──────────────┐  │
│  │  Graph   │  │  Search  │  │  │ WebSocket│  │    File      │  │
│  │  Routes  │  │  Routes  │  │  │  Handler │  │   Watcher    │  │
│  └────┬─────┘  └────┬─────┘  │  └────┬─────┘  └──────┬───────┘  │
└───────┼─────────────┼────────┼───────┼───────────────┼──────────┘
        │             │        │       │               │
        └─────────────┴────────┴───────┘               │
                      │                                │
┌─────────────────────┼────────────────────────────────┼──────────┐
│                     │      Core Services             │          │
│  ┌──────────────────┴──────────┐  ┌──────────────────┴───────┐  │
│  │         Neo4j Client        │  │    ProjectParser         │  │
│  │   (Graph + Package Nodes)   │  │  (Packages + Modules)    │  │
│  └──────────────┬──────────────┘  └──────────────────────────┘  │
└─────────────────┼───────────────────────────────────────────────┘
                  │
         ┌────────┴────────┐
         │     Neo4j       │
         │    Database     │
         └─────────────────┘
```

---

## Frontend Architecture

```mermaid
flowchart TD
    subgraph Components
        App[App.tsx]
        TreeGraph[TreeGraph]
        CircleNode[CircleNode]
        TypedEdge[TypedEdge]
        SearchBar[SearchBar]
        Breadcrumbs[Breadcrumbs]
        NodeInfoPanel[NodeInfoPanel]
    end
    
    subgraph State
        TreeStore[treeStore]
        ThemeStore[themeStore]
        Cache[IndexedDB Cache]
    end
    
    subgraph Layout
        Dagre[dagre Layout]
        ReactFlow[ReactFlow]
    end
    
    App --> TreeGraph
    App --> SearchBar
    App --> Breadcrumbs
    App --> NodeInfoPanel
    
    TreeGraph --> CircleNode
    TreeGraph --> TypedEdge
    TreeGraph --> Dagre
    TreeGraph --> ReactFlow
    
    TreeGraph --> TreeStore
    SearchBar --> TreeStore
    Breadcrumbs --> TreeStore
    NodeInfoPanel --> TreeStore
    
    TreeStore --> Cache
```

### Node Types

The visualization represents Python code elements as colored circle nodes:

| Node Type | Color | Icon | Description |
|-----------|-------|------|-------------|
| Package | Indigo (#6366f1) | P | Directory with `__init__.py` |
| Module | Purple (#8b5cf6) | M | Python file |
| Class | Emerald (#10b981) | C | Class definition |
| Function | Amber (#f59e0b) | F | Function or method |
| Variable | Pink (#ec4899) | V | Module/class variable |

### Edge Types

Relationships between nodes are shown as directed edges:

| Edge Type | Style | Color | Description |
|-----------|-------|-------|-------------|
| CONTAINS | Solid | Gray | Hierarchy (package→module→class→function) |
| CALLS | Dashed + Animated | Amber | Function calls |
| IMPORTS | Dotted | Indigo | Import relationships |
| INHERITS | Thick solid | Emerald | Class inheritance |

---

## Data Flow

### Initial Load
1. User opens application
2. Frontend requests root nodes via `GET /graph/root`
3. Backend queries Neo4j for top-level packages and orphan modules
4. Frontend renders nodes with ReactFlow + dagre layout
5. IndexedDB caches the results

### Node Expansion (Lazy Loading)
1. User double-clicks a node with children
2. TreeStore checks IndexedDB cache first
3. If cache miss, requests children via `GET /graph/expand/{id}`
4. Backend returns children + outgoing relationships
5. Dagre recalculates layout for new nodes
6. Frontend animates new nodes into view
7. Results cached in IndexedDB

### File Change (Real-time Updates)
1. File watcher (resumed for every indexed project at startup, started on
   new ingestion) detects a change
2. Debouncer accumulates events (500ms default) with per-path deduplication
3. The debounced batch flows through the same incremental pipeline as
   `POST /graph/update` (persisted baseline, importer closure, one
   transaction including the revision bump)
4. Only after the commit succeeds, a `graph_updated` message is
   broadcast over WebSocket with the revision and affected module IDs
5. The frontend drops IndexedDB entries for the affected modules,
   re-expands only those branches, and preserves selection, viewport,
   zoom, search and breadcrumbs; no full graph reset occurs
6. On reconnect, the server reports current project revisions; a client
   that missed updates refreshes while preserving the same view state

---

## Backend Components

### Parser Layer (Canonical Pipeline)

All ingestion paths (CLI, REST API, deep parser, incremental indexing,
streaming parser) use **ProjectParser**, the single canonical pipeline:

1. **File discovery** — sorted Python files under the project root, with
   ignore rules and symlink safety
2. **Package discovery** — directories containing `__init__.py`
3. **Source parsing** — pure per-file Tree-sitter parsing into `ModuleInfo`
   (no shared state, safe to parallelize)
4. **Symbol registration** — project-wide symbol table + import registry
   with canonical IDs (`relative/path.py::Class::method`)
5. **Linking** — import resolution, call resolution (imports, `self`/`cls`,
   closure scope), inheritance, CONTAINS/DEFINES edges
6. **Graph validation** — no relationship may reference a dangling endpoint

Resolution rules: bare names never match other modules' symbols; wildcard
imports create no speculative symbol edges; unresolved calls and imports
are tracked with locations instead of creating edges. `TreeSitterParser`
and `RelationshipExtractor` remain as low-level utilities but are no longer
used for graph ingestion.

### Node Hierarchy
```
Package
  ├── Package (sub-package)
  │   ├── Module
  │   │   ├── Class
  │   │   │   ├── Method (Function)
  │   │   │   ├── Nested Class
  │   │   │   └── Variable
  │   │   ├── Function (may contain nested functions)
  │   │   └── Variable
  │   └── ...
  └── Module (an __init__.py is a child module of its package)
      └── ...
```

### Graph Engine
- **Neo4jClient**: Async client with connection pooling
  - `create_package()`: Creates Package nodes
  - `get_children_paginated()`: Paginated child retrieval
  - `get_nodes_at_depth()`: Depth-limited queries
  - `expand_node()`: Returns children + outgoing edges
- **GraphSchema**: Node/relationship definitions (now includes Package)
- **QueryLibrary**: Optimized Cypher queries

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/graph/root` | GET | Get root packages/modules |
| `/graph/expand/{id}` | GET | Expand node with children |
| `/graph/node/{id}/children/paginated` | GET | Paginated children |
| `/search` | GET | Full-text search |
| `/ws` | WebSocket | Real-time updates |

---

## State Management

### TreeStore (Zustand)

```typescript
interface TreeState {
    nodes: Node[];           // ReactFlow nodes
    edges: Edge[];           // ReactFlow edges
    nodeCache: Map<string, TreeNode>;  // Fetched nodes
    expandedIds: Set<string>;          // Expanded node IDs
    selectedNodeId: string | null;
    breadcrumbPath: TreeNode[];
    isLoading: boolean;
    isExpanding: Set<string>;  // Currently expanding
}
```

### Actions
- `loadRootNodes()`: Fetch and display root packages
- `expandNode(id)`: Lazy-load children
- `collapseNode(id)`: Remove children from view
- `selectNode(id)`: Update selection and breadcrumbs
- `focusNode(id)`: Navigate to node, expanding path

---

## Performance Targets

| Metric | Target | Implementation |
|--------|--------|----------------|
| Initial load | < 2s | Load only root packages |
| Node expansion | < 50ms | Single API call + cached layout |
| Full parse 1000 files | < 30s | Tree-sitter + 4-pass parser |
| Render 1000+ nodes | 60 FPS | ReactFlow virtualization |
| Max codebase | 100k files | Lazy loading + pagination |
| Search results | < 200ms | Neo4j full-text index |

---

## CLI Options

```bash
# Canonical parsing (same engine and IDs as the REST API)
python scripts/parse_codebase.py /path/to/project
python scripts/parse_deep.py /path/to/project   # identical pipeline

# With options
python scripts/parse_codebase.py /path/to/project \
    --clear              # Clear existing data first
    --exclude-tests      # Skip test files
    --project my-key     # Explicit project key for ID scoping
```

Note: `--max-depth` and `--include-variables` were removed; the canonical
pipeline always produces the complete graph so CLI and API results are
identical.

### Node identity

IDs are project-scoped and stable across machines and checkouts:
`project_key::relative/path.py::Class::method`. The project key is the
normalized git origin remote, the root directory name, or an explicit
`--project` / `project` value. A `Project` node in Neo4j records the key,
root path, remote URL, index version and last-indexed timestamp, and
CONTAINS the project's root packages.
