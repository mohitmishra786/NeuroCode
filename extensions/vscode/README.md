# NeuroCode Local Impact (VS Code Extension)

Local Python static change impact analysis directly inside VS Code, backed by your local NeuroCode FastAPI server and Neo4j knowledge graph.

## What It Answers

Place your cursor on a Python function, method, class, or variable and run **NeuroCode: Analyze Active Python Symbol** (`Cmd+Alt+N` on macOS, `Ctrl+Alt+N` on Linux/Windows) to inspect:

- **Direct Callers & Dependents (Depth 1)** (`CALLS`, `IMPORTS`, `INHERITS`)
- **Indirect Dependents (Depth >= 2)** with inspectable stored dependency chains
- **Callees & Outgoing Dependencies**
- **Potentially Affected Tests (Naming Heuristic)** (`test_*.py`, `*_test.py`, or `test_*` / `Test*` inside `tests/`)

## Prerequisites

1. Run Neo4j and the local NeuroCode backend (`uvicorn api.main:app --host 127.0.0.1 --port 8000`) and index your repository via CLI or `POST /graph/parse`.
2. Open the repository folder in a **trusted** VS Code workspace.

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `neurocode.apiBaseUrl` | `http://127.0.0.1:8000` | Local backend HTTP(S) base URL |
| `neurocode.requestTimeoutMs` | `5000` | Per-request timeout in ms |
| `neurocode.defaultDepth` | `3` | Traversal depth for Analyze & Affected Tests |
| `neurocode.pageSize` | `100` | Page size for loading additional callers/tests |

## Commands & Context Menu

All commands appear in the Python editor context menu, the **NeuroCode: Change Impact** view toolbar, and the Command Palette:

- `NeuroCode: Analyze Active Python Symbol` (`Cmd+Alt+N` / `Ctrl+Alt+N`)
- `NeuroCode: Show Callers`
- `NeuroCode: Show Callees`
- `NeuroCode: Show Potentially Affected Tests`
- `NeuroCode: Select Indexed Project`
- `NeuroCode: Refresh Analysis`
- `NeuroCode: Clear Impact Results`

## Privacy & Trust Guarantees

- Sends only project keys, project-relative POSIX paths, and 0-based UTF-16 cursor positions to your configured `neurocode.apiBaseUrl`.
- Never transmits file contents, repository remotes, credentials, or telemetry.
- Never starts background processes, runs indexing automatically, executes workspace code, or silently saves dirty files.
- Enforces Workspace Trust and rejects non-local filesystems (`file://` required).
