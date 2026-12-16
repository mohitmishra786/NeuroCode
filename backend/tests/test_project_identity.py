"""
Project identity and graph-scoping tests (Phase 2).

Covers:
- git remote normalization and key detection (override / remote / dirname)
- two checkouts of the same repository produce identical canonical IDs
- two different projects with identical relative paths stay isolated
- explicit project keys; ``::`` sanitization
- Project node persistence through the API routes
- project-scoped root listing and search parameters
"""

import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from merkle.change_detector import ChangeDetector
from parser.project_identity import detect_project, normalize_git_url
from parser.project_parser import ProjectParser
from utils.config import get_settings


class TestGitUrlNormalization:
    def test_ssh_remote(self) -> None:
        assert (
            normalize_git_url("git@github.com:owner/repo.git")
            == "github.com/owner/repo"
        )

    def test_https_remote(self) -> None:
        assert (
            normalize_git_url("https://github.com/owner/repo.git")
            == "github.com/owner/repo"
        )

    def test_https_remote_with_credentials(self) -> None:
        assert (
            normalize_git_url("https://user:token@github.com/owner/repo.git")
            == "github.com/owner/repo"
        )

    def test_plain_host_path(self) -> None:
        assert normalize_git_url("git@example.com:team/proj.git") == "example.com/team/proj"

def _make_project(root: Path, module_name: str = "main") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{module_name}.py").write_text(
        f"def run_{module_name}():\n    return '{module_name}'\n"
    )

def _init_git_with_remote(root: Path, remote_url: str) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", remote_url], cwd=root, check=True
    )

class TestProjectDetection:
    def test_override_wins(self, tmp_path: Path) -> None:
        _make_project(tmp_path)
        key, remote = detect_project(tmp_path, override="custom-key")
        assert key == "custom-key"
        assert remote is None

    def test_directory_fallback_without_git(self, tmp_path: Path) -> None:
        _make_project(tmp_path)
        key, remote = detect_project(tmp_path)
        assert key == tmp_path.name
        assert remote is None

    def test_git_remote_detected(self, tmp_path: Path) -> None:
        _make_project(tmp_path)
        _init_git_with_remote(tmp_path, "git@github.com:acme/widget.git")
        key, remote = detect_project(tmp_path)
        assert key == "github.com/acme/widget"
        assert remote == "git@github.com:acme/widget.git"

    def test_key_never_contains_delimiter(self, tmp_path: Path) -> None:
        _make_project(tmp_path)
        key, _ = detect_project(tmp_path, override="weird::key with space")
        assert "::" not in key
        assert " " not in key

class TestScopedIdentities:
    def _ids(self, root: Path, key: str | None = None) -> set[str]:
        parser = ProjectParser(root, project_key=key)
        _, modules, relationships = parser.parse_project()
        ids = {m.id for m in modules}
        ids |= {r.source_id for r in relationships}
        ids |= {r.target_id for r in relationships}
        return ids

    def test_id_format_is_project_scoped(self, tmp_path: Path) -> None:
        _make_project(tmp_path)
        parser = ProjectParser(tmp_path, project_key="demo")
        _, modules, rels = parser.parse_project()
        assert all(m.id.startswith("demo::") for m in modules)
        assert all(r.source_id.startswith("demo::") for r in rels)

    def test_two_checkouts_produce_equivalent_ids(self, tmp_path: Path) -> None:
        checkout_a = tmp_path / "checkout_a"
        checkout_b = tmp_path / "checkout_b"
        _make_project(checkout_a)
        _init_git_with_remote(checkout_a, "git@github.com:acme/widget.git")
        shutil.copytree(checkout_a, checkout_b)
        # checkout_b's .git was copied too; remote travels with it.

        ids_a = self._ids(checkout_a)
        ids_b = self._ids(checkout_b)
        assert ids_a == ids_b
        assert "github.com/acme/widget::main.py" in ids_a

    def test_different_projects_with_same_relative_path_stay_isolated(
        self, tmp_path: Path
    ) -> None:
        project_a = tmp_path / "project_a"
        project_b = tmp_path / "project_b"
        for root in (project_a, project_b):
            _make_project(root)  # identical src/main.py-style layout

        ids_a = self._ids(project_a, key="repo-one")
        ids_b = self._ids(project_b, key="repo-two")
        assert ids_a.isdisjoint(ids_b)

    def test_same_project_key_reindexes_identically(self, tmp_path: Path) -> None:
        _make_project(tmp_path)
        first = self._ids(tmp_path, key="stable")
        second = self._ids(tmp_path, key="stable")
        assert first == second

@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(graph, "_change_detector", ChangeDetector())

    monkeypatch.setattr(get_settings().api, "allowed_parse_paths", [str(tmp_path)])
    # Unit tests must not spawn real filesystem observers.
    monkeypatch.setattr(get_settings().watcher, "enabled", False)
    db = MagicMock(spec=Neo4jClient)
    db.bulk_create_relationships.return_value = 1
    db.get_root_nodes.return_value = []
    db.list_projects.return_value = []
    db.get_importers.return_value = []
    db.get_import_targets.return_value = (set(), set())
    db.find_modules_by_qualified_prefix.return_value = []
    return db

class TestProjectRoutes:
    async def test_parse_creates_project_node(
        self, tmp_path: Path, client: MagicMock
    ) -> None:
        _make_project(tmp_path)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(tmp_path), project="webapp"),
            BackgroundTasks(),
            client,
        )
        client.create_project.assert_awaited_once()
        project = client.create_project.await_args.args[0]
        assert project.id == "webapp"
        assert project.index_version == 2

    async def test_root_and_search_accept_project_filter(
        self, tmp_path: Path, client: MagicMock
    ) -> None:
        _make_project(tmp_path)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(tmp_path), project="webapp"),
            BackgroundTasks(),
            client,
        )
        await graph.get_root_nodes(project="webapp", client=client)
        client.get_root_nodes.assert_awaited_with(project_id="webapp")

        from api.routes import search as search_routes

        request = search_routes.SearchQuery(query="run", project="webapp")
        await search_routes._run_search(request, client)
        client.search_nodes.assert_awaited_with(
            "run", limit=100, project_id="webapp"
        )

    async def test_list_projects_endpoint(self, client: MagicMock) -> None:
        client.list_projects.return_value = [
            {
                "id": "github.com/acme/widget",
                "name": "widget",
                "root_path": "/tmp/widget",
                "remote_url": "git@github.com:acme/widget.git",
                "index_version": 2,
                "last_indexed": "2026-12-13T12:00:00Z",
                "root_count": 3,
            }
        ]
        response = await graph.list_projects(client)
        assert response.total == 1
        assert response.projects[0].id == "github.com/acme/widget"
        assert response.projects[0].root_count == 3

    async def test_update_uses_owning_project_key(
        self, tmp_path: Path, client: MagicMock
    ) -> None:
        path = tmp_path.resolve() / "mod.py"
        path.write_text("def first(): pass\n")
        await graph.parse_codebase(
            graph.ParseRequest(path=str(tmp_path), project="webapp"),
            BackgroundTasks(),
            client,
        )
        # Resolution is database-driven (no session state): configure the
        # owning project for the changed path.
        client.find_project_for_path.return_value = {
            "id": "webapp",
            "root_path": str(tmp_path.resolve()),
            "revision": 1,
        }
        path.write_text("def second(): pass\n")
        client.reset_mock()
        client.find_project_for_path.return_value = {
            "id": "webapp",
            "root_path": str(tmp_path.resolve()),
            "revision": 1,
        }
        result = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(path)]), client
        )
        assert result.status == "completed"
        edges = client.bulk_create_relationships.await_args.args[0]
        module_ids = {
            e.partition("::")[0] + "::" + e.split("::")[1]
            for edge in edges
            for e in (edge.source_id, edge.target_id)
        }
        assert module_ids == {"webapp::mod.py"}
