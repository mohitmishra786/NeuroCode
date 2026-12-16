"""Tests for Step 3: UTF-16 cursor position-to-symbol lookup endpoint."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import BackgroundTasks

import graph_db.ingest as ingest_mod
from api.dependencies import require_neo4j_client
from api.main import app
from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from graph_db.position_service import _line_spans, utf16_to_byte_offset
from tests.conftest import NEO4J_IT_PASSWORD
from utils.config import get_settings

RICH_CRLF_SOURCE = (
    '"""Header comment 🚀."""\r\n'
    "CONST = 1\r\n"
    "\r\n"
    "def wrap(fn):\r\n"
    "    return fn\r\n"
    "\r\n"
    "class Box:\r\n"
    "    @wrap\r\n"
    "    def café(\r\n"
    "\t    self,\r\n"
    "\t    label: str = '🚀',\r\n"
    "    ) -> str:\r\n"
    "        def inner():\r\n"
    "            return label\r\n"
    "        return inner()\r\n"
    "\r\n"
    "# trailing gap\r\n"
).encode()


@pytest.fixture()
async def pos_client(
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


async def _index(db: Neo4jClient, root: Path, project: str) -> None:
    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=project),
        BackgroundTasks(),
        db,
    )


async def _lookup(db: Neo4jClient, **params: Any) -> httpx.Response:
    app.dependency_overrides[require_neo4j_client] = lambda: db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        return await http.get("/graph/symbol-at-position", params=params)


async def test_symbol_at_position_crlf_tabs_decorators_nested_and_unicode(
    pos_client: Neo4jClient, tmp_path: Path
) -> None:
    """Resolve CRLF/tabs/decorators/methods/nested functions/variables/gaps with UTF-16 ranges."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "sample.py").write_bytes(RICH_CRLF_SOURCE)
    (root / "only_comments.py").write_bytes(b"# no defs here\nvalue = 0 if False else None\n")
    (root / "no_defs.py").write_bytes(b"# pure comment file\n")
    (root / "empty.py").write_bytes(b"")
    await _index(pos_client, root, "proj")

    # Project listing exposes published revision=1
    app.dependency_overrides[require_neo4j_client] = lambda: pos_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        proj_resp = await http.get("/graph/projects")
        assert proj_resp.status_code == 200
        assert proj_resp.json()["projects"][0]["revision"] == 1
        assert "/graph/symbol-at-position" in app.openapi()["paths"]

    # Line 1 ("CONST = 1") -> Variable
    r_var = await _lookup(pos_client, project="proj", relative_path="sample.py", line=1, character=0)
    assert r_var.status_code == 200, r_var.text
    b_var = r_var.json()
    assert b_var["node_id"] == "proj::sample.py::CONST"
    assert b_var["kind"] == "variable"
    assert b_var["position_units"] == "utf16_code_units"
    assert b_var["matched_by"] == "definition"

    # Line 2 (blank gap between CONST and def wrap) -> falls back to Module
    r_gap = await _lookup(pos_client, project="proj", relative_path="sample.py", line=2, character=0)
    assert r_gap.status_code == 200
    assert r_gap.json()["node_id"] == "proj::sample.py"
    assert r_gap.json()["kind"] == "module"
    assert r_gap.json()["matched_by"] == "module"

    # Line 7 ("    @wrap" decorator line, col 4) -> selects decorated method Box.café
    r_dec = await _lookup(pos_client, project="proj", relative_path="sample.py", line=7, character=4)
    assert r_dec.status_code == 200
    assert r_dec.json()["node_id"] == "proj::sample.py::Box::café"
    assert r_dec.json()["kind"] == "method"
    assert r_dec.json()["qualified_name"] == "sample.Box.café"

    # Line 10 ("\t    label: str = '🚀',"): non-BMP emoji at end still inside Box.café (tab = 1 char)
    r_tab = await _lookup(pos_client, project="proj", relative_path="sample.py", line=10, character=1)
    assert r_tab.status_code == 200
    assert r_tab.json()["node_id"] == "proj::sample.py::Box::café"

    # Line 13 ("            return label") -> innermost nested function inner
    r_inner = await _lookup(
        pos_client, project="proj", relative_path="sample.py", line=13, character=14
    )
    assert r_inner.status_code == 200
    b_inner = r_inner.json()
    assert b_inner["node_id"] == "proj::sample.py::Box::café::inner"
    assert b_inner["kind"] == "function"
    assert b_inner["matched_by"] == "definition"

    # Exclusive end of inner -> should NOT match inner; falls out to enclosing method Box.café
    end_pos = b_inner["selection_range"]["end"]
    r_excl = await _lookup(
        pos_client,
        project="proj",
        relative_path="sample.py",
        line=end_pos["line"],
        character=end_pos["character"],
    )
    assert r_excl.status_code == 200
    assert r_excl.json()["node_id"] == "proj::sample.py::Box::café"

    # Exclusive end of Box (past class) -> line 16 comment -> Module fallback
    r_tail = await _lookup(
        pos_client, project="proj", relative_path="sample.py", line=16, character=2
    )
    assert r_tail.status_code == 200
    assert r_tail.json()["node_id"] == "proj::sample.py"
    assert r_tail.json()["matched_by"] == "module"

    # File with zero definitions and 0-byte empty file -> Module fallback
    r_nodefs = await _lookup(
        pos_client, project="proj", relative_path="no_defs.py", line=0, character=2
    )
    assert r_nodefs.status_code == 200
    assert r_nodefs.json()["node_id"] == "proj::no_defs.py"
    assert r_nodefs.json()["matched_by"] == "module"

    r_empty = await _lookup(
        pos_client, project="proj", relative_path="empty.py", line=0, character=0
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["node_id"] == "proj::empty.py"
    assert r_empty.json()["matched_by"] == "module"


def test_utf16_surrogate_and_non_bmp_byte_math() -> None:
    """Verify exact UTF-16 code unit arithmetic on non-BMP text and mid-surrogate rejection."""
    raw = "x = '🚀'\ndef go(): pass\n".encode()
    # Line 0 is "x = '🚀'" (5 UTF-16 before 🚀, 🚀 takes units 5..7, closing ' at 7)
    spans = _line_spans(raw)
    assert spans[0] == (0, 10)  # '🚀' is 4 UTF-8 bytes
    assert utf16_to_byte_offset(raw, 0, 7, node_id="m") == 9
    assert utf16_to_byte_offset(raw, 0, 8, node_id="m") == 10
    with pytest.raises(Exception) as exc:
        utf16_to_byte_offset(raw, 0, 6, node_id="m")  # mid-surrogate pair!
    assert "surrogate" in str(exc.value).lower()


async def test_symbol_at_position_invalid_coords_outside_root_stale_and_projects(
    pos_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate errors, duplicate paths in slashed projects, outside-root refusal, and consistency."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    secret = tmp_path / "secret.py"
    secret.write_bytes(b"SECRET = 1\n")

    for r, body in (
        (repo_a, b"def dup():\n    return 'a'\n"),
        (repo_b, b"def dup():\n    return 'b'\n"),
    ):
        (r / "pkg").mkdir(parents=True)
        (r / "pkg" / "__init__.py").write_bytes(b"")
        (r / "pkg" / "mod.py").write_bytes(body)

    outside_link = repo_a / "pkg" / "link.py"
    outside_link.symlink_to(secret)

    # Project key containing slashes + duplicate relative path across two projects
    await _index(pos_client, repo_a, "org/team/repo")
    await _index(pos_client, repo_b, "other")

    res_a = await _lookup(
        pos_client,
        project="org/team/repo",
        relative_path="pkg/mod.py",
        line=1,
        character=4,
    )
    res_b = await _lookup(
        pos_client, project="other", relative_path="pkg/mod.py", line=1, character=4
    )
    assert res_a.status_code == 200 and res_a.json()["node_id"] == "org/team/repo::pkg/mod.py::dup"
    assert res_b.status_code == 200 and res_b.json()["node_id"] == "other::pkg/mod.py::dup"

    # Invalid coordinates
    r_bad_line = await _lookup(
        pos_client, project="other", relative_path="pkg/mod.py", line=99, character=0
    )
    assert r_bad_line.status_code == 422
    assert r_bad_line.headers.get("cache-control") == "no-store"
    assert r_bad_line.json()["error"]["code"] == "invalid_position"

    r_bad_char = await _lookup(
        pos_client, project="other", relative_path="pkg/mod.py", line=0, character=99
    )
    assert r_bad_char.status_code == 422
    assert r_bad_char.json()["error"]["code"] == "invalid_position"

    # Outside root paths & symlink escape
    r_rel_escape = await _lookup(
        pos_client, project="org/team/repo", relative_path="../secret.py", line=0, character=0
    )
    assert r_rel_escape.status_code == 403
    assert r_rel_escape.json()["error"]["code"] == "outside_root"

    r_symlink = await _lookup(
        pos_client, project="org/team/repo", relative_path="pkg/link.py", line=0, character=0
    )
    assert r_symlink.status_code in (403, 404)

    # Unindexed project & unindexed file
    r_no_proj = await _lookup(
        pos_client, project="missing", relative_path="pkg/mod.py", line=0, character=0
    )
    assert r_no_proj.status_code == 404
    assert r_no_proj.json()["error"]["code"] == "project_not_found"

    r_no_file = await _lookup(
        pos_client, project="other", relative_path="pkg/nope.py", line=0, character=0
    )
    assert r_no_file.status_code == 404
    assert r_no_file.json()["error"]["code"] == "not_found"

    # Stale disk bytes vs indexed content_hash -> 409 stale_source
    (repo_b / "pkg" / "mod.py").write_bytes(b"def dup():\n    return 'dirty'\n")
    r_stale = await _lookup(
        pos_client, project="other", relative_path="pkg/mod.py", line=1, character=4
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["error"]["code"] == "stale_source"
    assert r_stale.json()["error"]["retryable"] is True

    # Expected revision conflict
    r_rev_conflict = await _lookup(
        pos_client,
        project="org/team/repo",
        relative_path="pkg/mod.py",
        line=1,
        character=4,
        expected_revision=999,
    )
    assert r_rev_conflict.status_code == 409
    assert r_rev_conflict.json()["error"]["code"] == "revision_conflict"

    # Unpublished staged project -> 404 project_not_found
    staged = tmp_path / "staged"
    staged.mkdir()
    for name in ("a.py", "b.py"):
        (staged / name).write_bytes(b"def f(): return 1\n")
    monkeypatch.setattr(ingest_mod, "_CHUNKED_MODULE_LIMIT", 1)
    monkeypatch.setattr(ingest_mod, "_INGEST_MODULE_CHUNK", 1)
    orig_nodes = pos_client.bulk_create_nodes
    calls = 0

    async def cancel_2nd(mods: list[Any]) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError("stop before pub")
        return await orig_nodes(mods)

    monkeypatch.setattr(pos_client, "bulk_create_nodes", cancel_2nd)
    # Pause cleanup so staged records remain persisted as unpublished
    async def keep_staged(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(pos_client, "cleanup_staged_project", keep_staged)
    with pytest.raises(asyncio.CancelledError):
        await _index(pos_client, staged, "staged")
    r_unpub = await _lookup(
        pos_client, project="staged", relative_path="a.py", line=0, character=0
    )
    assert r_unpub.status_code == 404
    assert r_unpub.json()["error"]["code"] == "project_not_found"


async def test_symbol_at_position_retries_revision_change_consistently(
    pos_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a concurrent reindex advances revision mid-lookup, retry returns coherent rev 2."""
    root = tmp_path / "race"
    root.mkdir()
    mod_path = root / "m.py"
    mod_path.write_bytes(b"def target():\n    return 1\n")
    await _index(pos_client, root, "race")

    orig_spans = pos_client.get_file_symbol_spans
    interleaved = False

    async def interleave_once(project_key: str, relative_path: str) -> dict[str, Any] | None:
        nonlocal interleaved
        res = await orig_spans(project_key, relative_path)
        if not interleaved:
            interleaved = True
            mod_path.write_bytes(b"# shifted\ndef target():\n    return 2\n")
            await graph.apply_file_changes([mod_path], pos_client)
        return res

    monkeypatch.setattr(pos_client, "get_file_symbol_spans", interleave_once)
    resp = await _lookup(pos_client, project="race", relative_path="m.py", line=2, character=4)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["revision"] == 2
    assert body["selection_range"]["start"]["line"] == 1
