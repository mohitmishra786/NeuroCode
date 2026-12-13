"""Graph lifecycle tests with real parsing, hashing and change detection."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from merkle.change_detector import ChangeDetector
from utils.config import get_settings


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(graph, "_change_detector", ChangeDetector())
    monkeypatch.setattr(graph, "_project_root", None)
    monkeypatch.setattr(graph, "_project_key", None)
    monkeypatch.setattr(get_settings().api, "allowed_parse_paths", [str(tmp_path)])
    db = MagicMock(spec=Neo4jClient)
    db.bulk_create_relationships.return_value = 1
    return db


async def test_mixed_update(tmp_path: Path, client: MagicMock) -> None:
    keep, change, remove = [tmp_path.resolve() / name for name in ("a.py", "b.py", "c.py")]
    for path in (keep, change, remove):
        path.write_text("def original(): pass\n")
    parsed = await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"), BackgroundTasks(), client
    )
    assert parsed.modules_parsed == 3
    client.reset_mock()
    request = graph.UpdateRequest(paths=[str(p) for p in (keep, change, remove, change)])
    assert (await graph.update_changed_files(request, client)).status == "no_changes"
    client.graph_update.assert_not_called()

    change.write_text("def renamed(): pass\n")
    remove.unlink()
    result = await graph.update_changed_files(request, client)
    assert result.files_updated == 2
    client.delete_module.assert_awaited_once_with(str(remove))
    client.clear_module_contents.assert_awaited_once_with(str(change))
    updated = client.bulk_create_nodes.await_args.args[0]
    assert [m.path for m in updated] == [change]
    # Canonical project-scoped IDs (Phase 1 unified parsing + Phase 2 scoping).
    assert updated[0].functions[0].id == "testproj::b.py::renamed"
    assert await graph._change_detector.get_module(remove) is None
    assert (await graph.update_changed_files(request, client)).status == "no_changes"


async def test_update_without_parse_is_rejected(
    tmp_path: Path, client: MagicMock
) -> None:
    path = tmp_path.resolve() / "new.py"
    path.write_text("def hello(): pass\n")
    request = graph.UpdateRequest(paths=[str(path)])
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(request, client)
    assert exc.value.status_code == 400


async def test_update_outside_project_is_rejected(
    tmp_path: Path, client: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside = tmp_path.resolve() / "inside.py"
    inside.write_text("def inside(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"), BackgroundTasks(), client
    )
    # Widen the allowlist so path validation passes but the path still
    # belongs to a different project than the indexed one.
    monkeypatch.setattr(
        get_settings().api,
        "allowed_parse_paths",
        [str(tmp_path), str(tmp_path.parent)],
    )
    outside = tmp_path.parent / "outside.py"
    outside.write_text("def outside(): pass\n")
    request = graph.UpdateRequest(paths=[str(outside)])
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(request, client)
    assert exc.value.status_code == 400


async def test_failed_update_retries(tmp_path: Path, client: MagicMock) -> None:
    path = tmp_path.resolve() / "new.py"
    path.write_text("def hello(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"), BackgroundTasks(), client
    )
    # Change the file after ingestion so the update has real work to do.
    path.write_text("def hello(): pass\n\n\ndef extra(): pass\n")
    client.reset_mock()
    request = graph.UpdateRequest(paths=[str(path)])
    client.bulk_create_relationships.side_effect = RuntimeError("write failed")
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(request, client)
    assert exc.value.status_code == 500
    # The failed write must not absorb the new content into the baseline.
    cached = await graph._change_detector.get_module(path)
    assert cached is not None
    assert all(f.name != "extra" for f in cached.functions)
    client.bulk_create_relationships.side_effect = None
    assert (await graph.update_changed_files(request, client)).status == "completed"
    assert client.bulk_create_nodes.await_count == 2
    updated = await graph._change_detector.get_module(path)
    assert updated is not None and any(f.name == "extra" for f in updated.functions)


async def test_incremental_matches_full_parse(
    tmp_path: Path, client: MagicMock
) -> None:
    """Incremental linking must produce the same edges as full ingestion."""
    from parser.project_parser import ProjectParser

    first = tmp_path.resolve() / "first.py"
    second = tmp_path.resolve() / "second.py"
    first.write_text("from second import helper\n\n\ndef caller():\n    return helper()\n")
    second.write_text("def helper(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"), BackgroundTasks(), client
    )

    second.write_text("def helper(): pass\n\n\ndef extra():\n    return helper()\n")
    request = graph.UpdateRequest(paths=[str(second)])
    result = await graph.update_changed_files(request, client)
    assert result.status == "completed"

    edges = client.bulk_create_relationships.await_args.args[0]
    edge_set = {
        (r.relationship_type.value, r.source_id, r.target_id) for r in edges
    }
    assert ("calls", "testproj::first.py::caller", "testproj::second.py::helper") in edge_set
    assert ("calls", "testproj::second.py::extra", "testproj::second.py::helper") in edge_set

    # Full re-parse of the same state must agree with the incremental link.
    full_parser = ProjectParser(tmp_path.resolve(), project_key="testproj")
    _, _, full_rels = full_parser.parse_project()
    full_set = {
        (r.relationship_type.value, r.source_id, r.target_id) for r in full_rels
    }
    affected = {"testproj::second.py"}
    incremental_full_set = {
        e for e in full_set
        if any(
            e[1] == a or e[1].startswith(a + "::") or e[2] == a or e[2].startswith(a + "::")
            for a in affected
        )
    }
    assert edge_set == incremental_full_set


async def test_clear_cache_after_storage(
    tmp_path: Path, client: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings().api, "api_key", "test-key")
    path = tmp_path / "sample.py"
    path.write_text("def sample(): pass\n")
    await graph._change_detector.detect_changes(path)
    with pytest.raises(HTTPException) as exc:
        await graph.clear_graph(None, client)
    assert exc.value.status_code == 401
    client.clear_database.assert_not_awaited()
    assert await graph._change_detector.get_all_modules()
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-key")
    await graph.clear_graph(credentials, client)
    client.clear_database.assert_awaited_once()
    assert not await graph._change_detector.get_all_modules()


def test_update_paths(tmp_path: Path, client: MagicMock) -> None:
    deleted = tmp_path / "removed" / "file.py"
    assert graph.UpdateRequest(paths=[str(deleted)]).paths == [str(deleted.resolve())]
    for path in (tmp_path.parent / "outside.py", tmp_path / "other.txt"):
        with pytest.raises(ValidationError):
            graph.UpdateRequest(paths=[str(path)])
