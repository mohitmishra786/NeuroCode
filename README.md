# NeuroCode

NeuroCode maps a local Python repository so you can see what depends on a function before you change it. Explore the graph in a browser or inspect callers, callees and potentially affected tests in VS Code.

- Follow calls, imports and inheritance to the source.
- Compare Git commits, branches or uncommitted changes.
- Keep the graph up to date as you edit files.

Results come from static analysis. Dynamic calls can be missed, and test suggestions use naming conventions.

## Run locally

Use Python 3.11+, Node.js 22.12+ with npm, and Docker Compose. Run these commands from the repository root in a POSIX shell.

### 1. Start Neo4j and the API

```sh
python3 -m venv backend/.venv
. backend/.venv/bin/activate
python -m pip install -r backend/requirements.txt
export NEO4J_PASSWORD=neurocode_password
docker compose -f docker/docker-compose.yml up -d --wait neo4j
export API_ALLOWED_PARSE_PATHS="$PWD/examples/demo_pkg"
python scripts/parse_codebase.py "$API_ALLOWED_PARSE_PATHS" --project demo
python -m uvicorn api.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

To index your own project, replace the demo path with its absolute directory and give it a unique project key. The example password is for local development. Keep the API and database private.

### 2. Open the explorer

In a second terminal, run the following from the repository root.

```sh
cd frontend
npm ci
npm run dev
```

Open [the explorer](http://127.0.0.1:3000), expand a module and select a function to inspect its impact. For editor integration, follow the [VS Code setup guide](docs/VSCODE_EXTENSION.md).

## Documentation

[API](docs/API.md) · [Indexing](docs/INDEXING.md) · [Impact analysis](docs/IMPACT_ANALYSIS.md) · [Git comparison](docs/GIT_COMPARISON.md) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)
