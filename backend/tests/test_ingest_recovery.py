"""Regression tests for Step 1: private staged ingestion, publication, and recovery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException, WebSocket, WebSocketDisconnect

import api.routes.websocket as ws_routes
import graph_db.ingest as ingest_mod
from api.dependencies import require_neo4j_client
from api.main import app
from api.routes import graph
from graph_db.ingest import store_project_index
from graph_db.neo4j_client import Neo4jClient
from parser.project_parser import ProjectParser
from tests.conftest import NEO4J_IT_PASSWORD
from tests.test_differential import snapshot
from utils.config import get_settings
from watcher.service import WatchService

SOURCE_BODY = b"def f():\n    return 1\n"


@pytest.fixture()
async def ingest_client(
    neo4j_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Neo4jClient]:
    settings = get_settings()
    monkeypatch.setattr(settings.api, "allowed_parse_paths", [str(tmp_path)])
    monkeypatch.setattr(settings.watcher, "enabled", False)
    settings.neo4j.uri = neo4j_uri
    settings.neo4j.user = "neo4j"
    settings.neo4j.password = NEO4J_IT_PASSWORD
    db = Neo4jClient()
    assert await db.connect(timeout=10.0)
    await db.clear_database()
    await db.initialize_schema()
    yield db
    await db.close()
    app.dependency_overrides.pop(require_neo4j_client, None)


def _write_three_modules(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name in ("a.py", "b.py", "c.py"):
        (root / name).write_bytes(SOURCE_BODY)


async def _index(db: Neo4jClient, root: Path, project: str) -> graph.ParseResponse:
    return await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=project),
        BackgroundTasks(),
        db,
    )


async def _fresh_client(neo4j_uri: str) -> Neo4jClient:
    client = Neo4jClient()
    assert await client.connect(timeout=10.0)
    return client


async def test_cancelled_chunked_ingest_stays_private_and_recovers_revision_1(
    ingest_client: Neo4jClient,
    neo4j_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelled chunked index hides incomplete state and recovers to revision 1 on retry."""
    root = tmp_path / "repo"
    _write_three_modules(root)

    monkeypatch.setattr(ingest_mod, "_CHUNKED_MODULE_LIMIT", 1)
    monkeypatch.setattr(ingest_mod, "_INGEST_MODULE_CHUNK", 1)

    orig_bulk_create_nodes = ingest_client.bulk_create_nodes
    calls = 0

    async def cancel_on_second(modules: list[Any]) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError("simulated cancel on chunk 2")
        return await orig_bulk_create_nodes(modules)

    monkeypatch.setattr(ingest_client, "bulk_create_nodes", cancel_on_second)

    with pytest.raises(asyncio.CancelledError):
        await _index(ingest_client, root, "cmp")

    assert [p["id"] for p in await ingest_client.list_projects()] == []
    assert await ingest_client.get_root_nodes("cmp") == []
    assert await ingest_client.get_root_nodes() == []

    # Restore original method and retry indexing the same project.
    monkeypatch.setattr(ingest_client, "bulk_create_nodes", orig_bulk_create_nodes)
    resp = await _index(ingest_client, root, "cmp")
    assert resp.status == "completed"
    assert resp.revision == 1
    assert await ingest_client.get_project_revision("cmp") == 1
    assert [p["id"] for p in await ingest_client.list_projects()] == ["cmp"]
    assert [n["id"] for n in await ingest_client.get_root_nodes("cmp")] == [
        "cmp::a.py",
        "cmp::b.py",
        "cmp::c.py",
    ]

    actual_snap = await snapshot(ingest_client, "cmp")
    assert actual_snap["revision"] == 1

    # Compare against an independent clean single-shot index of the same repo.
    ref_client = await _fresh_client(neo4j_uri)
    try:
        monkeypatch.setattr(ingest_mod, "_CHUNKED_MODULE_LIMIT", 2500)
        parser = ProjectParser(root, project_key="cmp")
        pkgs, mods, rels = parser.parse_project()
        await ref_client.delete_project_data("cmp")
        await store_project_index(ref_client, parser.project, pkgs, mods, rels, root)
        expected_snap = await snapshot(ref_client, "cmp")
        assert actual_snap == expected_snap
    finally:
        await ref_client.close()

    # Re-index cmp cleanly so next real edit advances to revision 2.
    await _index(ingest_client, root, "cmp")
    (root / "a.py").write_bytes(b"def f():\n    return 2\n")
    await graph.apply_file_changes([root / "a.py"], ingest_client)
    assert await ingest_client.get_project_revision("cmp") == 2


async def test_barriers_before_publication_hide_partial_project_across_readers(
    ingest_client: Neo4jClient,
    neo4j_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A healthy project remains visible while an in-flight chunked ingest is completely hidden."""
    healthy_root = tmp_path / "healthy"
    healthy_root.mkdir()
    (healthy_root / "ok.py").write_bytes(b"def ok_func():\n    return 42\n")
    await _index(ingest_client, healthy_root, "healthy")

    cmp_root = tmp_path / "cmp_repo"
    _write_three_modules(cmp_root)
    (cmp_root / "callers.py").write_bytes(b"from a import f\ndef caller():\n    return f()\n")

    monkeypatch.setattr(ingest_mod, "_CHUNKED_MODULE_LIMIT", 1)
    monkeypatch.setattr(ingest_mod, "_INGEST_MODULE_CHUNK", 1)

    entered_pre_publish = asyncio.Event()
    release_publish = asyncio.Event()
    orig_bulk_nodes = ingest_client.bulk_create_nodes
    node_calls = 0

    orig_bulk_rels = ingest_client.bulk_create_relationships

    async def pause_before_publish(rels: list[Any]) -> int:
        res = await orig_bulk_rels(rels)
        entered_pre_publish.set()
        await release_publish.wait()
        return res

    async def passthrough_nodes(mods: list[Any]) -> int:
        nonlocal node_calls
        node_calls += 1
        return await orig_bulk_nodes(mods)

    monkeypatch.setattr(ingest_client, "bulk_create_nodes", passthrough_nodes)
    monkeypatch.setattr(ingest_client, "bulk_create_relationships", pause_before_publish)

    task = asyncio.create_task(_index(ingest_client, cmp_root, "cmp"))
    await asyncio.wait_for(entered_pre_publish.wait(), timeout=10.0)

    reader = await _fresh_client(neo4j_uri)
    app.dependency_overrides[require_neo4j_client] = lambda: reader
    transport = httpx.ASGITransport(app=app)
    try:
        projects = await reader.list_projects()
        assert [(p["id"], p["revision"]) for p in projects] == [("healthy", 1)]
        assert await reader.get_root_nodes("cmp") == []
        assert [n["id"] for n in await reader.get_root_nodes()] == ["healthy::ok.py"]
        assert await reader.search_nodes("f", project_id="cmp") == []
        global_search = await reader.search_nodes("f")
        assert not any(r["id"].startswith("cmp::") or r["id"] == "cmp" for r in global_search)
        assert await reader.get_node_by_id("cmp::a.py") is None
        assert await reader.get_node_children("cmp::a.py") == []
        assert await reader.find_project_for_path(str((cmp_root / "a.py").resolve())) is None

        ws = WatchService()
        await ws.start_all_indexed(reader)
        assert all(
            str(cmp_root.resolve()) not in watched for watched in ws.watched_roots
        )
        ws.stop_all()

        # Verify WebSocket revision snapshot exposes only the healthy project
        sent_ws_messages: list[dict[str, Any]] = []

        class _FakeWebSocket:
            async def accept(self) -> None:
                return None

            async def send_text(self, data: str) -> None:
                sent_ws_messages.append(json.loads(data))

            async def receive_text(self) -> str:
                raise WebSocketDisconnect()

        monkeypatch.setattr(ws_routes, "get_neo4j_client", lambda: reader)
        await ws_routes.websocket_endpoint(cast(WebSocket, _FakeWebSocket()))
        if ws_routes.manager._heartbeat_task is not None:
            ws_routes.manager._heartbeat_task.cancel()
        assert sent_ws_messages[0]["projects"] == [
            {"id": "healthy", "name": "healthy", "revision": 1}
        ]

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            assert (await http.get("/graph/projects")).json()["projects"] == [
                {
                    "id": "healthy",
                    "name": "healthy",
                    "root_path": str(healthy_root.resolve()),
                    "remote_url": None,
                    "index_version": 2,
                    "last_indexed": projects[0]["last_indexed"],
                    "revision": 1,
                    "root_count": 0,
                }
            ]
            assert (await http.get("/graph/impact/cmp::a.py::f")).status_code == 404
            assert (await http.get("/graph/source/cmp::a.py::f")).status_code == 404
            assert (await http.get("/graph/source/healthy::ok.py::ok_func")).status_code == 200
    finally:
        release_publish.set()
        await reader.close()
        app.dependency_overrides.pop(require_neo4j_client, None)

    resp = await task
    assert resp.revision == 1
    assert [(p["id"], p["revision"]) for p in await ingest_client.list_projects()] == [
        ("cmp", 1),
        ("healthy", 1),
    ]


async def test_failure_modes_and_recreated_client_recovery(
    ingest_client: Neo4jClient,
    neo4j_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover rel cancellation, write failure, interrupted cleanup, and dead-process crash recovery."""
    root = tmp_path / "repo"
    _write_three_modules(root)
    (root / "caller.py").write_bytes(b"from a import f\ndef c():\n    return f()\n")

    monkeypatch.setattr(ingest_mod, "_CHUNKED_MODULE_LIMIT", 1)
    monkeypatch.setattr(ingest_mod, "_INGEST_MODULE_CHUNK", 1)
    monkeypatch.setattr(ingest_mod, "_CHUNKED_REL_LIMIT", 1)
    monkeypatch.setattr(ingest_mod, "_INGEST_REL_CHUNK", 1)

    # 1) Cancel during relationship batch
    orig_rels = ingest_client.bulk_create_relationships
    rel_calls = 0

    async def cancel_rels(rels: list[Any]) -> int:
        nonlocal rel_calls
        rel_calls += 1
        if rel_calls == 2:
            raise asyncio.CancelledError("rel cancel")
        return await orig_rels(rels)

    monkeypatch.setattr(ingest_client, "bulk_create_relationships", cancel_rels)
    with pytest.raises(asyncio.CancelledError):
        await _index(ingest_client, root, "cmp")
    assert await ingest_client.list_projects() == []

    # 2) Ordinary write failure + interrupted cleanup leaving persisted staging records
    monkeypatch.setattr(ingest_client, "bulk_create_relationships", orig_rels)
    orig_nodes = ingest_client.bulk_create_nodes
    node_calls = 0

    async def fail_nodes(mods: list[Any]) -> int:
        nonlocal node_calls
        node_calls += 1
        if node_calls == 2:
            raise RuntimeError("neo4j write boom")
        return await orig_nodes(mods)

    monkeypatch.setattr(ingest_client, "bulk_create_nodes", fail_nodes)

    if hasattr(ingest_client, "cleanup_staged_project"):
        async def abort_cleanup(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("cleanup died mid-way")

        monkeypatch.setattr(ingest_client, "cleanup_staged_project", abort_cleanup)
    else:
        async def abort_delete(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("cleanup died mid-way")

        monkeypatch.setattr(ingest_client, "delete_project_data", abort_delete)

    with pytest.raises((RuntimeError, HTTPException)):
        await _index(ingest_client, root, "cmp")

    # Recreate a brand-new client after interrupted cleanup: still hidden!
    recreated = await _fresh_client(neo4j_uri)
    try:
        assert await recreated.list_projects() == []
        assert await recreated.get_root_nodes("cmp") == []
        # Retrying from recreated client succeeds and publishes revision 1.
        resp = await _index(recreated, root, "cmp")
        assert resp.revision == 1
        assert await recreated.get_project_revision("cmp") == 1
    finally:
        await recreated.close()

    # 3) Crash right after last data chunk before publication on a second key "cmp2"
    root2 = tmp_path / "repo2"
    _write_three_modules(root2)
    recreated2 = await _fresh_client(neo4j_uri)
    try:
        async def crash_before_pub(*args: Any, **kwargs: Any) -> Any:
            raise SystemExit(1)

        if hasattr(recreated2, "publish_staged_project"):
            monkeypatch.setattr(recreated2, "publish_staged_project", crash_before_pub)
        else:
            monkeypatch.setattr(recreated2, "set_project_revision", crash_before_pub)
        # Skip cleanup to simulate hard process death (SIGKILL) leaving persisted staging rows
        if hasattr(recreated2, "cleanup_staged_project"):
            async def noop_cleanup(*args: Any, **kwargs: Any) -> None:
                return None

            monkeypatch.setattr(recreated2, "cleanup_staged_project", noop_cleanup)
        else:
            async def noop_delete(*args: Any, **kwargs: Any) -> None:
                return None

            monkeypatch.setattr(recreated2, "delete_project_data", noop_delete)

        with pytest.raises(SystemExit):
            await _index(recreated2, root2, "cmp2")
    finally:
        await recreated2.close()

    fresh_retry = await _fresh_client(neo4j_uri)
    try:
        assert "cmp2" not in {p["id"] for p in await fresh_retry.list_projects()}
        assert await fresh_retry.get_root_nodes("cmp2") == []
        resp2 = await _index(fresh_retry, root2, "cmp2")
        assert resp2.revision == 1
        assert await fresh_retry.get_project_revision("cmp2") == 1
    finally:
        await fresh_retry.close()


async def test_concurrent_writers_cannot_delete_published_project(
    ingest_client: Neo4jClient,
    neo4j_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing/cancelling concurrent writer for key 'cmp' must not delete a winner's result."""
    root = tmp_path / "concurrent"
    _write_three_modules(root)

    monkeypatch.setattr(ingest_mod, "_CHUNKED_MODULE_LIMIT", 1)
    monkeypatch.setattr(ingest_mod, "_INGEST_MODULE_CHUNK", 1)

    parser = ProjectParser(root, project_key="cmp")
    pkgs, mods, rels = parser.parse_project()

    writer1 = await _fresh_client(neo4j_uri)
    writer2 = await _fresh_client(neo4j_uri)
    try:
        paused = asyncio.Event()
        resume = asyncio.Event()
        orig_nodes = writer1.bulk_create_nodes
        calls = 0

        async def pause_then_fail(chunk: list[Any]) -> int:
            nonlocal calls
            calls += 1
            if calls == 2:
                paused.set()
                await resume.wait()
                raise RuntimeError("slow writer failed after takeover")
            return await orig_nodes(chunk)

        monkeypatch.setattr(writer1, "bulk_create_nodes", pause_then_fail)

        t1 = asyncio.create_task(
            store_project_index(writer1, parser.project, pkgs, mods, rels, root)
        )
        await asyncio.wait_for(paused.wait(), timeout=10.0)

        # Second writer completes and publishes cmp at revision 1.
        stats2 = await store_project_index(writer2, parser.project, pkgs, mods, rels, root)
        assert stats2.revision == 1

        # First writer wakes, fails, and attempts cleanup.
        resume.set()
        with pytest.raises(RuntimeError, match="slow writer failed"):
            await t1

        # Winner's published project must still be intact and complete.
        assert await writer2.get_project_revision("cmp") == 1
        assert [p["id"] for p in await writer2.list_projects()] == ["cmp"]
        assert len(await writer2.get_root_nodes("cmp")) == 3
    finally:
        await writer1.close()
        await writer2.close()


async def test_legacy_project_without_published_flag_remains_visible(
    ingest_client: Neo4jClient,
    tmp_path: Path,
) -> None:
    """Legacy Project nodes lacking `published` remain visible while staged ones are hidden."""
    root = tmp_path / "legacy"
    root.mkdir()
    (root / "mod.py").write_bytes(SOURCE_BODY)
    await _index(ingest_client, root, "legacy")

    await ingest_client.execute_query(
        "MATCH (p:Project {id: 'legacy'}) REMOVE p.published, p.staging_token"
    )
    assert [p["id"] for p in await ingest_client.list_projects()] == ["legacy"]
    assert [n["id"] for n in await ingest_client.get_root_nodes("legacy")] == ["legacy::mod.py"]
