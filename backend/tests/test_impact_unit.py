"""Unit tests for ImpactAnalysisService and HTTP impact routes."""

from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from api.dependencies import require_neo4j_client
from api.main import app
from graph_db.impact_service import (
    ImpactAnalysisService,
    ImpactValidationError,
    is_potential_test_node,
    parse_relationship_filter,
)
from graph_db.neo4j_client import StaleReadError


class _FakeImpactClient:
    """Minimal read-only fake for ImpactAnalysisService unit tests."""

    def __init__(
        self,
        nodes: dict[str, dict[str, Any]],
        structural_edges: list[tuple[str, str, str]] | None = None,
        dep_edges: list[tuple[str, str, str]] | None = None,
        revision: int = 3,
    ) -> None:
        self.nodes = nodes
        self.structural_edges = structural_edges or []
        self.dep_edges = dep_edges or []
        self.revision = revision

    @asynccontextmanager
    async def graph_read(self) -> Any:
        yield

    @asynccontextmanager
    async def graph_read_checked(self, project_key: str) -> Any:
        async with self.graph_read():
            revision = await self.get_project_revision(project_key)
            try:
                yield revision
            except StaleReadError:
                raise
            except Exception as exc:
                if await self.get_project_revision(project_key) != revision:
                    raise StaleReadError(project_key) from exc
                raise
            else:
                if await self.get_project_revision(project_key) != revision:
                    raise StaleReadError(project_key)

    async def get_impact_node(self, node_id: str) -> dict[str, Any] | None:
        return self.nodes.get(node_id)

    async def get_project_revision(self, project_key: str) -> int:
        return self.revision

    async def get_structural_children_frontier(
        self, frontier_ids: list[str], project_key: str, limit: int = 2000
    ) -> list[dict[str, Any]]:
        prefix = f"{project_key}::"
        rows = [
            {
                "source_id": s,
                "target_id": t,
                "rel_type": r,
                "labels": self.nodes.get(t, {}).get("labels", []),
            }
            for s, t, r in self.structural_edges
            if s in frontier_ids and t.startswith(prefix)
        ]
        rows.sort(key=lambda row: (row["source_id"], row["target_id"], row["rel_type"]))
        return rows[:limit]

    async def get_dependency_frontier(
        self,
        frontier_ids: list[str],
        visited_ids: list[str],
        project_key: str,
        rel_types: list[str],
        direction: str,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        prefix = f"{project_key}::"
        rows: list[dict[str, Any]] = []
        for src, dst, rtype in self.dep_edges:
            if rtype not in rel_types:
                continue
            if direction == "incoming":
                if dst not in frontier_ids or not src.startswith(prefix) or src in visited_ids:
                    continue
                node = self.nodes[src]
                rows.append(
                    {
                        "node_id": src,
                        "name": node["name"],
                        "labels": node["labels"],
                        "qualified_name": node.get("qualified_name"),
                        "path": node.get("path"),
                        "line_number": node.get("line_number"),
                        "source_id": src,
                        "target_id": dst,
                        "rel_type": rtype,
                        "via_id": dst,
                    }
                )
            else:
                if src not in frontier_ids or not dst.startswith(prefix) or dst in visited_ids:
                    continue
                node = self.nodes[dst]
                rows.append(
                    {
                        "node_id": dst,
                        "name": node["name"],
                        "labels": node["labels"],
                        "qualified_name": node.get("qualified_name"),
                        "path": node.get("path"),
                        "line_number": node.get("line_number"),
                        "source_id": src,
                        "target_id": dst,
                        "rel_type": rtype,
                        "via_id": src,
                    }
                )
        rows.sort(key=lambda r: (r["node_id"], r["rel_type"], r["via_id"]))
        return rows[:limit]


def test_parse_relationship_filter() -> None:
    assert parse_relationship_filter(None) == ["CALLS", "IMPORTS", "INHERITS"]
    assert parse_relationship_filter("calls") == ["CALLS"]
    assert parse_relationship_filter("imports, calls") == ["CALLS", "IMPORTS"]

    for bad in ("", "  ", "CALLS,", "CONTAINS", "CALLS,DEFINES", "INSTANTIATES"):
        with pytest.raises(ImpactValidationError):
            parse_relationship_filter(bad)


def test_is_potential_test_node_heuristic() -> None:
    assert is_potential_test_node("p::tests/test_svc.py::test_a", "test_a", "function")
    assert is_potential_test_node("p::svc_test.py::test_b", "test_b", "function")
    assert is_potential_test_node("p::tests/test_svc.py", "test_svc", "module")
    assert is_potential_test_node("p::tests/test_svc.py::TestApi", "TestApi", "class")
    assert not is_potential_test_node("p::tests/helpers.py::build", "build", "function")
    assert not is_potential_test_node("p::service.py::test_helper", "test_helper", "function")


async def test_truncation_flag_when_traversal_cap_hit() -> None:
    nodes: dict[str, dict[str, Any]] = {
        "p::target.py::fn": {
            "id": "p::target.py::fn",
            "name": "fn",
            "labels": ["Function"],
            "qualified_name": "target.fn",
            "line_number": 1,
        }
    }
    edges: list[tuple[str, str, str]] = []
    for idx in range(5):
        nid = f"p::c{idx}.py::caller"
        nodes[nid] = {
            "id": nid,
            "name": "caller",
            "labels": ["Function"],
            "qualified_name": f"c{idx}.caller",
            "line_number": idx + 1,
        }
        edges.append((nid, "p::target.py::fn", "CALLS"))

    fake = _FakeImpactClient(nodes=nodes, dep_edges=edges, revision=4)
    bounded_service = ImpactAnalysisService(max_traversal_nodes=3, max_step_edges=100)
    result = await bounded_service.analyze_impact(
        fake,  # type: ignore[arg-type]
        "p::target.py::fn",
        relationships="CALLS",
    )
    assert result.truncated is True
    assert result.revision == 4
    assert len(result.incoming) == 2


async def test_http_routes_handle_slashed_ids_and_validation_errors() -> None:
    nodes: dict[str, dict[str, Any]] = {
        "github.com/org/repo::pkg/sub/mod.py::Cls::fn": {
            "id": "github.com/org/repo::pkg/sub/mod.py::Cls::fn",
            "name": "fn",
            "labels": ["Function"],
            "qualified_name": "pkg.sub.mod.Cls.fn",
            "line_number": None,
        },
        "github.com/org/repo::pkg/sub/caller.py::run": {
            "id": "github.com/org/repo::pkg/sub/caller.py::run",
            "name": "run",
            "labels": ["Function"],
            "qualified_name": "pkg.sub.caller.run",
            "line_number": 12,
        },
        "other::mod.py::x": {
            "id": "other::mod.py::x",
            "name": "x",
            "labels": ["Function"],
            "qualified_name": "mod.x",
            "line_number": 3,
        },
        "github.com/org/repo": {
            "id": "github.com/org/repo",
            "name": "repo",
            "labels": ["Project"],
        },
    }
    edges = [
        (
            "github.com/org/repo::pkg/sub/caller.py::run",
            "github.com/org/repo::pkg/sub/mod.py::Cls::fn",
            "CALLS",
        )
    ]
    fake = _FakeImpactClient(nodes=nodes, dep_edges=edges, revision=7)
    app.dependency_overrides[require_neo4j_client] = lambda: fake
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            target = "github.com/org/repo::pkg/sub/mod.py::Cls::fn"
            caller = "github.com/org/repo::pkg/sub/caller.py::run"

            resp = await http.get(f"/graph/impact/{target}")
            assert resp.status_code == 200
            body = resp.json()
            assert body["project"] == "github.com/org/repo"
            assert body["revision"] == 7
            assert body["node"]["line_number"] is None
            assert body["incoming"][0]["id"] == caller
            assert body["incoming"][0]["line_number"] == 12

            resp_callers = await http.get(f"/graph/callers/{target}")
            assert resp_callers.status_code == 200
            assert resp_callers.json()["max_depth"] == 1
            assert resp_callers.json()["callers"][0]["id"] == caller

            resp_callees = await http.get(f"/graph/callees/{caller}")
            assert resp_callees.status_code == 200
            assert resp_callees.json()["callees"][0]["id"] == target

            resp_path = await http.get(
                "/graph/dependency-path", params={"from": caller, "to": target}
            )
            assert resp_path.status_code == 200
            assert resp_path.json()["found"] is True
            assert resp_path.json()["depth"] == 1

            # Cross-project dependency path rejected with 400.
            cross = await http.get(
                "/graph/dependency-path",
                params={"from": caller, "to": "other::mod.py::x"},
            )
            assert cross.status_code == 400

            # Project mismatch rejected with 400.
            mismatch = await http.get(
                f"/graph/impact/{target}", params={"project": "other"}
            )
            assert mismatch.status_code == 400

            # Project node rejected with 400.
            proj_err = await http.get("/graph/impact/github.com/org/repo")
            assert proj_err.status_code == 400

            # Missing node returns 404.
            missing = await http.get("/graph/impact/github.com/org/repo::missing.py::f")
            assert missing.status_code == 404

            # Malformed relationship filter returns 400; invalid depth returns 422.
            bad_rel = await http.get(
                f"/graph/impact/{target}", params={"relationships": "CONTAINS"}
            )
            assert bad_rel.status_code == 400
            bad_depth = await http.get(
                f"/graph/impact/{target}", params={"max_depth": 11}
            )
            assert bad_depth.status_code == 422
    finally:
        app.dependency_overrides.clear()


class _RacingRevisionClient(_FakeImpactClient):
    """Every revision read observes a newer commit."""

    async def get_project_revision(self, project_key: str) -> int:
        self.revision += 1
        return self.revision


async def test_http_impact_is_retryable_when_revision_never_stabilizes() -> None:
    nodes = {
        "p::target.py::fn": {
            "id": "p::target.py::fn",
            "name": "fn",
            "labels": ["Function"],
            "qualified_name": "target.fn",
            "line_number": 1,
        }
    }
    fake = _RacingRevisionClient(nodes=nodes, revision=0)
    app.dependency_overrides[require_neo4j_client] = lambda: fake
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            target = "p::target.py::fn"
            routes = [
                f"/graph/impact/{target}",
                f"/graph/callers/{target}",
                f"/graph/callees/{target}",
                f"/graph/affected-tests/{target}",
            ]
            for route in routes:
                resp = await http.get(route, params={"relationships": "CALLS"})
                assert resp.status_code == 409, route
                error = resp.json()["error"]
                assert error["retryable"] is True
                assert error["project"] == "p"
                assert "retry" in error["message"]
            same = await http.get(
                "/graph/dependency-path",
                params={"from": target, "to": target},
            )
            assert same.status_code == 409
            assert same.json()["error"]["retryable"] is True
    finally:
        app.dependency_overrides.clear()


async def test_phase5_analyze_impact_preserves_default_100_page_while_full_is_unpaged() -> None:
    nodes: dict[str, dict[str, Any]] = {
        "p::core.py::core": {
            "id": "p::core.py::core",
            "name": "core",
            "labels": ["Function"],
            "qualified_name": "core.core",
            "line_number": 1,
        }
    }
    edges: list[tuple[str, str, str]] = []
    for i in range(125):
        cid = f"p::tests/test_c.py::test_{i:03}"
        nodes[cid] = {
            "id": cid,
            "name": f"test_{i:03}",
            "labels": ["Function"],
            "qualified_name": f"tests.test_c.test_{i:03}",
            "line_number": i + 2,
        }
        edges.append((cid, "p::core.py::core", "CALLS"))

    fake = _FakeImpactClient(nodes=nodes, dep_edges=edges, revision=1)
    svc = ImpactAnalysisService()

    paged = await svc.analyze_impact(fake, "p::core.py::core", relationships="CALLS")  # type: ignore[arg-type]
    assert paged.limit == 100
    assert paged.offset == 0
    assert paged.total_incoming == 125
    assert len(paged.incoming) == 100
    assert len(paged.affected_tests) == 100
    assert paged.has_more_incoming is True
    assert paged.truncated is False

    full = await svc.analyze_impact_full(fake, "p::core.py::core", relationships="CALLS")  # type: ignore[arg-type]
    assert len(full.incoming) == 125
    assert len(full.affected_tests) == 125
    assert full.truncated is False
