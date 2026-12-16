"""Exact source ranges persisted from a real parse into Neo4j."""

import hashlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import BackgroundTasks

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from tests.conftest import NEO4J_IT_PASSWORD
from utils.config import get_settings

# CRLF file, no trailing newline. Offsets are UTF-8 bytes counted by hand.
# Columns are 0-indexed byte columns. Ends are exclusive. A decorated
# function's span starts at the first decorator; line_number stays on `def`.
SPANS_SOURCE = (
    "# 🚀 marker\r\n"
    'NAME = "café"\r\n'
    "@wrap\r\n"
    "def café(\r\n"
    "\tname: str\r\n"
    ") -> str:\r\n"
    "    def inner():\r\n"
    "        return NAME\r\n"
    "    return inner()"
).encode()

# LF file, no trailing newline. The class span starts at @deco.
CLASS_SOURCE = (
    b"@deco\n"
    b"class Box:\n"
    b"    value = 1\n"
    b"    def read(self) -> int:\n"
    b"        return self.value"
)

PACKAGE_SOURCE = b"def marker() -> None:\n    return None\n"

RANGE_FIELDS = (
    "module_id",
    "relative_path",
    "start_line",
    "start_column",
    "end_line",
    "end_column",
    "start_byte",
    "end_byte",
    "line_number",
)


def _span(
    *,
    module_id: str,
    relative_path: str,
    start_line: int,
    start_column: int,
    end_line: int,
    end_column: int,
    start_byte: int,
    end_byte: int,
    line_number: int | None,
) -> dict[str, Any]:
    return {
        "module_id": module_id,
        "relative_path": relative_path,
        "start_line": start_line,
        "start_column": start_column,
        "end_line": end_line,
        "end_column": end_column,
        "start_byte": start_byte,
        "end_byte": end_byte,
        "line_number": line_number,
    }


EXPECTED: dict[str, dict[str, Any]] = {
    "one::spans.py": _span(
        module_id="one::spans.py",
        relative_path="spans.py",
        start_line=1,
        start_column=0,
        end_line=9,
        end_column=18,
        start_byte=0,
        end_byte=130,
        line_number=None,
    ),
    "one::spans.py::NAME": _span(
        module_id="one::spans.py",
        relative_path="spans.py",
        start_line=2,
        start_column=0,
        end_line=2,
        end_column=14,
        start_byte=15,
        end_byte=29,
        line_number=2,
    ),
    "one::spans.py::café": _span(
        module_id="one::spans.py",
        relative_path="spans.py",
        start_line=3,
        start_column=0,
        end_line=9,
        end_column=18,
        start_byte=31,
        end_byte=130,
        line_number=4,
    ),
    "one::spans.py::café::inner": _span(
        module_id="one::spans.py",
        relative_path="spans.py",
        start_line=7,
        start_column=4,
        end_line=8,
        end_column=19,
        start_byte=77,
        end_byte=110,
        line_number=7,
    ),
    "one::klass.py": _span(
        module_id="one::klass.py",
        relative_path="klass.py",
        start_line=1,
        start_column=0,
        end_line=5,
        end_column=25,
        start_byte=0,
        end_byte=83,
        line_number=None,
    ),
    "one::klass.py::Box": _span(
        module_id="one::klass.py",
        relative_path="klass.py",
        start_line=1,
        start_column=0,
        end_line=5,
        end_column=25,
        start_byte=0,
        end_byte=83,
        line_number=2,
    ),
    "one::klass.py::Box::value": _span(
        module_id="one::klass.py",
        relative_path="klass.py",
        start_line=3,
        start_column=4,
        end_line=3,
        end_column=13,
        start_byte=21,
        end_byte=30,
        line_number=3,
    ),
    "one::klass.py::Box::read": _span(
        module_id="one::klass.py",
        relative_path="klass.py",
        start_line=4,
        start_column=4,
        end_line=5,
        end_column=25,
        start_byte=35,
        end_byte=83,
        line_number=4,
    ),
    "one::pkg/__init__.py": _span(
        module_id="one::pkg/__init__.py",
        relative_path="pkg/__init__.py",
        start_line=1,
        start_column=0,
        end_line=3,
        end_column=0,
        start_byte=0,
        end_byte=38,
        line_number=None,
    ),
    "one::pkg/__init__.py::marker": _span(
        module_id="one::pkg/__init__.py",
        relative_path="pkg/__init__.py",
        start_line=1,
        start_column=0,
        end_line=2,
        end_column=15,
        start_byte=0,
        end_byte=37,
        line_number=1,
    ),
}


@pytest.fixture()
async def range_client(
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


async def _range_row(db: Neo4jClient, node_id: str) -> dict[str, Any]:
    rows = await db.execute_query(
        """
        MATCH (n {id: $id})
        RETURN n.module_id AS module_id,
               n.relative_path AS relative_path,
               n.start_line AS start_line,
               n.start_column AS start_column,
               n.end_line AS end_line,
               n.end_column AS end_column,
               n.start_byte AS start_byte,
               n.end_byte AS end_byte,
               n.line_number AS line_number
        """,
        {"id": node_id},
    )
    assert rows, node_id
    return {field: rows[0][field] for field in RANGE_FIELDS}


async def test_indexed_symbols_keep_hand_counted_ranges(
    range_client: Neo4jClient, tmp_path: Path
) -> None:
    """Classes, functions, methods, and variables keep exact file spans.

    Decorators are inside the span. line_number stays on the def or class
    line. Packages have no range. Paths are project-relative POSIX paths.
    """
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "spans.py").write_bytes(SPANS_SOURCE)
    (root / "klass.py").write_bytes(CLASS_SOURCE)
    (root / "pkg" / "__init__.py").write_bytes(PACKAGE_SOURCE)

    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project="one"),
        BackgroundTasks(),
        range_client,
    )

    module = await range_client.execute_query(
        "MATCH (m:Module {id: $id}) RETURN m.content_hash AS content_hash, m.path AS path",
        {"id": "one::spans.py"},
    )
    assert module[0]["content_hash"] == hashlib.sha256(SPANS_SOURCE).hexdigest()

    for node_id, expected in EXPECTED.items():
        assert await _range_row(range_client, node_id) == expected

    package = await _range_row(range_client, "one::pkg")
    assert package == dict.fromkeys(RANGE_FIELDS)

    # The stored bytes slice out the decorated function, including @wrap.
    assert SPANS_SOURCE[31:130].startswith(b"@wrap\r\n")
    assert SPANS_SOURCE[31:130].rstrip(b"\r\n").endswith(b"return inner()")


async def test_incremental_edit_updates_only_that_project(
    range_client: Neo4jClient, tmp_path: Path
) -> None:
    """An edit moves the stored span. Another project's ranges stay put."""
    root = tmp_path / "proj"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "spans.py").write_bytes(SPANS_SOURCE)
    (other / "other.py").write_bytes(b"def other() -> int:\n    return 1\n")

    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project="one"),
        BackgroundTasks(),
        range_client,
    )
    await graph.parse_codebase(
        graph.ParseRequest(path=str(other), project="two"),
        BackgroundTasks(),
        range_client,
    )
    before = await _range_row(range_client, "two::other.py::other")
    before_revision = await range_client.get_project_revision("two")

    edited = SPANS_SOURCE + "  # é".encode()
    (root / "spans.py").write_bytes(edited)
    await graph.apply_file_changes([root / "spans.py"], range_client)

    updated = await _range_row(range_client, "one::spans.py::café")
    assert updated["start_byte"] == 31
    assert updated["end_byte"] == 136
    assert updated["end_column"] == 24
    assert updated["line_number"] == 4
    assert edited[31:136].endswith("  # é".encode())
    module = await _range_row(range_client, "one::spans.py")
    assert module["end_byte"] == 136
    assert await _range_row(range_client, "two::other.py::other") == before
    assert await range_client.get_project_revision("two") == before_revision


async def test_reindex_fills_missing_ranges_without_touching_other_projects(
    range_client: Neo4jClient, tmp_path: Path
) -> None:
    """An older index with the same bytes gains ranges and keeps its revision."""
    root = tmp_path / "proj"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "spans.py").write_bytes(SPANS_SOURCE)
    (other / "other.py").write_bytes(b"def other() -> int:\n    return 1\n")

    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project="one"),
        BackgroundTasks(),
        range_client,
    )
    await graph.parse_codebase(
        graph.ParseRequest(path=str(other), project="two"),
        BackgroundTasks(),
        range_client,
    )
    revision = await range_client.get_project_revision("one")
    other_before = await _range_row(range_client, "two::other.py::other")
    await range_client.execute_query(
        """
        MATCH (n) WHERE n.id STARTS WITH 'one::'
        SET n.start_byte = null, n.end_byte = null,
            n.start_line = null, n.end_line = null
        """
    )
    assert (await _range_row(range_client, "one::spans.py::café"))["start_byte"] is None

    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project="one"),
        BackgroundTasks(),
        range_client,
    )

    restored = await _range_row(range_client, "one::spans.py::café")
    assert restored == EXPECTED["one::spans.py::café"]
    assert await range_client.get_project_revision("one") == revision
    assert await _range_row(range_client, "two::other.py::other") == other_before
