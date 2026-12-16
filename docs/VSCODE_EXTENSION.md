# NeuroCode VS Code Extension Guide

The local VS Code extension (`extensions/vscode/`) answers:

> *"If I change the Python function under my cursor, what depends on it and which tests should I inspect?"*

It connects directly to your self-hosted NeuroCode FastAPI server over HTTP and WebSocket using only local workspace metadata—no source code, repository remotes, credentials, or telemetry leave your machine.

## Installation

### Option A: Install from Local VSIX

Build the VSIX package locally (not committed to Git):

```bash
cd extensions/vscode
npm ci
npm run package
# Outputs: extensions/vscode/artifacts/neurocode-local-0.1.0.vsix
```

Install into VS Code (or an isolated profile):

```bash
code --install-extension extensions/vscode/artifacts/neurocode-local-0.1.0.vsix
```

### Option B: Run in Extension Development Host

```bash
cd extensions/vscode
npm ci
npm run build
```

Open `extensions/vscode/` in VS Code and press `F5` (`Run NeuroCode Extension` from `.vscode/launch.json`), or run the automated real-host suite against disposable services (`npm run test:host`).

## Backend & Workspace Setup

1. Ensure Neo4j (`5.26-community`) and the NeuroCode FastAPI backend are running (default `http://127.0.0.1:8000`).
2. Index your Python repository (for example, `python scripts/parse_codebase.py /path/to/repo --project my-repo` or `POST /graph/parse`).
3. Open your Python repository in a **trusted** VS Code workspace (multi-root windows and nested projects are supported).

## Configuration Settings

| Setting | Default | Description |
|---|---|---|
| `neurocode.apiBaseUrl` | `http://127.0.0.1:8000` | Base URL (`http://` or `https://`) of your local NeuroCode API server. |
| `neurocode.requestTimeoutMs` | `5000` | Per-request HTTP timeout in milliseconds. |
| `neurocode.defaultDepth` | `3` | Traversal depth (`1–10`) for Analyze Active Python Symbol & Affected Tests. |
| `neurocode.pageSize` | `100` | Page size (`10–500`) for loading additional callers, callees, or tests. |

## Commands, Shortcuts & UI Views

- **Activity Bar → NeuroCode → Change Impact**: Tree View displaying:
  - Target symbol (`qualified_name`, `project`, `revision`, traversal `depth`)
  - Status banners (dirty buffer notice, stale revision warning, partial traversal cap notice)
  - **Direct Callers & Dependents (Depth 1)** (`CALLS`, `IMPORTS`, `INHERITS`)
  - **Indirect Dependents (Depth >= 2)** with expandable dependency path chains preserving stored graph edge direction (`source_id -> target_id`)
  - **Callees & Outgoing Dependencies**
  - **Potentially Affected Tests (Naming Heuristic)** (`test_*.py`, `*_test.py`, or `test_*`/`Test*` inside `tests/`)
  - **Load more…** nodes when `has_more` is `true` (pagination locks to the current revision)
- **Commands** (Command Palette, view toolbar, and Python editor context menu):
  - `NeuroCode: Analyze Active Python Symbol` (`Cmd+Alt+N` on macOS, `Ctrl+Alt+N` elsewhere)
  - `NeuroCode: Show Callers`
  - `NeuroCode: Show Callees`
  - `NeuroCode: Show Potentially Affected Tests`
  - `NeuroCode: Select Indexed Project` (binds per workspace folder; prompts on ambiguity and revalidates if a project relocates or disappears)
  - `NeuroCode: Refresh Analysis`
  - `NeuroCode: Clear Impact Results`

## Reproducible Demo Workflow

1. Index `examples/demo_pkg`:
   ```bash
   backend/.venv/bin/python scripts/parse_codebase.py examples/demo_pkg --project demo
   ```
2. Start the backend (`uvicorn api.main:app --host 127.0.0.1 --port 8000`) and open `examples/demo_pkg` in a trusted VS Code window with the extension installed.
3. Open a Python file (for example `core.py`), place your cursor inside a function, and press `Cmd+Alt+N` (`Ctrl+Alt+N`).
4. Expand an item in **Direct Callers** or **Potentially Affected Tests** to inspect its dependency chain, click **Load more…** on large fan-in symbols to reach callers past page 1, and click any item to verify disk SHA-256 + revision and reveal its exact UTF-16 definition span in the editor.

## Privacy, Trust & Safety Behavior

- Sends only project keys, project-relative POSIX paths, and 0-based UTF-16 cursor coordinates to `neurocode.apiBaseUrl`.
- Never uploads source file contents, Git credentials/remotes, or telemetry.
- Requires VS Code Workspace Trust (`vscode.workspace.isTrusted`) before querying or resolving local folders, and declines non-`file://` virtual/remote editors.
- Never silently saves dirty buffers, auto-starts Neo4j/FastAPI, auto-indexes folders, or executes workspace code; dirty buffers display an explicit notice that results reflect the indexed saved version on disk.
- Navigation checks `expected_revision`, verifies disk SHA-256 matches the indexed hash, ensures paths remain inside the workspace folder, and refuses to jump inside dirty buffers that might have shifted line numbers.

## Supported Environments & Limitations

- Built for VS Code `^1.96.0` (verified on `1.150.0`) on local filesystems (`file://`).
- Inherits NeuroCode's static analysis rules (`ProjectParser`): dynamic `getattr`/callback dispatch, full MRO `self.method()` overrides, PEP 420 namespace packages, and non-Python languages are not modeled; test detection is heuristic (`naming_heuristic`).
