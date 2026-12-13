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
    monkeypatch.setattr(get_settings().api, "allowed_parse_paths", [str(tmp_path)])
    db = MagicMock(spec=Neo4jClient)
    db.bulk_create_relationships.return_value = 1
    return db


async def test_mixed_update(tmp_path: Path, client: MagicMock) -> None:
    keep, change, remove = [tmp_path.resolve() / name for name in ("a.py", "b.py", "c.py")]
    for path in (keep, change, remove):
        path.write_text("def original(): pass\n")
    parsed = await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path)), BackgroundTasks(), client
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
    assert updated[0].functions[0].id == f"{change}::renamed"
    assert await graph._change_detector.get_module(remove) is None
    assert (await graph.update_changed_files(request, client)).status == "no_changes"


async def test_failed_update_retries(tmp_path: Path, client: MagicMock) -> None:
    path = tmp_path.resolve() / "new.py"
    path.write_text("def hello(): pass\n")
    request = graph.UpdateRequest(paths=[str(path)])
    client.bulk_create_relationships.side_effect = RuntimeError("write failed")
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(request, client)
    assert exc.value.status_code == 500
    assert await graph._change_detector.get_module(path) is None
    client.bulk_create_relationships.side_effect = None
    assert (await graph.update_changed_files(request, client)).status == "completed"
    assert client.bulk_create_nodes.await_count == 2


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
