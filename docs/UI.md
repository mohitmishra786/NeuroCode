# NeuroCode UI & Design Tokens

Desktop-first hierarchical graph explorer (React + ReactFlow). Mobile/touch is **not** a supported primary target in 0.1.x.

## Layout

- Header: logo, search, controls, live WebSocket indicator, theme toggle  
- Breadcrumbs for hierarchy path  
- Main canvas: ReactFlow graph + floating legend  
- Sidebar: selected node details and impact
- Source dialog: local excerpt for the selected symbol. Opening and closing it leaves the analyzed target, expanded branches, search query, and React Flow viewport where they are

## Source panel

View source is on the selected node, each search result, and each impact row. The panel requests `GET /graph/source/{node_id}` with three lines of context. Line numbers come from the excerpt. The highlighted span is the symbol's UTF-8 byte range, including decorators, mapped onto the browser string so `café` and emoji stay aligned.

Code is rendered as text. Copy selection copies that byte slice. Copy relative path and copy symbol reference copy the indexed id and path, not a local absolute path. Open in editor appears only after the user types an absolute checkout root that does not let the relative path escape. The root stays in memory for the session and is not sent to the API.

Escape closes the panel and restores focus. A newer selection cancels the previous request. A response for another symbol is discarded. When the owning project's revision advances, the excerpt is cleared and loaded again. A stale file or revision conflict shows the server message and Refresh source, with no outdated highlight. Another project's revision does not change the open excerpt.

## Node colors (single source of truth)

TypeScript: `frontend/src/constants/nodeColors.ts`  
CSS variables: `frontend/src/App.css` (`--node-*`)

| Type | Hex | CSS var |
|------|-----|---------|
| Package | `#6366f1` | `--node-package` |
| Module | `#8b5cf6` | `--node-module` |
| Class | `#10b981` | `--node-class` |
| Function | `#f59e0b` | `--node-function` |
| Variable | `#ec4899` | `--node-variable` |
| Unknown | `#64748b` | — |

## Edge styles

See `EDGE_STYLES` in `nodeColors.ts` and Architecture docs:

| Edge | Visual |
|------|--------|
| CONTAINS | Solid gray |
| CALLS | Dashed amber |
| IMPORTS | Dotted indigo |
| INHERITS | Thick emerald |

## Tokens (CSS)

Defined under `:root` in `App.css`: background, surface, glass, borders, text levels, accent, spacing (`--space-*`), radii, transitions, shadows.

Default theme is **dark** (`#0a0a0f`). Light mode via `data-theme="light"`.

## Accessibility notes

- Body text targets ≥4.5:1 contrast on surfaces  
- Edge stroke opacity increased for visibility on dark canvas  
- Keyboard navigation for graph is incomplete in 0.1.x (tracked as EDGE issues)  
- Prefer desktop mouse/trackpad for expand (double-click)
