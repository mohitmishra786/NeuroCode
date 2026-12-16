"""
Independent-review regression tests (Phase 4.5).

Each test reproduces one of the four integration failures found during the
independent review of commit 6e6b779:

1. Incremental updates silently lose outgoing dependency relationships
   when a changed module imports an unchanged module.
2. Multiple indexed projects cannot update independently (the most
   recently indexed project hijacks all updates).
3. Full reindexing retains deleted files (MERGE-only ingestion never
   reconciles obsolete entities).
4. Project-to-package CONTAINS relationships are missing (the project is
   linked to root packages before those packages are stored).

Run against a disposable Dockerized Neo4j (reuses the container fixture
from test_incremental_integration; skipped without Docker).
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import BackgroundTasks, HTTPException

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from tests.conftest import NEO4J_IT_PASSWORD
from tests.test_incremental_integration import _snapshot  # noqa: F401
from utils.config import get_settings


@pytest.fixture()
async def review_client(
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

def _make_chain_project(root: Path) -> None:
    """alpha.py -> gamma.py dependency chain (review reproduction)."""
    root.mkdir(parents=True)
    (root / "gamma.py").write_text("def helper() -> str:\n    return 'hello'\n")
    (root / "alpha.py").write_text(
        "from gamma import helper\n\n\n"
        "class Alpha:\n"
        "    def call_helper(self) -> str:\n"
        "        return helper()\n"
    )
    (root / "beta.py").write_text("def standalone() -> int:\n    return 1\n")

async def _edges_touching(client: Neo4jClient, prefix: str) -> set[tuple[str, str, str]]:
    """All edges whose source module id starts with ``prefix``."""
    edges = await client.execute_query(
        "MATCH (a)-[r]->(b) WHERE a.id STARTS WITH $prefix "
        "RETURN a.id as source, b.id as target, type(r) as type",
        {"prefix": prefix},
    )
    return {(e["source"], e["target"], e["type"]) for e in edges}

class TestTask1IncrementalDependencies:
    """P0: incremental relinking must preserve outgoing dependencies."""

    async def test_comment_only_edit_preserves_relationships(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t1"),
            BackgroundTasks(),
            review_client,
        )
        before = await _edges_touching(review_client, "t1::alpha.py")
        assert {
            ("t1::alpha.py", "t1::gamma.py", "IMPORTS"),
            ("t1::alpha.py", "t1::gamma.py::helper", "IMPORTS"),
            ("t1::alpha.py::Alpha::call_helper", "t1::gamma.py::helper", "CALLS"),
        } <= before

        # Comment-only edit to the importing module.
        alpha = root / "alpha.py"
        alpha.write_text(
            "# a brand new comment\n" + alpha.read_text()
        )
        response = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(alpha)]), review_client
        )
        assert response.status == "completed"

        after = await _edges_touching(review_client, "t1::alpha.py")
        assert before == after, (
            f"relationships lost during incremental update: "
            f"missing={before - after}, extra={after - before}"
        )

    async def test_callee_edit_preserves_caller_edges(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t1c"),
            BackgroundTasks(),
            review_client,
        )
        before = await _edges_touching(review_client, "t1c::alpha.py")

        # Modify the CALLEE; the unchanged caller's edges must survive.
        (root / "gamma.py").write_text(
            "def helper() -> str:\n    return 'changed'\n"
        )
        response = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(root / "gamma.py")]), review_client
        )
        assert response.status == "completed"
        after = await _edges_touching(review_client, "t1c::alpha.py")
        assert before == after

    async def test_added_import_resolves_existing_module(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        (root / "alpha.py").write_text("class Alpha:\n    def call_helper(self) -> str:\n        return 'x'\n")
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t1add"),
            BackgroundTasks(),
            review_client,
        )

        # Add an import + call to a module that exists but was never
        # imported by alpha before.
        (root / "alpha.py").write_text(
            "from gamma import helper\n\n\n"
            "class Alpha:\n"
            "    def call_helper(self) -> str:\n"
            "        return helper()\n"
        )
        response = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(root / "alpha.py")]), review_client
        )
        assert response.status == "completed"
        after = await _edges_touching(review_client, "t1add::alpha.py")
        assert ("t1add::alpha.py", "t1add::gamma.py", "IMPORTS") in after
        assert ("t1add::alpha.py", "t1add::gamma.py::helper", "IMPORTS") in after
        assert (
            "t1add::alpha.py::Alpha::call_helper",
            "t1add::gamma.py::helper",
            "CALLS",
        ) in after

    async def test_removed_import_drops_obsolete_edges(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t1rm"),
            BackgroundTasks(),
            review_client,
        )

        # Remove the import and the call from alpha.
        (root / "alpha.py").write_text(
            "class Alpha:\n"
            "    def call_helper(self) -> str:\n"
            "        return 'plain'\n"
        )
        response = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(root / "alpha.py")]), review_client
        )
        assert response.status == "completed"
        after = await _edges_touching(review_client, "t1rm::alpha.py")
        assert ("t1rm::alpha.py", "t1rm::gamma.py", "IMPORTS") not in after
        assert ("t1rm::alpha.py", "t1rm::gamma.py::helper", "IMPORTS") not in after
        assert not any(t == "t1rm::gamma.py::helper" for (_s, t, _r) in after)

    async def test_renamed_dependency_updates_edges(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t1ren"),
            BackgroundTasks(),
            review_client,
        )

        # Rename the dependency file and update the importer.
        (root / "gamma.py").rename(root / "gammax.py")
        (root / "alpha.py").write_text(
            "from gammax import helper\n\n\n"
            "class Alpha:\n"
            "    def call_helper(self) -> str:\n"
            "        return helper()\n"
        )
        response = await graph.update_changed_files(
            graph.UpdateRequest(
                paths=[str(root / "gamma.py"), str(root / "gammax.py"), str(root / "alpha.py")]
            ),
            review_client,
        )
        assert response.status == "completed"

        # The old module is gone; the new one carries the edges.
        modules = await review_client.execute_query(
            "MATCH (m:Module) WHERE m.id STARTS WITH 't1ren::' RETURN m.id as id"
        )
        ids = {r["id"] for r in modules}
        assert "t1ren::gamma.py" not in ids
        assert "t1ren::gammax.py" in ids
        edges = await _edges_touching(review_client, "t1ren::alpha.py")
        assert ("t1ren::alpha.py", "t1ren::gammax.py", "IMPORTS") in edges
        assert (
            "t1ren::alpha.py::Alpha::call_helper",
            "t1ren::gammax.py::helper",
            "CALLS",
        ) in edges

    async def test_incremental_matches_clean_reindex(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """Full-link equivalence after a batch of edits."""
        root = tmp_path / "repo"
        _make_chain_project(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t1eq"),
            BackgroundTasks(),
            review_client,
        )

        # Whitespace-only edit to alpha, body edit to gamma.
        alpha = root / "alpha.py"
        alpha.write_text(alpha.read_text().replace("\n", "\n\n", 1))
        (root / "gamma.py").write_text(
            "def helper() -> str:\n    return 'v2'\n\n\ndef extra() -> int:\n    return 5\n"
        )
        response = await graph.update_changed_files(
            graph.UpdateRequest(
                paths=[str(root / "alpha.py"), str(root / "gamma.py")]
            ),
            review_client,
        )
        assert response.status == "completed"
        incremental = await _snapshot(review_client)

        # Clean full reindex into the same (cleared) database.
        await review_client.clear_database()
        await review_client.initialize_schema()
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t1eq"),
            BackgroundTasks(),
            review_client,
        )
        clean = await _snapshot(review_client)

        assert incremental == clean, (
            "incremental graph diverges from a clean reindex"
        )

class TestTask2MultiProjectRouting:
    """P0: updates must route by project ownership, not by session state."""

    async def test_update_project_after_indexing_another(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        project_a = tmp_path / "project_a"
        project_b = tmp_path / "project_b"
        _make_chain_project(project_a)
        _make_chain_project(project_b)

        await graph.parse_codebase(
            graph.ParseRequest(path=str(project_a), project="multi-a"),
            BackgroundTasks(),
            review_client,
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(project_b), project="multi-b"),
            BackgroundTasks(),
            review_client,
        )

        # Modify project A AFTER project B was indexed.
        a_file = project_a / "alpha.py"
        a_file.write_text(a_file.read_text() + "\n# touch\n")
        response = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(a_file)]), review_client
        )
        assert response.status == "completed"

        # And immediately project B afterwards.
        b_file = project_b / "alpha.py"
        b_file.write_text(b_file.read_text() + "\n# touch\n")
        response = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(b_file)]), review_client
        )
        assert response.status == "completed"

        # Independent revisions.
        revisions = {
            p["id"]: p["revision"]
            for p in await review_client.list_projects()
        }
        assert revisions["multi-a"] >= 2
        assert revisions["multi-b"] >= 2

    async def test_update_unknown_path_is_rejected(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        unindexed = tmp_path / "not_indexed"
        unindexed.mkdir()
        (unindexed / "x.py").write_text("def x(): pass\n")
        with pytest.raises(HTTPException) as exc:
            await graph.update_changed_files(
                graph.UpdateRequest(paths=[str(unindexed / "x.py")]), review_client
            )
        assert exc.value.status_code == 400

class TestTask3ReindexReconciliation:
    """P0: full reindexing must reconcile obsolete entities."""

    async def _index(self, client: Neo4jClient, root: Path, key: str) -> None:
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project=key),
            BackgroundTasks(),
            client,
        )

    async def test_deleted_file_disappears_after_reindex(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await self._index(review_client, root, "t3")

        (root / "beta.py").unlink()
        await self._index(review_client, root, "t3")

        remaining = await review_client.execute_query(
            "MATCH (m:Module) WHERE m.id STARTS WITH 't3::' RETURN m.id as id"
        )
        ids = {r["id"] for r in remaining}
        assert "t3::beta.py" not in ids, f"deleted module retained: {ids}"
        assert "t3::alpha.py" in ids and "t3::gamma.py" in ids

    async def test_deleted_symbol_disappears_after_reindex(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await self._index(review_client, root, "t3s")

        # Remove the whole Alpha class from alpha.py.
        (root / "alpha.py").write_text("from gamma import helper\n\n\ndef use():\n    return helper()\n")
        await self._index(review_client, root, "t3s")

        stale = await review_client.execute_query(
            "MATCH (n) WHERE n.id = 't3s::alpha.py::Alpha' RETURN n.id as id"
        )
        assert not stale, "deleted class retained after reindex"

    async def test_deleted_method_disappears_after_reindex(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await self._index(review_client, root, "t3m")

        # Remove only the method.
        (root / "alpha.py").write_text("from gamma import helper\n\n\nclass Alpha:\n    def other(self) -> str:\n        return helper()\n")
        await self._index(review_client, root, "t3m")

        stale = await review_client.execute_query(
            "MATCH (n) WHERE n.id = 't3m::alpha.py::Alpha::call_helper' "
            "RETURN n.id as id"
        )
        assert not stale, "deleted method retained after reindex"
        kept = await review_client.execute_query(
            "MATCH (n) WHERE n.id = 't3m::alpha.py::Alpha::other' RETURN n.id as id"
        )
        assert kept, "new method missing after reindex"

    async def test_removed_import_edge_disappears_after_reindex(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await self._index(review_client, root, "t3i")

        # Both files still exist; only the relationship is obsolete.
        (root / "alpha.py").write_text("class Alpha:\n    def call_helper(self) -> str:\n        return 'plain'\n")
        await self._index(review_client, root, "t3i")

        edges = await _edges_touching(review_client, "t3i::alpha.py")
        assert ("t3i::alpha.py", "t3i::gamma.py", "IMPORTS") not in edges
        assert not any(t == "t3i::gamma.py::helper" for (_s, t, _r) in edges)

    async def test_renamed_package_reconciles_after_reindex(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        root.mkdir()
        pkg = root / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "demo.py").write_text("def run(): pass\n")
        await self._index(review_client, root, "t3p")

        (root / "pkg").rename(root / "pkgx")
        await self._index(review_client, root, "t3p")

        nodes = await review_client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH 't3p::' RETURN n.id as id"
        )
        ids = {r["id"] for r in nodes}
        assert "t3p::pkg" not in ids
        assert "t3p::pkg/demo.py" not in ids
        assert "t3p::pkgx" in ids
        assert "t3p::pkgx/demo.py" in ids

    async def test_removing_last_file_empties_the_project(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        root.mkdir()
        (root / "only.py").write_text("def only(): pass\n")
        await self._index(review_client, root, "t3e")

        (root / "only.py").unlink()
        await self._index(review_client, root, "t3e")

        remaining = await review_client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH 't3e::' RETURN n.id as id"
        )
        assert not remaining, f"empty repo retained nodes: {remaining}"

    async def test_equivalent_reindex_does_not_bump_revision(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await self._index(review_client, root, "t3r")
        revisions = {
            p["id"]: p["revision"] for p in await review_client.list_projects()
        }
        after_first = revisions["t3r"]

        await self._index(review_client, root, "t3r")  # nothing changed
        revisions = {
            p["id"]: p["revision"] for p in await review_client.list_projects()
        }
        assert revisions["t3r"] == after_first, "equivalent reindex bumped revision"

        (root / "gamma.py").write_text("def helper() -> str:\n    return 'v2'\n")
        await self._index(review_client, root, "t3r")
        revisions = {
            p["id"]: p["revision"] for p in await review_client.list_projects()
        }
        assert revisions["t3r"] == after_first + 1, "changed reindex did not bump"

    async def test_failed_reindex_preserves_previous_graph(
        self, review_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        await self._index(review_client, root, "t3f")
        before = await _snapshot(review_client)

        (root / "beta.py").unlink()
        original = Neo4jClient.bulk_create_relationships

        async def flaky(self: Neo4jClient, rels: list[Any]) -> int:
            raise RuntimeError("simulated write failure")

        monkeypatch.setattr(Neo4jClient, "bulk_create_relationships", flaky)
        with pytest.raises(HTTPException) as exc_info:
            await self._index(review_client, root, "t3f")
        assert exc_info.value.status_code == 500
        monkeypatch.setattr(
            Neo4jClient, "bulk_create_relationships", original
        )

        # The failed ingestion rolled back: the deleted module is back.
        assert await _snapshot(review_client) == before

    async def test_unrelated_project_untouched_by_reindex(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        repo_a = tmp_path / "repo_a"
        repo_b = tmp_path / "repo_b"
        _make_chain_project(repo_a)
        _make_chain_project(repo_b)
        await self._index(review_client, repo_a, "t3ua")
        await self._index(review_client, repo_b, "t3ub")
        before_b = await _edges_touching(review_client, "t3ub::")

        (repo_a / "beta.py").unlink()
        await self._index(review_client, repo_a, "t3ua")

        assert await _edges_touching(review_client, "t3ub::") == before_b
        nodes = await review_client.execute_query(
            "MATCH (m:Module) WHERE m.id = 't3ua::beta.py' RETURN m.id as id"
        )
        assert not nodes

    async def test_reindexed_graph_equals_fresh_index(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        _make_chain_project(root)
        (root / "pkg" / "__init__.py").parent.mkdir(exist_ok=True)
        (root / "pkg" / "__init__.py").write_text("")
        (root / "pkg" / "mod.py").write_text("def inner(): pass\n")
        await self._index(review_client, root, "t3eq")

        # Mutations: delete beta, drop the import in alpha, remove pkg.
        (root / "beta.py").unlink()
        (root / "alpha.py").write_text("class Alpha:\n    def call_helper(self) -> str:\n        return 'plain'\n")
        import shutil

        shutil.rmtree(root / "pkg")
        await self._index(review_client, root, "t3eq")
        reindexed = await _snapshot(review_client)

        # Fresh index in a cleared database for comparison.
        await review_client.clear_database()
        await review_client.initialize_schema()
        await self._index(review_client, root, "t3eq")
        fresh = await _snapshot(review_client)

        assert reindexed == fresh, (
            "reindexed graph diverges from a fresh index"
        )


class TestTask4ProjectPackageHierarchy:
    """P1: Project CONTAINS root packages, linked after creation."""

    async def test_root_packages_linked_to_project(
        self, review_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "repo"
        root.mkdir()
        pkg = root / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "demo.py").write_text("def run(): pass\n")

        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="t4"),
            BackgroundTasks(),
            review_client,
        )

        projects = await review_client.list_projects()
        target = next(p for p in projects if p["id"] == "t4")
        assert target["root_count"] == 1, (
            f"project-to-package links missing: {projects}"
        )

        linked = await review_client.execute_query(
            "MATCH (proj:Project {id: 't4'})-[:CONTAINS]->(p:Package) "
            "RETURN p.id as id"
        )
        assert [r["id"] for r in linked] == ["t4::pkg"]
