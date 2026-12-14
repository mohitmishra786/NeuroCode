"""
Phase 4.6 independent-review regression tests.

Reproduces the five integration failures found during the independent
review of commit 53b392c (plus re-verifies the four original Phase 4.5
reproductions, which must stay green):

 1. Previously unresolved imports stay unresolved when the dependency
    appears (missing module created later).
 2. Overlapping repository roots corrupt each other's graphs (module
    mutations match by absolute filesystem path).
 3. Temporary read failures during full reindex delete valid
    relationships (obsolete-edge cleanup runs on an incomplete parse).
 4. Newly added files lose package ownership (package discovery sees
    only the changed files, not the existing __init__.py).
 5. Removing __init__.py leaves a stale package (cleanup keys on
    directory existence, not package semantics).

Run against a disposable Dockerized Neo4j (conftest fixture; skipped
without Docker).
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import BackgroundTasks

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from parser.project_parser import ProjectParser
from tests.conftest import NEO4J_IT_PASSWORD
from tests.test_incremental_integration import (
    _make_fixture_project,
    _snapshot,
)

UNUSED = Any  # silence type checkers for reviewer-parity helpers


@pytest.fixture()
async def p46_client(
    neo4j_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Neo4jClient]:
    settings = _get_settings(monkeypatch)
    settings.api.allowed_parse_paths = [str(tmp_path)]
    settings.watcher.enabled = False
    settings.neo4j.uri = neo4j_uri
    settings.neo4j.user = "neo4j"
    settings.neo4j.password = NEO4J_IT_PASSWORD
    db = Neo4jClient()
    assert await db.connect(timeout=10.0)
    await db.clear_database()
    await db.initialize_schema()
    yield db
    await db.close()


def _get_settings(monkeypatch: pytest.MonkeyPatch) -> Any:
    from utils.config import get_settings

    return get_settings()


async def ingest(db: Neo4jClient, root: Path, key: str) -> None:
    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=key), BackgroundTasks(), db
    )


async def compare_with_clean(
    db: Neo4jClient, root: Path, key: str = "one"
) -> None:
    """Incremental snapshot must equal an independently generated clean index."""
    incremental = await _snapshot(db)
    await db.clear_database()
    await db.initialize_schema()
    await ingest(db, root, key)
    clean = await _snapshot(db)
    missing = sorted(clean[1] - incremental[1])
    extra = sorted(incremental[1] - clean[1])
    extra_nodes = sorted(incremental[0] - clean[0])
    missing_nodes = sorted(clean[0] - incremental[0])
    assert incremental == clean, (
        f"missing={missing} extra={extra} "
        f"missing_nodes={missing_nodes} extra_nodes={extra_nodes}"
    )


# ---------------------------------------------------------------------------
# Original Phase 4.5 reproductions (must remain green)
# ---------------------------------------------------------------------------

class TestOriginalPhase45:
    async def test_comment_only_edit_preserves_edges(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "one"
        _make_fixture_project(root)
        await ingest(p46_client, root, "one")
        _nodes, before = await _snapshot(p46_client)

        path = root / "alpha.py"
        path.write_text("# comment only\n" + path.read_text())
        await graph.apply_file_changes([path], p46_client)

        _nodes, after = await _snapshot(p46_client)
        assert before == after, ("lost edges", sorted(before - after))

    async def test_second_project_updates_independently(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        for name in ("one", "two"):
            root = tmp_path / name
            _make_fixture_project(root)
            await ingest(p46_client, root, name)

        path = tmp_path / "one" / "beta.py"
        path.write_text("def renamed(): pass\n")
        results = await graph.apply_file_changes([path], p46_client)
        assert len(results) == 1 and results[0][0] == "one"

    async def test_root_packages_linked(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "one"
        _make_fixture_project(root)
        (root / "pkg").mkdir()
        (root / "pkg" / "__init__.py").write_text("")
        (root / "pkg" / "demo.py").write_text("def demo(): pass\n")
        await ingest(p46_client, root, "one")

        projects = await p46_client.list_projects()
        assert projects[0]["root_count"] == 1, projects

    async def test_full_reparse_reconciles_deletions(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "one"
        _make_fixture_project(root)
        await ingest(p46_client, root, "one")

        (root / "beta.py").unlink()
        await ingest(p46_client, root, "one")

        nodes, _edges = await _snapshot(p46_client)
        assert not any("beta.py" in node for node, _labels in nodes)


# ---------------------------------------------------------------------------
# Phase 4.6 reproductions
# ---------------------------------------------------------------------------

class TestNewDependencyResolution:
    """P0: previously unresolved imports must resolve when the target appears."""

    async def test_missing_module_becomes_available(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        (tmp_path / "app.py").write_text(
            "from lib import helper\n\n\ndef run():\n    return helper()\n"
        )
        await ingest(p46_client, tmp_path, "one")

        (tmp_path / "lib.py").write_text("def helper():\n    return 42\n")
        await graph.apply_file_changes([tmp_path / "lib.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)

    async def test_missing_function_becomes_available(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        (tmp_path / "app.py").write_text(
            "from lib import helper\n\n\ndef run():\n    return helper()\n"
        )
        (tmp_path / "lib.py").write_text("def other():\n    return 1\n")
        await ingest(p46_client, tmp_path, "one")

        (tmp_path / "lib.py").write_text(
            "def other():\n    return 1\n\n\ndef helper():\n    return 42\n"
        )
        await graph.apply_file_changes([tmp_path / "lib.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)

    async def test_dependency_removed_then_restored(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        (tmp_path / "app.py").write_text(
            "from lib import helper\n\n\ndef run():\n    return helper()\n"
        )
        (tmp_path / "lib.py").write_text("def helper():\n    return 42\n")
        await ingest(p46_client, tmp_path, "one")

        # Remove the import, then restore it.
        app = tmp_path / "app.py"
        original = app.read_text()
        app.write_text("def run():\n    return 'plain'\n")
        await graph.apply_file_changes([app], p46_client)

        app.write_text(original)
        await graph.apply_file_changes([app], p46_client)

        await compare_with_clean(p46_client, tmp_path)

    async def test_unresolved_imports_scoped_per_project(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        for name in ("one", "two"):
            root = tmp_path / name
            root.mkdir()
            (root / "app.py").write_text(
                "from lib import helper\n\n\ndef run():\n    return helper()\n"
            )
            await ingest(p46_client, root, name)

        # Create lib.py only in project one.
        (tmp_path / "one" / "lib.py").write_text(
            "def helper():\n    return 42\n"
        )
        await graph.apply_file_changes([tmp_path / "one" / "lib.py"], p46_client)

        edges_one = await _edges_of(p46_client, "one")
        assert ("one::app.py", "one::lib.py", "IMPORTS") in edges_one
        edges_two = await _edges_of(p46_client, "two")
        assert not any(t == "two::lib.py" for (_s, t, _r) in edges_two)

    async def test_missing_dependency_after_restart(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        from watcher.service import get_watch_service

        (tmp_path / "app.py").write_text(
            "from lib import helper\n\n\ndef run():\n    return helper()\n"
        )
        await ingest(p46_client, tmp_path, "one")

        # Simulate a restart: clear in-process watch state.
        get_watch_service().stop_all()

        (tmp_path / "lib.py").write_text("def helper():\n    return 42\n")
        await graph.apply_file_changes([tmp_path / "lib.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)


async def _edges_of(db: Neo4jClient, key: str) -> set[tuple[str, str, str]]:
    edges = await db.execute_query(
        "MATCH (a)-[r]->(b) WHERE a.id STARTS WITH $p RETURN a.id as s, "
        "b.id as t, type(r) as ty",
        {"p": f"{key}::"},
    )
    return {(e["s"], e["t"], e["ty"]) for e in edges}


class TestOverlappingRoots:
    """P0: overlapping repositories must never corrupt each other's graphs."""

    async def test_child_update_leaves_parent_graph_intact(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        inner = tmp_path / "inner"
        _make_fixture_project(inner)
        await ingest(p46_client, tmp_path, "outer")
        await ingest(p46_client, inner, "one")

        before = await _snapshot(p46_client)

        path = inner / "beta.py"
        path.write_text("def renamed(): pass\n")
        await graph.apply_file_changes([path], p46_client)

        after = await _snapshot(p46_client)
        lost = [
            n for n in before[0] - after[0] if n[0].startswith("outer::")
        ]
        assert not lost, lost
        lost_edges = [
            e for e in before[1] - after[1]
            if e[0].startswith("outer::") or e[1].startswith("outer::")
        ]
        assert not lost_edges, lost_edges

    async def test_child_delete_and_rename_scoped(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        inner = tmp_path / "inner"
        _make_fixture_project(inner)
        await ingest(p46_client, tmp_path, "outer")
        await ingest(p46_client, inner, "one")
        outer_before = await _project_only(p46_client, "outer")

        # Delete a child module.
        (inner / "beta.py").unlink()
        await graph.apply_file_changes([inner / "beta.py"], p46_client)
        assert await _project_only(p46_client, "outer") == outer_before

        # Rename a child module.
        (inner / "gamma.py").rename(inner / "gamma_renamed.py")
        await graph.apply_file_changes(
            [inner / "gamma.py", inner / "gamma_renamed.py"], p46_client
        )
        assert await _project_only(p46_client, "outer") == outer_before

        # The owning project advanced its revision.
        revisions = {
            p["id"]: p["revision"] for p in await p46_client.list_projects()
        }
        assert revisions["one"] >= 3

    async def test_alternate_indexing_order(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        inner = tmp_path / "inner"
        _make_fixture_project(inner)
        await ingest(p46_client, inner, "one")
        await ingest(p46_client, tmp_path, "outer")
        outer_before = await _project_only(p46_client, "outer")

        path = inner / "beta.py"
        path.write_text("def renamed(): pass\n")
        await graph.apply_file_changes([path], p46_client)

        assert await _project_only(p46_client, "outer") == outer_before


async def _project_only(
    db: Neo4jClient, key: str
) -> tuple[list[tuple[str, tuple[str, ...]]], list[tuple[str, str, str]]]:
    nodes, edges = await _snapshot(db)
    prefix = f"{key}::"
    return (
        sorted(n for n in nodes if n[0].startswith(prefix)),
        sorted(e for e in edges if e[0].startswith(prefix) or e[1].startswith(prefix)),
    )


class TestIncompleteIngestion:
    """P0: temporary read failures must preserve the last committed graph."""

    async def test_dependency_read_failure_preserves_graph(
        self, p46_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "one"
        _make_fixture_project(root)
        await ingest(p46_client, root, "one")
        before = await _snapshot(p46_client)
        revision_before = {
            p["id"]: p["revision"] for p in await p46_client.list_projects()
        }

        original = ProjectParser.parse_source

        def failing_parse(self: ProjectParser, path: Path) -> Any:
            if path.name == "gamma.py":
                raise OSError("transient read failure")
            return original(self, path)

        monkeypatch.setattr(ProjectParser, "parse_source", failing_parse)
        try:
            await ingest(p46_client, root, "one")
        except Exception:
            pass
        monkeypatch.setattr(ProjectParser, "parse_source", original)

        after = await _snapshot(p46_client)
        assert before == after, (
            "lost edges on transient failure:",
            sorted(before[1] - after[1]),
        )
        revision_after = {
            p["id"]: p["revision"] for p in await p46_client.list_projects()
        }
        assert revision_after["one"] == revision_before["one"]

    async def test_retry_after_recovery_matches_clean(
        self, p46_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "one"
        _make_fixture_project(root)
        await ingest(p46_client, root, "one")

        original = ProjectParser.parse_source

        def failing_parse(self: ProjectParser, path: Path) -> Any:
            if path.name == "gamma.py":
                raise OSError("transient read failure")
            return original(self, path)

        monkeypatch.setattr(ProjectParser, "parse_source", failing_parse)
        try:
            await ingest(p46_client, root, "one")
        except Exception:
            pass
        monkeypatch.setattr(ProjectParser, "parse_source", original)

        # The source is readable again: a retry must produce a correct graph.
        await ingest(p46_client, root, "one")
        await compare_with_clean(p46_client, root)

    async def test_incremental_closure_read_failure(
        self, p46_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "one"
        _make_fixture_project(root)
        await ingest(p46_client, root, "one")
        before = await _snapshot(p46_client)

        original = ProjectParser.parse_source

        def failing_parse(self: ProjectParser, path: Path) -> Any:
            if path.name == "alpha.py":  # importer inside the closure
                raise OSError("transient read failure")
            return original(self, path)

        # A dependency edit whose closure parse fails must not corrupt state.
        monkeypatch.setattr(ProjectParser, "parse_source", failing_parse)
        try:
            await graph.apply_file_changes([root / "gamma.py"], p46_client)
        except Exception:
            pass
        monkeypatch.setattr(ProjectParser, "parse_source", original)

        after = await _snapshot(p46_client)
        # The changed module's own symbols may legitimately update, but no
        # pre-existing alpha relationships may vanish.
        lost_alpha = [
            e for e in before[1] - after[1] if "alpha.py" in e[0] or "alpha.py" in e[1]
        ]
        assert not lost_alpha, lost_alpha


class TestNewModulePackageOwnership:
    """P1: newly added modules must attach to their existing package."""

    async def test_new_module_in_existing_package(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        await ingest(p46_client, tmp_path, "one")

        (pkg / "new.py").write_text("def helper():\n    return 42\n")
        await graph.apply_file_changes([pkg / "new.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)

    async def test_new_module_in_nested_package(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        pkg = tmp_path / "pkg"
        (pkg / "sub").mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "sub" / "__init__.py").write_text("")
        (pkg / "existing.py").write_text("def e(): pass\n")
        await ingest(p46_client, tmp_path, "one")

        (pkg / "sub" / "new.py").write_text("def helper():\n    return 42\n")
        await graph.apply_file_changes([pkg / "sub" / "new.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)

    async def test_package_created_after_modules(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        # Modules first (plain directory), then the package appears.
        (tmp_path / "loose").mkdir()
        (tmp_path / "loose" / "new.py").write_text("def helper():\n    return 42\n")
        await ingest(p46_client, tmp_path, "one")

        (tmp_path / "loose" / "__init__.py").write_text("")
        await graph.apply_file_changes([tmp_path / "loose" / "__init__.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)


class TestPackageInitializerChanges:
    """P1: removing/adding __init__.py must reconcile package membership."""

    async def test_remove_initializer_keeps_modules(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "new.py").write_text("def helper():\n    return 42\n")
        await ingest(p46_client, tmp_path, "one")

        (pkg / "__init__.py").unlink()
        await graph.apply_file_changes([pkg / "__init__.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)

    async def test_add_initializer_to_existing_directory(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "new.py").write_text("def helper():\n    return 42\n")
        await ingest(p46_client, tmp_path, "one")

        (pkg / "__init__.py").write_text("")
        await graph.apply_file_changes([pkg / "__init__.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)

    async def test_remove_and_restore_initializer(
        self, p46_client: Neo4jClient, tmp_path: Path
    ) -> None:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "new.py").write_text("def helper():\n    return 42\n")
        await ingest(p46_client, tmp_path, "one")

        (pkg / "__init__.py").unlink()
        await graph.apply_file_changes([pkg / "__init__.py"], p46_client)
        (pkg / "__init__.py").write_text("")
        await graph.apply_file_changes([pkg / "__init__.py"], p46_client)

        await compare_with_clean(p46_client, tmp_path)
