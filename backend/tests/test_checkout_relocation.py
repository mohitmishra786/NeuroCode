"""Regression tests for Step 2: checkout relocation and metadata refresh."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException

import api.dependencies as api_deps
from api.dependencies import require_neo4j_client
from api.main import app
from api.routes import graph
from graph_db.git_service import get_git_comparison_service
from graph_db.ingest import store_project_index
from graph_db.neo4j_client import Neo4jClient
from parser.project_parser import ProjectParser
from tests.conftest import NEO4J_IT_PASSWORD
from utils.config import get_settings
from watcher.service import WatchService, get_watch_service

M_SOURCE = b"def f():\n    return 1\n"


@pytest.fixture()
async def reloc_client(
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
    get_git_comparison_service().clear()
    yield db
    get_watch_service().stop_all()
    get_git_comparison_service().clear()
    await db.close()
    app.dependency_overrides.pop(require_neo4j_client, None)


def _write_pkg_checkout(root: Path, body: bytes = M_SOURCE) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "m.py").write_bytes(body)
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_bytes(b"")
    (pkg / "helper.py").write_bytes(b"def help_fn():\n    return f()\n")


async def _index(db: Neo4jClient, root: Path, project: str) -> graph.ParseResponse:
    return await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=project),
        BackgroundTasks(),
        db,
    )


async def _get_source(db: Neo4jClient, node_id: str) -> httpx.Response:
    app.dependency_overrides[require_neo4j_client] = lambda: db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        return await http.get(
            httpx.URL("http://test").copy_with(path=f"/graph/source/{node_id}")
        )


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


async def test_relocation_refreshes_source_when_contents_identical(
    reloc_client: Neo4jClient, tmp_path: Path
) -> None:
    """Reindexing identical contents from directory B updates ownership from A to B."""
    dir_a = tmp_path / "checkout_a"
    dir_b = tmp_path / "checkout_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "m.py").write_bytes(M_SOURCE)
    (dir_b / "m.py").write_bytes(M_SOURCE)

    r1 = await _index(reloc_client, dir_a, "cmp")
    assert r1.revision == 1
    r2 = await _index(reloc_client, dir_b, "cmp")
    assert r2.status == "completed"
    assert r2.revision > r1.revision

    (dir_a / "m.py").unlink()

    resp = await _get_source(reloc_client, "cmp::m.py::f")
    assert resp.status_code == 200, resp.text
    assert resp.json()["text"] == "def f():\n    return 1"
    projects = {p["id"]: p for p in await reloc_client.list_projects()}
    assert Path(projects["cmp"]["root_path"]).resolve() == dir_b.resolve()
    mod = await reloc_client.get_node_by_id("cmp::m.py")
    assert mod is not None
    assert Path(mod["path"]).resolve() == (dir_b / "m.py").resolve()


async def test_relocation_round_trip_normalized_paths_and_old_root_isolation(
    reloc_client: Neo4jClient, tmp_path: Path
) -> None:
    """Equivalent normalized same-root reindex does zero writes; A->B->A preserves isolation."""
    dir_a = tmp_path / "round_a"
    dir_b = tmp_path / "round_b"
    _write_pkg_checkout(dir_a)
    _write_pkg_checkout(dir_b)

    await _index(reloc_client, dir_a, "cmp")
    rev1 = await reloc_client.get_project_revision("cmp")
    assert rev1 == 1

    # Equivalent normalized path (round_a/.) must keep revision and perform zero writes.
    parser = ProjectParser(dir_a / ".", project_key="cmp")
    pkgs, mods, rels = parser.parse_project()
    writes: list[str] = []
    orig_exec = reloc_client.execute_query

    async def spy_exec(query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        upper = query.upper()
        if any(k in upper for k in ("MERGE ", "CREATE ", "SET ", "DELETE ")):
            writes.append(query)
        return await orig_exec(query, *args, **kwargs)

    reloc_client.execute_query = spy_exec  # type: ignore[method-assign]
    stats_noop = await store_project_index(
        reloc_client, parser.project, pkgs, mods, rels, dir_a / "."
    )
    reloc_client.execute_query = orig_exec  # type: ignore[method-assign]
    assert stats_noop.revision == 1
    assert stats_noop.changed is False
    assert writes == []

    # Relocate A -> B
    r_b = await _index(reloc_client, dir_b, "cmp")
    assert r_b.revision == 2
    pkg_node = await reloc_client.get_node_by_id("cmp::pkg")
    assert pkg_node is not None
    assert Path(pkg_node["path"]).resolve() == (dir_b / "pkg").resolve()

    # Old-root update must be rejected and not touch B's project.
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(dir_a / "m.py")]), reloc_client
        )
    assert exc.value.status_code == 400
    assert await reloc_client.get_project_revision("cmp") == 2

    # Current-root update advances B to revision 3.
    (dir_b / "m.py").write_bytes(b"def f():\n    return 99\n")
    upd = await graph.update_changed_files(
        graph.UpdateRequest(paths=[str(dir_b / "m.py")]), reloc_client
    )
    assert upd.revision == 3

    # Relocate B -> A back cleanly.
    r_back = await _index(reloc_client, dir_a, "cmp")
    assert r_back.revision == 4
    projects = {p["id"]: p for p in await reloc_client.list_projects()}
    assert Path(projects["cmp"]["root_path"]).resolve() == dir_a.resolve()
    assert (await _get_source(reloc_client, "cmp::m.py::f")).json()["text"] == "def f():\n    return 1"


async def test_git_two_checkouts_cli_restart_and_second_project_isolation(
    reloc_client: Neo4jClient, neo4j_uri: str, tmp_path: Path
) -> None:
    """Two clones with identical origin invalidate old git cache, isolate sibling project, and survive CLI/restart."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    clone_a = tmp_path / "clone_a"
    clone_b = tmp_path / "clone_b"
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(bare), str(seed))
    (seed / "m.py").write_bytes(M_SOURCE)
    _git(seed, "add", "m.py")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", "origin", "HEAD")

    _git(tmp_path, "clone", str(bare), str(clone_a))
    _git(tmp_path, "clone", str(bare), str(clone_b))
    # Give clone_a and clone_b identical modified working-tree contents over HEAD so relocation
    # still sees identical bytes while HEAD -> working_tree produces a real bound diff on m.py.
    edited_m = b"def f():\n    return 2\n"
    (clone_a / "m.py").write_bytes(edited_m)
    (clone_b / "m.py").write_bytes(edited_m)

    other = tmp_path / "other"
    other.mkdir()
    (other / "o.py").write_bytes(b"def o():\n    return 7\n")
    await _index(reloc_client, other, "other")

    await _index(reloc_client, clone_a, "cmp")

    app.dependency_overrides[require_neo4j_client] = lambda: reloc_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        cmp_res = await http.post(
            "/graph/git/compare",
            json={"project": "cmp", "mode": "working_tree", "base": "HEAD"},
        )
        assert cmp_res.status_code == 200, cmp_res.text
        old_cmp_id = cmp_res.json()["comparison_id"]

    # CLI equivalent parse (ProjectParser + store_project_index) from clone_b
    cli_parser = ProjectParser(clone_b, project_key="cmp")
    pkgs, mods, rels = cli_parser.parse_project()
    stats = await store_project_index(
        reloc_client, cli_parser.project, pkgs, mods, rels, clone_b
    )
    assert stats.revision >= 2

    # Invalidate / remove clone_a source file and verify API & Git compare use clone_b; stale comparison fails cleanly.
    (clone_a / "m.py").unlink()
    assert (await _get_source(reloc_client, "cmp::m.py::f")).status_code == 200
    assert await reloc_client.get_project_revision("other") == 1

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        stale_src = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": old_cmp_id,
                "project": "cmp",
                "node_id": "cmp::m.py::f",
                "side": "base",
            },
        )
        assert stale_src.status_code in (409, 404)

    # Restart catch-up with fresh client watches clone_b, not clone_a.
    fresh = Neo4jClient()
    assert await fresh.connect(timeout=10.0)
    try:
        settings = get_settings()
        old_enabled = settings.watcher.enabled
        settings.watcher.enabled = True
        ws = WatchService()
        try:
            await ws.start_all_indexed(fresh)
            assert str(clone_b.resolve()) in ws.watched_roots
            assert str(clone_a.resolve()) not in ws.watched_roots
        finally:
            ws.stop_all()
            settings.watcher.enabled = old_enabled
    finally:
        await fresh.close()


async def test_relocation_transfers_watcher_and_isolates_old_root(
    reloc_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With watchers enabled, relocating swaps watchers and broadcasts only from new root."""
    settings = get_settings()
    monkeypatch.setattr(settings.watcher, "enabled", True)
    monkeypatch.setattr(settings.watcher, "debounce_delay_ms", 50)

    ws = get_watch_service()
    ws.stop_all()
    ws.bind_event_loop(asyncio.get_running_loop())
    monkeypatch.setattr(api_deps, "get_neo4j_client", lambda: reloc_client)

    notifications: list[tuple[str, int]] = []

    async def capture_broadcast(results: list[tuple[str, Any, list[str]]]) -> None:
        for project_key, response, _affected in results:
            notifications.append((project_key, response.revision))

    monkeypatch.setattr(ws, "_broadcast_results", AsyncMock(side_effect=capture_broadcast))

    dir_a = tmp_path / "watch_a"
    dir_b = tmp_path / "watch_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "m.py").write_bytes(M_SOURCE)
    (dir_b / "m.py").write_bytes(M_SOURCE)

    try:
        await _index(reloc_client, dir_a, "cmp")
        assert str(dir_a.resolve()) in ws.watched_roots

        await _index(reloc_client, dir_b, "cmp")
        assert str(dir_b.resolve()) in ws.watched_roots
        assert str(dir_a.resolve()) not in ws.watched_roots

        rev_at_b = await reloc_client.get_project_revision("cmp")
        assert rev_at_b >= 2

        # Old-root edit must do nothing
        (dir_a / "m.py").write_bytes(b"def f():\n    return 555\n")
        await asyncio.sleep(0.2)
        assert await reloc_client.get_project_revision("cmp") == rev_at_b
        assert notifications == []

        # New-root edit triggers watch handler -> update -> broadcast
        (dir_b / "m.py").write_bytes(b"def f():\n    return 777\n")
        for _ in range(40):
            if await reloc_client.get_project_revision("cmp") > rev_at_b and notifications:
                break
            await asyncio.sleep(0.1)

        assert await reloc_client.get_project_revision("cmp") > rev_at_b
        assert notifications and notifications[-1][0] == "cmp"
    finally:
        ws.stop_all()


async def test_incomplete_relocation_preserves_prior_checkout(
    reloc_client: Neo4jClient, tmp_path: Path
) -> None:
    """A parse failure in checkout B preserves checkout A as the owner."""
    if os.geteuid() == 0:
        pytest.skip("chmod 0o000 is bypassed as root")

    dir_a = tmp_path / "valid_a"
    dir_b = tmp_path / "broken_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "m.py").write_bytes(M_SOURCE)
    (dir_b / "m.py").write_bytes(M_SOURCE)
    unreadable = dir_b / "unreadable.py"
    unreadable.write_bytes(b"def secret():\n    return 0\n")
    unreadable.chmod(0o000)

    try:
        r1 = await _index(reloc_client, dir_a, "cmp")
        assert r1.revision == 1

        r2 = await _index(reloc_client, dir_b, "cmp")
        assert r2.status == "incomplete"

        projects = {p["id"]: p for p in await reloc_client.list_projects()}
        assert Path(projects["cmp"]["root_path"]).resolve() == dir_a.resolve()
        assert projects["cmp"]["revision"] == 1
        src = await _get_source(reloc_client, "cmp::m.py::f")
        assert src.status_code == 200
    finally:
        unreadable.chmod(0o644)
