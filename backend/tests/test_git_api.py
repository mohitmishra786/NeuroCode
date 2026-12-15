"""FastAPI Git comparison API tests against real disposable Neo4j (Step 5)."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import BackgroundTasks

from api.dependencies import require_neo4j_client
from api.main import app
from api.routes import graph
from graph_db.git_service import GitComparisonService, get_git_comparison_service
from graph_db.neo4j_client import Neo4jClient
from tests.conftest import NEO4J_IT_PASSWORD
from tests.git_fixture import (
    DIRTY_DISK_SERVICE,
    apply_dirty_checkout,
    build_comparison_repo,
    capture_repo_state,
    run_git,
)
from utils.config import get_settings


@pytest.fixture()
async def git_api_client(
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
    get_git_comparison_service().clear()
    await db.close()
    app.dependency_overrides.pop(require_neo4j_client, None)


async def _index_repo(db: Neo4jClient, root: Path, project: str) -> None:
    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=project),
        BackgroundTasks(),
        db,
    )


async def test_git_refs_compare_pagination_and_bound_source_endpoints(
    git_api_client: Neo4jClient,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end API flow: refs, bound pagination across moving branch, and bound source reads."""
    repo = tmp_path / "repo"
    fixture = build_comparison_repo(repo)
    await _index_repo(git_api_client, repo, "cmp")
    repo_before = capture_repo_state(repo)
    live_rev_before = await git_api_client.get_project_revision("cmp")
    live_nodes_before = await git_api_client.execute_query(
        "MATCH (n) WHERE n.id STARTS WITH 'cmp::' RETURN count(n) AS n"
    )
    capsys.readouterr()

    app.dependency_overrides[require_neo4j_client] = lambda: git_api_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        # 1. GET /graph/git/refs
        refs_resp = await http.get("/graph/git/refs", params={"project": "cmp"})
        assert refs_resp.status_code == 200, refs_resp.text
        assert refs_resp.headers["cache-control"] == "no-store"
        refs_body = refs_resp.json()
        assert refs_body["project"] == "cmp"
        assert refs_body["is_git_repo"] is True
        assert refs_body["live_revision"] == live_rev_before
        assert refs_body["current_branch"] == "feature/change-impact"
        assert {b["name"] for b in refs_body["branches"]} == {
            "main",
            "feature/change-impact",
            "orphan/unrelated",
        }

        # 2. POST /graph/git/compare (merge_base main -> feature/change-impact, page 1)
        page1_resp = await http.post(
            "/graph/git/compare",
            json={
                "project": "cmp",
                "mode": "merge_base",
                "base": "main",
                "target": "feature/change-impact",
                "limit": 2,
                "offset": 0,
            },
        )
        assert page1_resp.status_code == 200, page1_resp.text
        assert page1_resp.headers["cache-control"] == "no-store"
        page1 = page1_resp.json()
        cid = page1["comparison_id"]
        assert page1["base"]["resolved"] == fixture.base_sha
        assert page1["target"]["resolved"] == fixture.feature_2_sha
        assert len(page1["symbol_changes"]) == 2
        assert page1["has_more_symbols"] is True
        assert page1["total_symbol_changes"] > 2

        # Advance feature/change-impact branch on disk AFTER page 1 was created!
        (repo / "app/extra_after.py").write_text(
            "def post_compare() -> int:\n    return 77\n", encoding="utf-8"
        )
        run_git(repo, ["add", "app/extra_after.py"])
        run_git(repo, ["commit", "-m", "Move branch after page 1"])

        # Page 2 bound to comparison_id MUST remain identical to the original snapshot!
        page2_resp = await http.post(
            "/graph/git/compare",
            json={
                "project": "cmp",
                "mode": "merge_base",
                "base": "main",
                "target": "feature/change-impact",
                "comparison_id": cid,
                "limit": 2,
                "offset": 2,
            },
        )
        assert page2_resp.status_code == 200, page2_resp.text
        page2 = page2_resp.json()
        assert page2["comparison_id"] == cid
        assert page2["target"]["resolved"] == fixture.feature_2_sha
        assert page2["summary"] == page1["summary"]
        assert page2["total_symbol_changes"] == page1["total_symbol_changes"]
        assert all("extra_after.py" not in c["id"] for c in page2["symbol_changes"])

        # 3. Removed symbol opens base blob even if live file is gone or modified on disk
        (repo / "core/legacy.py").unlink()
        rem_src = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::core/legacy.py::legacy_helper",
                "side": "base",
                "context_lines": 0,
            },
        )
        assert rem_src.status_code == 200, rem_src.text
        assert rem_src.headers["cache-control"] == "no-store"
        rem_body = rem_src.json()
        assert rem_body["side"] == "base"
        assert rem_body["snapshot_id"] == fixture.base_sha
        assert rem_body["text"] == "def legacy_helper(x: int) -> int:\n    return x + 1"

        # Removed symbol rejected on target side
        rem_target = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::core/legacy.py::legacy_helper",
                "side": "target",
            },
        )
        assert rem_target.status_code == 404

        # Added symbol opens target side and rejects base side
        add_src = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::core/legacy.py::new_helper",
                "side": "target",
            },
        )
        assert add_src.status_code == 200, add_src.text
        assert add_src.json()["text"] == "def new_helper(x: int) -> int:\n    return x + 2"
        add_base = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::core/legacy.py::new_helper",
                "side": "base",
            },
        )
        assert add_base.status_code == 404

        # Modified symbol offers BOTH base and target sides
        mod_base = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/service.py::run",
                "side": "base",
            },
        )
        mod_target = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/service.py::run",
                "side": "target",
            },
        )
        assert mod_base.status_code == 200
        assert mod_target.status_code == 200
        assert "return fetch(item_id)" in mod_base.json()["text"]
        assert "return fetch(item_id + 1)" in mod_target.json()["text"]

        # Unbound or wrong-project or unknown symbols are rejected
        wrong_proj = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "other_project",
                "node_id": "cmp::app/service.py::run",
                "side": "base",
            },
        )
        assert wrong_proj.status_code == 400
        assert wrong_proj.json()["error"]["code"] == "wrong_project"

        wrong_node_proj = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "other::app/service.py::run",
                "side": "base",
            },
        )
        assert wrong_node_proj.status_code == 400
        assert wrong_node_proj.json()["error"]["code"] == "wrong_project"

        unknown_sym = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/no_such.py::fn",
                "side": "base",
            },
        )
        assert unknown_sym.status_code == 404

        # Unchanged symbol not referenced in comparison is rejected as not bound
        unbound_sym = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/repository.py::compute",
                "side": "base",
            },
        )
        assert unbound_sym.status_code == 404

    # Restore deleted core/legacy.py and branch state, then verify live graph & logs
    run_git(repo, ["reset", "--hard", fixture.feature_2_sha])
    run_git(repo, ["clean", "-fdx"])
    assert capture_repo_state(repo) == repo_before
    assert await git_api_client.get_project_revision("cmp") == live_rev_before
    live_nodes_after = await git_api_client.execute_query(
        "MATCH (n) WHERE n.id STARTS WITH 'cmp::' RETURN count(n) AS n"
    )
    assert live_nodes_after == live_nodes_before

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert str(tmp_path) not in combined
    assert "def legacy_helper" not in combined


async def test_working_tree_staleness_expiration_and_missing_historical_object(
    git_api_client: Neo4jClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Working-tree edits reject stale pages/source with 409; expired & missing objects fail cleanly."""
    repo = tmp_path / "repo"
    build_comparison_repo(repo)
    apply_dirty_checkout(repo)
    await _index_repo(git_api_client, repo, "cmp")

    app.dependency_overrides[require_neo4j_client] = lambda: git_api_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        wt_resp = await http.post(
            "/graph/git/compare",
            json={
                "project": "cmp",
                "mode": "working_tree",
                "base": "HEAD",
                "target": "WORKING_TREE",
            },
        )
        assert wt_resp.status_code == 200, wt_resp.text
        wt_body = wt_resp.json()
        cid = wt_body["comparison_id"]

        # Working tree target source succeeds with actual disk content
        src_ok = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/service.py::run",
                "side": "target",
            },
        )
        assert src_ok.status_code == 200, src_ok.text
        assert src_ok.json()["content_hash"] == hashlib.sha256(
            DIRTY_DISK_SERVICE.encode("utf-8")
        ).hexdigest()
        assert "item_id + 20" in src_ok.json()["text"]

        # Edit working tree again -> target source AND working_tree pagination reject with 409!
        (repo / "app/service.py").write_text(
            "from app.repository import fetch\n\n\ndef run(item_id: int) -> str:\n    return fetch(item_id + 99)\n",
            encoding="utf-8",
        )
        stale_src = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/service.py::run",
                "side": "target",
            },
        )
        assert stale_src.status_code == 409
        assert stale_src.json()["error"]["code"] == "working_tree_changed"
        assert stale_src.json()["error"]["retryable"] is True
        assert "item_id + 99" not in stale_src.text

        stale_page = await http.post(
            "/graph/git/compare",
            json={
                "project": "cmp",
                "mode": "working_tree",
                "base": "HEAD",
                "target": "WORKING_TREE",
                "comparison_id": cid,
                "limit": 10,
                "offset": 0,
            },
        )
        assert stale_page.status_code == 409
        assert stale_page.json()["error"]["code"] == "working_tree_changed"

        # Base committed blob STILL works even though working tree changed
        base_ok = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/service.py::run",
                "side": "base",
            },
        )
        assert base_ok.status_code == 200

        # Missing historical object test: remove loose blob object for base app/service.py
        # (recreate loose objects via commit/gc isn't needed; in a fresh git init every commit
        # writes loose objects under .git/objects/xx/yyyy...)
        svc = get_git_comparison_service()
        entry = svc._entries[cid]
        blob_oid = entry.base_snapshot.files["app/service.py"].blob_oid
        assert blob_oid is not None
        obj_path = repo / ".git/objects" / blob_oid[:2] / blob_oid[2:]
        assert obj_path.exists()
        obj_path.chmod(0o644)
        obj_path.unlink()

        missing_obj = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::app/service.py::run",
                "side": "base",
            },
        )
        assert missing_obj.status_code == 404
        assert missing_obj.json()["error"]["code"] == "object_missing"

        # Expired comparison_id returns 409 comparison_expired
        short_svc = GitComparisonService(ttl_seconds=0.0)
        monkeypatch.setattr(
            "api.routes.graph.get_git_comparison_service", lambda: short_svc
        )
        expired_resp = await http.post(
            "/graph/git/compare",
            json={
                "project": "cmp",
                "mode": "commits",
                "base": "HEAD",
                "target": "HEAD",
                "comparison_id": cid,
            },
        )
        assert expired_resp.status_code == 409
        assert expired_resp.json()["error"]["code"] == "comparison_expired"
        assert expired_resp.json()["error"]["retryable"] is True
