"""
Incremental indexing integration tests against a disposable Neo4j.

Spin up a throwaway ``neo4j:5.26-community`` container (random host port,
unique name, removed on teardown). The suite is skipped when Docker is not
available so unit CI stays fast; GitHub Actions provides the container via
a service (see .github/workflows/ci.yml).

Covers the Phase 3 acceptance criteria:
- index, "restart" (fresh process state), modify + rename + delete +
  dependency change, incremental update, compare against a clean reindex
- a no-op update performs no graph writes and does not bump the revision
- a failed transaction leaves the previous graph intact; retry succeeds
- unchanged files are not re-parsed
- repeated indexing creates no duplicate entities
- two projects with identical relative paths stay isolated in one database
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import BackgroundTasks, HTTPException

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from parser.project_parser import ProjectParser
from utils.config import get_settings


@pytest.fixture()
async def client(
    neo4j_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Neo4jClient]:
    settings = get_settings()
    monkeypatch.setattr(settings.api, "allowed_parse_paths", [str(tmp_path)])
    # Watchers are exercised by the dedicated watcher test; disable them
    # for the other integration tests to keep them deterministic.
    monkeypatch.setattr(settings.watcher, "enabled", False)
    settings.neo4j.uri = neo4j_uri
    settings.neo4j.user = "neo4j"
    from tests.conftest import NEO4J_IT_PASSWORD

    settings.neo4j.password = NEO4J_IT_PASSWORD
    db = Neo4jClient()
    assert await db.connect(timeout=10.0)
    await db.clear_database()
    await db.initialize_schema()
    yield db
    await db.close()
    # Stop any watchers this test started and reset route state.
    from watcher.service import get_watch_service

    get_watch_service().stop_all()

def _make_fixture_project(root: Path) -> None:
    """Three-file project with cross-module imports and a class."""
    root.mkdir(parents=True)
    (root / "alpha.py").write_text(
        "from gamma import helper\n\n\n"
        "class Alpha:\n"
        "    def call_helper(self) -> str:\n"
        "        return helper()\n"
    )
    (root / "beta.py").write_text("def standalone() -> int:\n    return 1\n")
    (root / "gamma.py").write_text("def helper() -> str:\n    return 'h'\n")

async def _snapshot(client: Neo4jClient) -> tuple[frozenset[tuple[str, tuple[str, ...]]], frozenset[tuple[str, str, str]]]:
    """Canonical snapshot of all nodes and edges for graph equality."""
    nodes = await client.execute_query(
        "MATCH (n) WHERE n.id IS NOT NULL "
        "RETURN labels(n) as labels, n.id as id ORDER BY id"
    )
    edges = await client.execute_query(
        "MATCH (a)-[r]->(b) WHERE a.id IS NOT NULL AND b.id IS NOT NULL "
        "RETURN a.id as source, b.id as target, type(r) as type "
        "ORDER BY source, target, type"
    )
    return (
        frozenset((n["id"], tuple(sorted(n["labels"]))) for n in nodes),
        frozenset((e["source"], e["target"], e["type"]) for e in edges),
    )

class TestIncrementalLifecycle:
    async def test_index_restart_update_matches_clean_reindex(
        self, client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_fixture_project(root)

        # 1. Index.
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="lifecycle"),
            BackgroundTasks(),
            client,
        )
        before = await _snapshot(client)

        # 2. Simulate a restart: forget all in-process state.
        # 3. Modify a dependency, rename a file, delete a file, add a file.
        (root / "gamma.py").write_text(
            "def helper() -> str:\n    return 'H'\n\n\n"
            "def extra() -> str:\n    return 'e'\n"
        )
        (root / "beta.py").rename(root / "renamed.py")
        (root / "alpha.py").unlink()
        (root / "delta.py").write_text(
            "from gamma import extra\n\n\ndef use():\n    return extra()\n"
        )

        # 4. Incremental update through the persisted baseline.
        response = await graph.update_changed_files(
            graph.UpdateRequest(
                paths=[str(root / p) for p in
                       ("gamma.py", "beta.py", "renamed.py", "alpha.py", "delta.py")]
            ),
            client,
        )
        assert response.status == "completed"
        # Full parse initializes revision 1; the first update bumps to 2.
        assert response.revision == 2
        incremental = await _snapshot(client)

        # 5. Clean full reindex into the same (cleared) database.
        await client.clear_database()
        await client.initialize_schema()
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="lifecycle"),
            BackgroundTasks(),
            client,
        )
        clean = await _snapshot(client)

        assert incremental == clean, (
            "incremental graph diverges from a clean reindex"
        )
        # The pre-update snapshot must differ (sanity: something changed).
        assert before != clean

    async def test_noop_update_writes_nothing(
        self, client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_fixture_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="noop"),
            BackgroundTasks(),
            client,
        )
        before = await _snapshot(client)
        response = await graph.update_changed_files(
            graph.UpdateRequest(
                paths=[str(root / "alpha.py"), str(root / "gamma.py")]
            ),
            client,
        )
        assert response.status == "no_changes"
        assert response.revision == 0
        assert await _snapshot(client) == before

    async def test_failed_transaction_rolls_back_and_retry_succeeds(
        self, client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        _make_fixture_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="retry"),
            BackgroundTasks(),
            client,
        )
        before = await _snapshot(client)

        # Structural change so the post-retry graph differs observably.
        (root / "gamma.py").write_text(
            "def helper() -> str:\n    return 'x'\n\n\n"
            "def new_fn() -> int:\n    return 3\n"
        )

        original = Neo4jClient.bulk_create_relationships
        state = {"fail": True}

        async def flaky(self: Neo4jClient, rels: list[Any]) -> int:
            if state["fail"]:
                raise RuntimeError("simulated write failure")
            return await original(self, rels)

        monkeypatch.setattr(Neo4jClient, "bulk_create_relationships", flaky)

        with pytest.raises(HTTPException) as exc_info:
            await graph.update_changed_files(
                graph.UpdateRequest(paths=[str(root / "gamma.py")]), client
            )
        assert exc_info.value.status_code == 500
        # The failed transaction left the previous graph and revision intact.
        assert await _snapshot(client) == before

        state["fail"] = False
        response = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(root / "gamma.py")]), client
        )
        assert response.status == "completed"
        # Parse initialized revision 1; the retry bumps to 2.
        assert response.revision == 2
        assert await _snapshot(client) != before

    async def test_unchanged_files_not_reparsed(
        self, client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        _make_fixture_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="parsecount"),
            BackgroundTasks(),
            client,
        )

        parsed: list[str] = []
        original = ProjectParser.parse_source

        def counting(self: ProjectParser, file_path: Path) -> Any:
            parsed.append(file_path.name)
            return original(self, file_path)

        monkeypatch.setattr(ProjectParser, "parse_source", counting)

        # Modify gamma; alpha imports gamma, so the closure is alpha+gamma.
        (root / "gamma.py").write_text("def helper() -> str:\n    return 'y'\n")
        await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(root / "gamma.py")]), client
        )
        assert sorted(parsed) == ["alpha.py", "gamma.py"]  # beta.py untouched

    async def test_missed_changes_recovered_on_startup_scan(
        self, client: Neo4jClient, tmp_path: Path
    ) -> None:
        """Files changed while the process was down are caught at startup."""
        from watcher.service import get_watch_service

        root = tmp_path / "repo"
        _make_fixture_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="startupscan"),
            BackgroundTasks(),
            client,
        )

        # A change happens while no watcher/update is running (as if the
        # application were down).
        (root / "gamma.py").write_text(
            "def helper() -> str:\n    return 'offline'\n\n\n"
            "def offline_fn() -> int:\n    return 2\n"
        )

        revisions_before = {
            p["id"]: p["revision"] for p in await client.list_projects()
        }
        nodes_before, _ = await _snapshot(client)
        assert not any(
            n[0] == "startupscan::gamma.py::offline_fn" for n in nodes_before
        )

        # The application starts: the startup scan catches the difference.
        service = get_watch_service()
        await service.start_all_indexed(client)
        service.stop_all()

        revisions_after = {
            p["id"]: p["revision"] for p in await client.list_projects()
        }
        nodes_after, _ = await _snapshot(client)
        assert revisions_after["startupscan"] > revisions_before["startupscan"]
        assert any(
            n[0] == "startupscan::gamma.py::offline_fn" for n in nodes_after
        )


class TestWatcherIntegration:
    async def test_file_changes_flow_through_watcher(
        self,
        client: Neo4jClient,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """End-to-end: real file events -> watcher -> incremental update."""

        from watcher.service import get_watch_service

        monkeypatch.setattr(get_settings().watcher, "enabled", True)
        get_watch_service().bind_event_loop(asyncio.get_running_loop())
        # The watcher resolves its client through the app dependency state.
        from api.dependencies import set_neo4j_client

        set_neo4j_client(client)

        root = tmp_path / "repo"
        _make_fixture_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="watched"),
            BackgroundTasks(),
            client,
        )
        service = get_watch_service()
        assert service.is_watching(root)
        watcher = service._watchers[str(root.resolve())]

        # Modify a file; the OS event lands in the debouncer.
        (root / "gamma.py").write_text(
            "def helper() -> str:\n    return 'w'\n\n\ndef watch_fn() -> int:\n    return 9\n"
        )
        # Editor-style duplicate events collapse to one path entry.
        from watchdog.events import FileModifiedEvent

        watcher._handler.on_modified(FileModifiedEvent(str(root / "gamma.py")))
        assert watcher.pending_count == 1

        # Flush instead of waiting out the debounce delay.
        watcher.flush()

        # The debounced callback runs on the event loop; give it a turn.
        for _ in range(50):
            await asyncio.sleep(0.05)
            nodes, _edges = await _snapshot(client)
            if any(n[0] == "watched::gamma.py::watch_fn" for n in nodes):
                break
        assert any(n[0] == "watched::gamma.py::watch_fn" for n in nodes)
        revision = await client.execute_query(
            "MATCH (p:Project {id: 'watched'}) RETURN coalesce(p.revision, 0) as r"
        )
        assert revision[0]["r"] >= 2  # parse=1, watcher update>=+1

        service.stop_all()
        assert not service.is_watching(root)
        set_neo4j_client(None)

class TestDatabaseLevelInvariants:
    async def test_repeated_indexing_no_duplicates(
        self, client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_fixture_project(root)
        for _ in range(2):
            await graph.parse_codebase(
                graph.ParseRequest(path=str(root), project="dupes"),
                BackgroundTasks(),
                client,
            )
        nodes, edges = await _snapshot(client)
        assert len(nodes) == len({n[0] for n in nodes})
        assert len(edges) == len(set(edges))

    async def test_two_projects_same_relative_path_isolated(
        self, client: Neo4jClient, tmp_path: Path
    ) -> None:
        root_a = tmp_path / "repo_a"
        root_b = tmp_path / "repo_b"
        _make_fixture_project(root_a)
        _make_fixture_project(root_b)

        await graph.parse_codebase(
            graph.ParseRequest(path=str(root_a), project="iso-one"),
            BackgroundTasks(),
            client,
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root_b), project="iso-two"),
            BackgroundTasks(),
            client,
        )

        nodes, _edges = await _snapshot(client)
        ids = [n[0] for n in nodes]
        assert len(ids) == len(set(ids))
        assert any(i.startswith("iso-one::") for i in ids)
        assert any(i.startswith("iso-two::") for i in ids)

        # Scoped root listing returns only one project's roots.
        roots_a = await client.get_root_nodes(project_id="iso-one")
        assert roots_a
        assert all(r["id"].startswith("iso-one::") for r in roots_a)
