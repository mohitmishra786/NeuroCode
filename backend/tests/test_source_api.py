"""HTTP source excerpts from indexed symbols on disposable Neo4j."""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import BackgroundTasks

from api.dependencies import require_neo4j_client
from api.main import app
from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from tests.conftest import NEO4J_IT_PASSWORD
from tests.test_source_ranges import SPANS_SOURCE
from utils.config import get_settings

# Hand-written slice of the decorated function. Bytes 31:130 of SPANS_SOURCE.
CAFE_TEXT = (
    "@wrap\r\n"
    "def café(\r\n"
    "\tname: str\r\n"
    ") -> str:\r\n"
    "    def inner():\r\n"
    "        return NAME\r\n"
    "    return inner()"
)
# One line of context above the function: line 2 of the same file.
CAFE_WITH_PREVIOUS = 'NAME = "café"\r\n' + CAFE_TEXT

OTHER_SOURCE = b"def other() -> int:\n    return 1\n"
OUTSIDE_MARKER = "outside_fixture_9f3a"
EDITED_TAIL = "  # é"


@pytest.fixture()
async def source_client(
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


def _url(node_id: str) -> httpx.URL:
    return httpx.URL("http://test").copy_with(path=f"/graph/source/{node_id}")


async def _index(db: Neo4jClient, root: Path, project: str) -> None:
    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=project),
        BackgroundTasks(),
        db,
    )


async def _get(
    db: Neo4jClient,
    node_id: str,
    **params: int,
) -> httpx.Response:
    app.dependency_overrides[require_neo4j_client] = lambda: db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        return await http.get(_url(node_id), params=params)


def _write_project(root: Path, source: bytes = SPANS_SOURCE) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "spans.py").write_bytes(source)


async def test_excerpt_matches_hand_counted_span(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    """The decorated function comes back as the exact UTF-8 slice."""
    assert SPANS_SOURCE[31:130].decode() == CAFE_TEXT
    assert len(CAFE_TEXT.encode()) == 99
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")

    response = await _get(source_client, "one::spans.py::café", context_lines=0)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["project"] == "one"
    assert body["node_id"] == "one::spans.py::café"
    assert body["revision"] == 1
    assert body["relative_path"] == "spans.py"
    assert body["language"] == "python"
    assert body["content_hash"] == hashlib.sha256(SPANS_SOURCE).hexdigest()
    assert body["definition"] == {
        "start_line": 3,
        "start_column": 0,
        "end_line": 9,
        "end_column": 18,
        "start_byte": 31,
        "end_byte": 130,
    }
    assert body["excerpt"] == body["definition"]
    assert body["text"] == CAFE_TEXT
    assert body["selection_start"] == 0
    assert body["selection_end"] == 99
    assert str(tmp_path) not in response.text
    assert "root_path" not in body

    around = await _get(source_client, "one::spans.py::café", context_lines=1)
    assert around.status_code == 200, around.text
    window = around.json()
    assert window["definition"]["start_byte"] == 31
    assert window["excerpt"] == {
        "start_line": 2,
        "start_column": 0,
        "end_line": 9,
        "end_column": 18,
        "start_byte": 15,
        "end_byte": 130,
    }
    assert window["text"] == CAFE_WITH_PREVIOUS
    assert window["selection_start"] == 16
    assert window["selection_end"] == 115
    assert window["text"].encode()[16:115].decode() == CAFE_TEXT


async def test_slashed_project_key_and_duplicate_filenames(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    """A slashed key and a second spans.py stay on their own files."""
    left = tmp_path / "left"
    right = tmp_path / "right"
    _write_project(left)
    _write_project(right, OTHER_SOURCE)
    await _index(source_client, left, "github.com/acme/widgets")
    await _index(source_client, right, "github.com/acme/other")

    cafe = await _get(
        source_client,
        "github.com/acme/widgets::spans.py::café",
        context_lines=0,
    )
    assert cafe.status_code == 200, cafe.text
    assert cafe.json()["project"] == "github.com/acme/widgets"
    assert cafe.json()["text"] == CAFE_TEXT
    assert cafe.json()["relative_path"] == "spans.py"

    other = await _get(
        source_client,
        "github.com/acme/other::spans.py",
        context_lines=0,
    )
    assert other.status_code == 200, other.text
    payload = other.json()
    assert payload["project"] == "github.com/acme/other"
    assert payload["text"] == OTHER_SOURCE.decode()
    assert payload["excerpt"]["start_byte"] == 0
    assert payload["excerpt"]["end_byte"] == len(OTHER_SOURCE)
    assert payload["excerpt"]["end_line"] == 3
    assert payload["excerpt"]["end_column"] == 0
    assert CAFE_TEXT not in payload["text"]


async def test_symlink_outside_project_is_refused(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    """A symlink to another allowed directory is not the indexed file."""
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    outside = tmp_path / "outside.py"
    outside.write_text(f"x = '{OUTSIDE_MARKER}'\n", encoding="utf-8")
    listed = root / "spans.py"
    listed.unlink()
    listed.symlink_to(outside)

    response = await _get(source_client, "one::spans.py::café")
    assert response.status_code == 403, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()["error"]
    assert body["code"] == "outside_root"
    assert OUTSIDE_MARKER not in response.text
    assert str(tmp_path) not in response.text
    assert str(outside) not in response.text


async def test_symlink_outside_allowed_root_is_refused(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    """A symlink that leaves the allowed roots is not read."""
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    with tempfile.TemporaryDirectory() as directory:
        escaped = Path(directory) / "outside.py"
        escaped.write_text(f"y = '{OUTSIDE_MARKER}'\n", encoding="utf-8")
        listed = root / "spans.py"
        listed.unlink()
        listed.symlink_to(escaped)
        response = await _get(source_client, "one::spans.py")
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "outside_root"
    assert OUTSIDE_MARKER not in response.text


async def test_moved_file_is_unavailable(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    (root / "spans.py").rename(root / "moved.py")

    response = await _get(source_client, "one::spans.py::café")
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "unavailable"
    assert "return inner()" not in response.text
    assert str(tmp_path) not in response.text


async def test_stale_hash_is_recoverable_and_reindex_refreshes(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    """Changed bytes are not highlighted. Reindexing the same path is."""
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    edited = SPANS_SOURCE + EDITED_TAIL.encode()
    (root / "spans.py").write_bytes(edited)

    stale = await _get(source_client, "one::spans.py::café", context_lines=0)
    assert stale.status_code == 409, stale.text
    assert stale.headers["cache-control"] == "no-store"
    error = stale.json()["error"]
    assert error["code"] == "stale_source"
    assert error["retryable"] is True
    assert error["project"] == "one"
    assert error["relative_path"] == "spans.py"
    assert "text" not in error
    assert EDITED_TAIL not in stale.text
    assert "return inner()" not in stale.text

    await graph.apply_file_changes([root / "spans.py"], source_client)
    fresh = await _get(source_client, "one::spans.py::café", context_lines=0)
    assert fresh.status_code == 200, fresh.text
    body = fresh.json()
    assert body["revision"] == 2
    assert body["content_hash"] == hashlib.sha256(edited).hexdigest()
    assert body["text"] == CAFE_TEXT + EDITED_TAIL
    assert body["definition"]["start_byte"] == 31
    assert body["definition"]["end_byte"] == 136
    assert body["definition"]["end_column"] == 24
    assert body["definition"]["end_line"] == 9
    assert body["text"].encode() == edited[31:136]


async def test_expected_revision_conflict_returns_no_source(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")

    conflict = await _get(
        source_client, "one::spans.py::café", expected_revision=0
    )
    assert conflict.status_code == 409, conflict.text
    error = conflict.json()["error"]
    assert error["code"] == "revision_conflict"
    assert error["retryable"] is True
    assert error["revision"] == 1
    assert "return inner()" not in conflict.text

    match = await _get(
        source_client, "one::spans.py::café", expected_revision=1, context_lines=0
    )
    assert match.status_code == 200
    assert match.json()["text"] == CAFE_TEXT


async def test_restart_reads_from_the_index(
    source_client: Neo4jClient, tmp_path: Path, neo4j_uri: str
) -> None:
    """A new process has no parser cache and still serves the excerpt."""
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    await source_client.close()

    fresh = Neo4jClient()
    settings = get_settings()
    settings.neo4j.uri = neo4j_uri
    settings.neo4j.user = "neo4j"
    settings.neo4j.password = NEO4J_IT_PASSWORD
    assert await fresh.connect(timeout=10.0)
    try:
        response = await _get(fresh, "one::spans.py::café", context_lines=0)
    finally:
        await fresh.close()
    assert response.status_code == 200, response.text
    assert response.json()["text"] == CAFE_TEXT


async def test_old_index_without_ranges_asks_for_reindex(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    await source_client.execute_query(
        """
        MATCH (n {id: $id})
        SET n.start_byte = NULL, n.end_byte = NULL,
            n.start_line = NULL, n.end_line = NULL,
            n.start_column = NULL, n.end_column = NULL
        """,
        {"id": "one::spans.py::café"},
    )

    missing = await _get(source_client, "one::spans.py::café")
    assert missing.status_code == 422, missing.text
    assert missing.json()["error"]["code"] == "unsupported"
    assert "return inner()" not in missing.text

    await _index(source_client, root, "one")
    restored = await _get(source_client, "one::spans.py::café", context_lines=0)
    assert restored.status_code == 200, restored.text
    assert restored.json()["text"] == CAFE_TEXT
    assert restored.json()["definition"]["start_byte"] == 31


async def test_distinct_failures(
    source_client: Neo4jClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    _write_project(root)
    (root / "pkg" / "__init__.py").write_bytes(b"def marker() -> None:\n    return None\n")
    await _index(source_client, root, "one")
    capsys.readouterr()

    missing = await _get(source_client, "one::no_such.py::missing")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert missing.headers["cache-control"] == "no-store"

    package = await _get(source_client, "one::pkg")
    assert package.status_code == 422
    assert package.json()["error"]["code"] == "unsupported"

    listed = root / "spans.py"
    listed.chmod(0)
    try:
        denied = await _get(source_client, "one::spans.py::café")
    finally:
        listed.chmod(0o644)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "permission_denied"
    assert "return inner()" not in denied.text

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert str(tmp_path) not in combined
    assert "return inner()" not in combined
    assert OUTSIDE_MARKER not in combined


async def test_oversized_file_is_not_read_into_the_response(
    source_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    marker = b"Y" * 80
    (root / "spans.py").write_bytes(b"x = 1\n" + marker)
    monkeypatch.setattr("graph_db.source_service.MAX_FILE_BYTES", 32)

    response = await _get(source_client, "one::spans.py::café")
    assert response.status_code == 413, response.text
    assert response.json()["error"]["code"] == "too_large"
    assert b"Y" * 40 not in response.content


async def test_excerpt_shrinks_to_the_definition_before_refusing(
    source_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Context that would exceed the byte budget is dropped, not the symbol."""
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    monkeypatch.setattr(
        "graph_db.source_service.MAX_EXCERPT_BYTES", len(CAFE_TEXT.encode())
    )

    fitted = await _get(source_client, "one::spans.py::café", context_lines=1)
    assert fitted.status_code == 200, fitted.text
    assert fitted.json()["text"] == CAFE_TEXT
    assert fitted.json()["excerpt"]["start_byte"] == 31

    monkeypatch.setattr("graph_db.source_service.MAX_EXCERPT_BYTES", 10)
    refused = await _get(source_client, "one::spans.py::café", context_lines=0)
    assert refused.status_code == 413
    assert refused.json()["error"]["code"] == "too_large"
    assert "return inner()" not in refused.text


async def test_invalid_utf8_with_a_matching_hash_is_unsupported(
    source_client: Neo4jClient, tmp_path: Path
) -> None:
    root = tmp_path / "proj"
    _write_project(root)
    await _index(source_client, root, "one")
    raw = b"def bad(\xff):\n    return None\n"
    (root / "spans.py").write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    await source_client.execute_query(
        "MATCH (m:Module {id: $id}) SET m.content_hash = $hash",
        {"id": "one::spans.py", "hash": digest},
    )

    response = await _get(source_client, "one::spans.py")
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "unsupported"
    assert "text" not in response.json()["error"]


async def test_concurrent_reindex_does_not_mix_revisions_in_source_excerpt(
    source_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full reindex between node read and revision read must not mix spans."""
    root = tmp_path / "proj"
    v1 = b"def f():\n    return 1\n"
    v2 = b"# inserted\ndef f():\n    return 2\n"
    _write_project(root, v1)
    await _index(source_client, root, "p")

    node_id = "p::spans.py::f"
    interleaved = False
    original_get_node = source_client.get_node_by_id

    async def interleave_once(target_id: str) -> dict[str, Any] | None:
        nonlocal interleaved
        row = await original_get_node(target_id)
        if not interleaved and target_id == node_id:
            interleaved = True
            monkeypatch.setattr(source_client, "get_node_by_id", original_get_node)
            _write_project(root, v2)
            await _index(source_client, root, "p")
        return row

    monkeypatch.setattr(source_client, "get_node_by_id", interleave_once)
    response = await _get(source_client, node_id)

    assert interleaved is True
    assert response.headers["cache-control"] == "no-store"
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["revision"] == 2
    assert body["content_hash"] == hashlib.sha256(v2).hexdigest()
    assert body["definition"] == {
        "start_line": 2,
        "start_column": 0,
        "end_line": 3,
        "end_column": 12,
        "start_byte": 11,
        "end_byte": 32,
    }
    assert body["excerpt"] == body["definition"]
    assert body["text"] == "def f():\n    return 2"
    assert body["selection_start"] == 0
    assert body["selection_end"] == 21

    fresh = await _get(source_client, node_id, expected_revision=2)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json() == body


async def test_concurrent_reindex_conflicts_when_expected_revision_is_pinned(
    source_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit expected_revision=1 must conflict if revision 2 commits mid-read."""
    root = tmp_path / "proj"
    v1 = b"def f():\n    return 1\n"
    v2 = b"# inserted\ndef f():\n    return 2\n"
    _write_project(root, v1)
    await _index(source_client, root, "p")

    node_id = "p::spans.py::f"
    interleaved = False
    original_get_node = source_client.get_node_by_id

    async def interleave_once(target_id: str) -> dict[str, Any] | None:
        nonlocal interleaved
        row = await original_get_node(target_id)
        if not interleaved and target_id == node_id:
            interleaved = True
            monkeypatch.setattr(source_client, "get_node_by_id", original_get_node)
            _write_project(root, v2)
            await _index(source_client, root, "p")
        return row

    monkeypatch.setattr(source_client, "get_node_by_id", interleave_once)
    response = await _get(source_client, node_id, expected_revision=1)

    assert interleaved is True
    assert response.status_code == 409, response.text
    assert response.headers["cache-control"] == "no-store"
    error = response.json()["error"]
    assert error["code"] == "revision_conflict"
    assert error["retryable"] is True
    assert error["revision"] == 2
    assert "return 2" not in response.text


async def test_concurrent_removal_and_multibyte_prefix_are_coherent(
    source_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent symbol removal and mid-UTF-8 byte shifts must not mix or raise 500."""
    root = tmp_path / "proj"
    v1 = b"def f():\n    pass\n"  # [0, 17)
    v2_multibyte = "# 🚀🚀🚀🚀\ndef f():\n    return 2\n".encode()
    # Confirm v1's end_byte=17 would land inside the 4th 4-byte rocket (bytes 14..18).
    assert len("# 🚀🚀🚀🚀\n".encode()) == 19
    _write_project(root, v1)
    await _index(source_client, root, "p")

    node_id = "p::spans.py::f"
    original_get_node = source_client.get_node_by_id
    step = 0

    async def interleave_multibyte(target_id: str) -> dict[str, Any] | None:
        nonlocal step
        row = await original_get_node(target_id)
        if step == 0 and target_id == node_id:
            step = 1
            monkeypatch.setattr(source_client, "get_node_by_id", original_get_node)
            _write_project(root, v2_multibyte)
            await _index(source_client, root, "p")
        return row

    monkeypatch.setattr(source_client, "get_node_by_id", interleave_multibyte)
    mb_resp = await _get(source_client, node_id)

    assert step == 1
    assert mb_resp.status_code == 200, mb_resp.text
    mb_body = mb_resp.json()
    assert mb_body["revision"] == 2
    assert mb_body["content_hash"] == hashlib.sha256(v2_multibyte).hexdigest()
    assert mb_body["definition"]["start_byte"] == 19
    assert mb_body["definition"]["end_byte"] == 40
    assert mb_body["text"] == "def f():\n    return 2"

    # Now exercise concurrent removal of the symbol while reading.
    removed = False

    async def interleave_removal(target_id: str) -> dict[str, Any] | None:
        nonlocal removed
        row = await original_get_node(target_id)
        if not removed and target_id == node_id:
            removed = True
            monkeypatch.setattr(source_client, "get_node_by_id", original_get_node)
            _write_project(root, b"x = 1\n")
            await _index(source_client, root, "p")
        return row

    monkeypatch.setattr(source_client, "get_node_by_id", interleave_removal)
    del_resp = await _get(source_client, node_id)

    assert removed is True
    assert del_resp.status_code == 404, del_resp.text
    assert del_resp.headers["cache-control"] == "no-store"
    assert del_resp.json()["error"]["code"] == "not_found"


async def test_repeated_concurrent_commits_stop_at_retry_bound(
    source_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sustained commits return retryable 409 after MAX_CONSISTENCY_ATTEMPTS."""
    from graph_db.source_service import MAX_CONSISTENCY_ATTEMPTS

    root = tmp_path / "proj"
    _write_project(root, b"def f():\n    return 0\n")
    await _index(source_client, root, "p")

    node_id = "p::spans.py::f"
    original_get_node = source_client.get_node_by_id
    attempts = 0

    async def keep_changing(target_id: str) -> dict[str, Any] | None:
        nonlocal attempts
        row = await original_get_node(target_id)
        if target_id == node_id:
            attempts += 1
            _write_project(root, f"def f():\n    return {attempts}\n".encode())
            await _index(source_client, root, "p")
        return row

    monkeypatch.setattr(source_client, "get_node_by_id", keep_changing)
    response = await _get(source_client, node_id)

    assert attempts == MAX_CONSISTENCY_ATTEMPTS
    assert response.status_code == 409, response.text
    assert response.headers["cache-control"] == "no-store"
    error = response.json()["error"]
    assert error["code"] == "revision_conflict"
    assert error["retryable"] is True
    assert error["revision"] == 1 + MAX_CONSISTENCY_ATTEMPTS
    assert "return " not in response.text


async def test_stale_disk_bytes_caught_by_concurrent_reindex_retry(
    source_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale disk bytes without reindex give 409 stale_source; concurrent reindex retries cleanly."""
    root = tmp_path / "proj"
    v1 = b"def f():\n    return 1\n"
    v2 = b"# inserted\ndef f():\n    return 2\n"
    _write_project(root, v1)
    await _index(source_client, root, "p")

    node_id = "p::spans.py::f"
    # Modify disk without reindexing -> genuine 409 stale_source
    _write_project(root, v2)
    stale = await _get(source_client, node_id)
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "stale_source"

    # With disk already stale (v2) while DB is at rev 1, if a concurrent reindex
    # commits rev 2 while reading the file, the torn stale_source is discarded
    # and the retry returns the coherent rev 2 excerpt.
    from graph_db import source_service

    original_read_file = source_service._read_indexed_file
    interleaved = False

    async def reindex_during_disk_read(
        root_raw: str, relative_path: str, node_id: str
    ) -> bytes:
        nonlocal interleaved
        data = await original_read_file(root_raw, relative_path, node_id)
        if not interleaved and node_id == "p::spans.py::f":
            interleaved = True
            monkeypatch.setattr(source_service, "_read_indexed_file", original_read_file)
            await _index(source_client, root, "p")
        return data

    monkeypatch.setattr(source_service, "_read_indexed_file", reindex_during_disk_read)
    recovered = await _get(source_client, node_id)

    assert interleaved is True
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["revision"] == 2
    assert recovered.json()["text"] == "def f():\n    return 2"
