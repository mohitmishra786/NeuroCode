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


async def test_git_api_high_degree_evidence_pagination_and_source_beyond_100(
    git_api_client: Neo4jClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Small-limit API pagination yields disjoint ordered evidence pages without re-traversal and binds callers beyond 100."""
    repo = tmp_path / "high_degree_repo"
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, ["init", "-b", "main"])
    run_git(repo, ["config", "user.name", "NeuroCode Test"])
    run_git(repo, ["config", "user.email", "test@neurocode.local"])
    run_git(repo, ["config", "commit.gpgsign", "false"])

    def contents(value: int) -> str:
        helpers = "".join(f"def helper_{k:03}():\n    return {k}\n" for k in range(130))
        calls = " + ".join(f"helper_{k:03}()" for k in range(130))
        core = f"def core():\n    return {value} + {calls}\n"
        tests = "".join(f"def test_{j:03}():\n    return core()\n" for j in range(125))
        return helpers + core + tests

    (repo / "test_core.py").write_text(contents(1), encoding="utf-8")
    run_git(repo, ["add", "test_core.py"])
    run_git(repo, ["commit", "-m", "v1"])
    sha1 = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    (repo / "test_core.py").write_text(contents(2), encoding="utf-8")
    run_git(repo, ["add", "test_core.py"])
    run_git(repo, ["commit", "-m", "v2"])
    sha2 = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    await _index_repo(git_api_client, repo, "cmp")

    compare_calls = 0
    from graph_db.git_compare import compare_snapshots_with_locations as orig_compare

    async def counting_compare(*args: object, **kwargs: object) -> object:
        nonlocal compare_calls
        compare_calls += 1
        return await orig_compare(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("graph_db.git_service.compare_snapshots_with_locations", counting_compare)

    app.dependency_overrides[require_neo4j_client] = lambda: git_api_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        seen_incoming: list[str] = []
        seen_outgoing: list[str] = []
        seen_tests: list[str] = []
        cid: str | None = None

        for ev_offset in (0, 40, 80, 120):
            payload: dict[str, object] = {
                "project": "cmp",
                "mode": "commits",
                "base": sha1,
                "target": sha2,
                "limit": 40,
                "offset": 0,
                "evidence_limit": 40,
                "evidence_offset": ev_offset,
            }
            if cid is not None:
                payload["comparison_id"] = cid
            resp = await http.post("/graph/git/compare", json=payload)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            cid = body["comparison_id"]

            assert body["truncated"] is False
            assert body["partial"] is False
            assert body["summary"]["impacted_base_count"] == 125
            assert body["summary"]["impacted_target_count"] == 125
            assert body["summary"]["affected_tests_base_count"] == 125
            assert body["summary"]["affected_tests_target_count"] == 125
            assert body["summary"]["partial"] is False

            core_base = next(
                r
                for r in body["impact_results"]
                if r["subject_id"] == "cmp::test_core.py::core" and r["side"] == "base"
            )
            assert core_base["total_incoming"] == 125
            assert core_base["total_outgoing"] == 130
            assert core_base["total_affected_tests"] == 125
            assert core_base["truncated"] is False
            assert core_base["partial"] is False

            expected_more_in = ev_offset < 120
            expected_more_out = ev_offset < 120
            assert core_base["has_more_incoming"] is expected_more_in
            assert core_base["has_more_outgoing"] is expected_more_out
            assert body["has_more_impact_evidence"] is (expected_more_in or expected_more_out)

            seen_incoming.extend(item["id"] for item in core_base["incoming"])
            seen_outgoing.extend(item["id"] for item in core_base["outgoing"])
            seen_tests.extend(item["id"] for item in core_base["affected_tests"])

        # Traversal ran only once across all 4 evidence pages
        assert compare_calls == 1
        assert len(seen_incoming) == len(set(seen_incoming)) == 125
        assert len(seen_outgoing) == len(set(seen_outgoing)) == 130
        assert len(seen_tests) == len(set(seen_tests)) == 125
        assert seen_incoming == [f"cmp::test_core.py::test_{j:03}" for j in range(125)]
        assert seen_outgoing == [f"cmp::test_core.py::helper_{k:03}" for k in range(130)]

        # Source navigation works for caller beyond position 100 and last outgoing helper
        assert cid is not None
        last_caller_src = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::test_core.py::test_124",
                "side": "base",
            },
        )
        assert last_caller_src.status_code == 200, last_caller_src.text
        assert "def test_124():" in last_caller_src.json()["text"]

        last_callee_src = await http.post(
            "/graph/git/source",
            json={
                "comparison_id": cid,
                "project": "cmp",
                "node_id": "cmp::test_core.py::helper_129",
                "side": "target",
            },
        )
        assert last_callee_src.status_code == 200, last_callee_src.text
        assert "def helper_129():" in last_callee_src.json()["text"]


@pytest.mark.asyncio
async def test_git_service_strips_content_bounds_bytes_and_caps_concurrency(
    git_api_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cached entries drop raw file bytes, enforce byte budgets, and bound concurrent compares."""
    import asyncio

    from graph_db.git_service import GitCompareRequest, GitComparisonService

    repo = tmp_path / "opt2_repo"
    repo.mkdir()
    run_git(repo, ["init", "-b", "main"])
    run_git(repo, ["config", "user.name", "NeuroCode Test"])
    run_git(repo, ["config", "user.email", "test@neurocode.local"])
    run_git(repo, ["config", "commit.gpgsign", "false"])
    (repo / "app.py").write_text("def core(x: int) -> int:\n    return x\n" * 40, encoding="utf-8")
    run_git(repo, ["add", "-A"])
    run_git(repo, ["commit", "-m", "v1"])
    sha1 = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    (repo / "app.py").write_text("def core(x: int) -> int:\n    return x + 1\n" * 40, encoding="utf-8")
    run_git(repo, ["add", "-A"])
    run_git(repo, ["commit", "-m", "v2"])
    sha2 = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    await _index_repo(git_api_client, repo, "opt2")

    # 1. Byte-budget LRU eviction & content stripping
    svc = GitComparisonService(max_entries=16, max_cache_bytes=10_000, max_concurrent_compares=1)
    active = 0
    max_seen_active = 0
    orig_compare = __import__("graph_db.git_compare", fromlist=["compare_snapshots_with_locations"]).compare_snapshots_with_locations

    async def instrumented_compare(*args: object, **kwargs: object) -> object:
        nonlocal active, max_seen_active
        active += 1
        max_seen_active = max(max_seen_active, active)
        try:
            await asyncio.sleep(0.02)
            return await orig_compare(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr("graph_db.git_service.compare_snapshots_with_locations", instrumented_compare)

    req = GitCompareRequest(project="opt2", mode="commits", base=sha1, target=sha2)
    r1, r2, r3 = await asyncio.gather(
        svc.compare(git_api_client, req),
        svc.compare(git_api_client, req),
        svc.compare(git_api_client, req),
    )
    assert max_seen_active == 1
    assert r1.comparison_id in svc._entries or r3.comparison_id in svc._entries
    # Byte cap evicts older entries even when max_entries=16 hasn't been reached
    assert len(svc._entries) < 3
    for cached in svc._entries.values():
        assert all(f.content == b"" for f in cached.base_snapshot.files.values())
        assert all(f.content == b"" for f in cached.target_snapshot.files.values())
        assert set(cached.base_locs).issubset(cached.bound_ids_base)
        assert set(cached.target_locs).issubset(cached.bound_ids_target)
