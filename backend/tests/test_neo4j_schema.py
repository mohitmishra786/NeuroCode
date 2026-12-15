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
