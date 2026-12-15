"""Focused tests for Neo4j schema initialization and transient retries."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from neo4j.exceptions import TransientError

from graph_db.neo4j_client import Neo4jClient


@pytest.mark.asyncio
async def test_initialize_schema_retries_transient_index_failure() -> None:
    """Transient errors during index DDL (e.g. fulltext) must retry rather than skip."""
    client = Neo4jClient()
    attempts: dict[str, int] = {}
    succeeded: list[str] = []

    async def fake_execute_write(
        query: str,
        parameters: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        del parameters, timeout
        attempts[query] = attempts.get(query, 0) + 1
        if "node_name_search" in query and attempts[query] == 1:
            raise TransientError("schema lock busy")
        succeeded.append(query)
        return {}

    client.execute_write = AsyncMock(side_effect=fake_execute_write)  # type: ignore[method-assign]

    await client.initialize_schema()

    fulltext_stmts = [q for q in succeeded if "node_name_search" in q]
    assert len(fulltext_stmts) == 1
    assert attempts[fulltext_stmts[0]] == 2


@pytest.mark.asyncio
async def test_initialize_schema_ignores_already_exists_and_enterprise_only() -> None:
    """Equivalent/existing schema rules stay idempotent across restarts."""
    client = Neo4jClient()

    async def fake_execute_write(
        query: str,
        parameters: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        del parameters, timeout
        if "FULLTEXT" in query:
            raise RuntimeError("IndexAlreadyExists: node_name_search")
        if "REQUIRE" in query:
            raise RuntimeError("ConstraintAlreadyExists: already exists")
        return {}

    client.execute_write = AsyncMock(side_effect=fake_execute_write)  # type: ignore[method-assign]

    await client.initialize_schema()
    assert client.execute_write.await_count > 0


@pytest.mark.asyncio
async def test_bulk_writes_and_deletes_use_batched_label_indexed_queries() -> None:
    """Bulk node/edge writes and edge deletes must batch via UNWIND and labeled MATCH."""
    from pathlib import Path

    from parser.models import (
        ClassInfo,
        FunctionInfo,
        ModuleInfo,
        PackageInfo,
        Relationship,
        RelationshipType,
        SourceLocation,
    )

    client = Neo4jClient()
    queries: list[tuple[str, dict[str, Any]]] = []

    async def spy_execute_query(
        query: str,
        parameters: dict[str, Any] | None = None,
        retries: int = 3,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        del retries, timeout
        queries.append((query, parameters or {}))
        if "RETURN id, label" in query:
            return [
                {"id": "p::ext.py::helper", "label": "Function"},
            ]
        if "RETURN count(r) AS deleted" in query:
            return [{"deleted": len((parameters or {}).get("rows", []))}]
        return []

    client.execute_query = AsyncMock(side_effect=spy_execute_query)  # type: ignore[method-assign]
    tx_tok = client._tx_node_labels.set({})
    try:
        pkg = PackageInfo(
            id="p::pkg",
            name="pkg",
            qualified_name="pkg",
            path=Path("/repo/pkg"),
        )
        mods: list[ModuleInfo] = []
        rels: list[Relationship] = []
        for idx in range(25):
            mid = f"p::pkg/m{idx}.py"
            cls_id = f"{mid}::C"
            fn_id = f"{mid}::fn"
            loc = SourceLocation(line=1, column=0, end_line=2, end_column=1, start_byte=0, end_byte=10)
            cls = ClassInfo(id=cls_id, name="C", qualified_name=f"pkg.m{idx}.C", module_id=mid, relative_path=f"pkg/m{idx}.py", location=loc)
            fn = FunctionInfo(id=fn_id, name="fn", qualified_name=f"pkg.m{idx}.fn", module_id=mid, relative_path=f"pkg/m{idx}.py", location=loc)
            mods.append(
                ModuleInfo(
                    id=mid,
                    path=Path(f"/repo/pkg/m{idx}.py"),
                    relative_path=f"pkg/m{idx}.py",
                    name=f"m{idx}",
                    package="pkg",
                    classes=[cls],
                    functions=[fn],
                    location=loc,
                )
            )
            rels.append(Relationship(source_id=fn_id, target_id=cls_id, relationship_type=RelationshipType.USES))
            rels.append(Relationship(source_id=fn_id, target_id="p::ext.py::helper", relationship_type=RelationshipType.CALLS))

        await client.bulk_create_packages([pkg])
        created = await client.bulk_create_nodes(mods)
        rel_count = await client.bulk_create_relationships(rels)
        deleted = await client.bulk_delete_edges(
            [("p::pkg/m0.py::fn", "p::pkg/m0.py::C", "USES")]
        )
    finally:
        client._tx_node_labels.reset(tx_tok)

    assert created == 75
    assert rel_count == 50
    assert deleted == 1
    # 1 pkg + 3 node queries (Module, Class, Function) + 1 label resolve + 2 rel groups + 1 delete = 8 queries
    # instead of 1 + 75 + 50 + 1 = 127 per-entity queries.
    assert len(queries) == 8
    rel_queries = [q for q, _ in queries if "MERGE (source" in q or "DELETE r" in q]
    assert rel_queries
    for q in rel_queries:
        assert "MATCH (source:" in q or "MATCH (a:" in q
        assert "MATCH (target:" in q or "->(b:" in q
        assert "MATCH (source {id:" not in q


@pytest.mark.asyncio
async def test_point_lookups_and_incremental_queries_use_indexed_labels() -> None:
    """Point lookups, baseline slicing, and project edge scans must stay label-indexed."""
    client = Neo4jClient()
    seen_queries: list[str] = []

    async def spy_execute_query(
        query: str,
        parameters: dict[str, Any] | None = None,
        retries: int = 3,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        del parameters, retries, timeout
        seen_queries.append(query)
        return []

    client.execute_query = AsyncMock(side_effect=spy_execute_query)  # type: ignore[method-assign]

    await client.get_node_by_id("p::app.py::fn")
    await client.get_impact_node("p::app.py::fn")
    await client.get_module_baselines_by_ids("p", ["p::app.py"])
    await client.get_module_content_hashes("p")
    await client.list_project_edges("p")

    assert len(seen_queries) == 5
    for q in seen_queries:
        assert "MATCH (n {id:" not in q
        assert "MATCH (a)-[r]->(b)" not in q
    assert "UNWIND $module_ids" in seen_queries[2]
    assert "CONTAINS*1..4" not in seen_queries[3]
