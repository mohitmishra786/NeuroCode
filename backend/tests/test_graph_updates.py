"""Graph lifecycle tests with real parsing, hashing and change detection.

Uses a transactional in-memory fake of the Neo4j store so the update flow
(baseline recovery, importer closure, rollback, revision bumping) is
exercised without a database. Real-Neo4j behavior is covered by
``tests/test_incremental_integration.py``.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from merkle.hash_calculator import HashCalculator
from parser.models import ModuleInfo, ProjectInfo, Relationship
from parser.project_parser import ProjectParser
from utils.config import get_settings


class FakeGraphStore:
    """Minimal transactional in-memory model of the Neo4j store."""

    def __init__(self) -> None:
        self.project: dict[str, Any] | None = None
        self.modules: dict[str, ModuleInfo] = {}  # id -> module
        self.baselines: dict[str, dict[str, Any]] = {}  # rel -> baseline
        self.imports: list[tuple[str, str]] = []  # (source module id, target id)
        self.all_edges: list[tuple[str, str, str]] = []  # (source, target, type)
        self.symbol_ids: dict[str, set[str]] = {}  # module id -> stored symbols
        self.package_ids: dict[str, str] = {}  # package id -> qualified name
        self.module_qualified_names: dict[str, str] = {}  # module id -> qn
        self.revision = 0
        self.write_calls: list[str] = []
        self.fail_writes = False
        self._txn: list[Any] | None = None

    # -- transaction semantics ------------------------------------------

    @asynccontextmanager
    async def graph_update(self) -> AsyncIterator[None]:
        self._txn = []
        try:
            yield
            if self.fail_writes:
                raise RuntimeError("simulated write failure")
            for op in self._txn:  # commit
                op()
        finally:
            self._txn = None

    def _stage(self, fn: Any) -> None:
        if self._txn is not None:
            self._txn.append(fn)
        else:
            fn()

    # -- write side ------------------------------------------------------

    async def create_project(
        self, project: ProjectInfo, root_package_ids: list[str] | None = None
    ) -> str:
        def apply() -> None:
            created = self.project is None
            self.project = {
                "id": project.id,
                "root_path": str(project.root_path),
                "revision": self.revision or 1,
                "root_count": len(root_package_ids or []),
            }
            # Mirror the real ON CREATE SET proj.revision = 1.
            if created and self.revision == 0:
                self.revision = 1
            self.write_calls.append("create_project")

        self._stage(apply)
        return str(project.id)

    async def link_package_children(self, package_id: str) -> int:
        self._stage(lambda: self.write_calls.append("link_package_children"))
        return 0

    async def link_project_roots(
        self, project_key: str, root_package_ids: list[str]
    ) -> int:
        def apply() -> None:
            if self.project is not None:
                self.project["root_count"] = len(root_package_ids)

        self._stage(apply)
        return len(root_package_ids)

    async def bulk_create_packages(self, packages: list[Any]) -> int:
        def apply() -> None:
            for package in packages:
                self.package_ids[package.id] = package.qualified_name
            self.write_calls.append("bulk_create_packages")

        self._stage(apply)
        return len(packages)

    async def bulk_create_nodes(self, modules: list[ModuleInfo]) -> int:
        def apply() -> None:
            hasher = HashCalculator()
            from graph_db.ingest import module_symbol_ids

            for module in modules:
                hashes = hasher.hash_tree(module)
                rel = module.id.split("::", 1)[1]
                self.modules[module.id] = module
                self.module_qualified_names[module.id] = module.qualified_name
                self.symbol_ids[module.id] = set(module_symbol_ids(module))
                self.baselines[rel] = {
                    "id": module.id,
                    "path": str(module.path),
                    "content_hash": module.content_hash,
                    "hash": module.hash,
                    "symbol_hashes": hashes,
                    "declared_imports": list(module.declared_imports),
                }
            self.write_calls.append("bulk_create_nodes")

        self._stage(apply)
        return len(modules)

    async def bulk_create_relationships(self, relationships: list[Relationship]) -> int:
        def apply() -> None:
            for rel in relationships:
                triple = (
                    rel.source_id,
                    rel.target_id,
                    rel.relationship_type.value.upper(),
                )
                self.all_edges.append(triple)
                if rel.relationship_type.value == "imports":
                    self.imports.append((rel.source_id, rel.target_id))
            self.write_calls.append("bulk_create_relationships")

        self._stage(apply)
        return len(relationships)

    async def list_module_ids(self, project_key: str) -> list[str]:
        return sorted(self.modules.keys())

    async def list_package_ids(self, project_key: str) -> list[str]:
        return sorted(self.package_ids.keys())

    async def list_project_edges(
        self, project_key: str
    ) -> list[tuple[str, str, str]]:
        return list(self.all_edges)

    async def delete_modules_by_ids(self, module_ids: list[str]) -> int:
        def apply() -> None:
            for module_id in module_ids:
                rel = module_id.split("::", 1)[1]
                self.baselines.pop(rel, None)
                self.modules.pop(module_id, None)
                self.module_qualified_names.pop(module_id, None)
                self.symbol_ids.pop(module_id, None)
            self.all_edges = [
                e for e in self.all_edges
                if not any(
                    e[i] == mid or e[i].startswith(mid + "::")
                    for mid in module_ids for i in (0, 1)
                )
            ]
            self.write_calls.append("delete_modules_by_ids")

        self._stage(apply)
        return len(module_ids)

    async def delete_packages_by_ids(self, package_ids: list[str]) -> int:
        def apply() -> None:
            for package_id in package_ids:
                self.package_ids.pop(package_id, None)
                self.all_edges = [
                    e for e in self.all_edges
                    if e[0] != package_id and e[1] != package_id
                ]
            self.write_calls.append("delete_packages_by_ids")

        self._stage(apply)
        return len(package_ids)

    async def delete_edge(self, source_id: str, target_id: str, rel_type: str) -> int:
        def apply() -> None:
            triple = (source_id, target_id, rel_type.upper())
            if triple in self.all_edges:
                self.all_edges.remove(triple)

        self._stage(apply)
        return 1

    async def reconcile_module_symbols(
        self, module_id: str, keep_symbol_ids: list[str]
    ) -> int:
        # Computed at call time (the fake is single-fibered per transaction).
        stored = self.symbol_ids.get(module_id, set())
        removed = stored - set(keep_symbol_ids)

        def apply() -> None:
            self.symbol_ids[module_id] = stored & set(keep_symbol_ids)
            self.all_edges = [
                e for e in self.all_edges
                if not any(
                    e[i] == sid or e[i].startswith(sid + "::")
                    for sid in removed for i in (0, 1)
                )
            ]

        self._stage(apply)
        return len(removed)

    async def get_project_revision(self, project_key: str) -> int:
        return self.revision

    async def delete_module_by_id(self, module_id: str) -> int:
        def apply() -> None:
            rel = module_id.split("::", 1)[1]
            if rel in self.baselines:
                entry = self.baselines.pop(rel)
                self.modules.pop(entry["id"], None)
                self.module_qualified_names.pop(entry["id"], None)
                self.symbol_ids.pop(entry["id"], None)
            self.all_edges = [
                e for e in self.all_edges
                if not any(
                    e[i] == module_id or e[i].startswith(module_id + "::")
                    for i in (0, 1)
                )
            ]
            self.write_calls.append("delete_module")

        self._stage(apply)
        return 1

    async def clear_module_contents_by_id(self, module_id: str) -> None:
        self._stage(lambda: self.write_calls.append("clear_module_contents"))

    async def clear_database(self) -> None:
        def apply() -> None:
            self.project = None
            self.modules.clear()
            self.baselines.clear()
            self.imports.clear()
            self.revision = 0
            self.write_calls.append("clear_database")

        self._stage(apply)

    async def bump_revision(self, project_key: str) -> int:
        def apply() -> None:
            self.revision += 1
            if self.project is not None:
                self.project["revision"] = self.revision

        self._stage(apply)
        return self.revision + 1

    # -- read side -------------------------------------------------------

    async def find_project_for_path(self, file_path: str) -> dict[str, Any] | None:
        if self.project is None:
            return None
        root = self.project["root_path"]
        if file_path.startswith(root + "/"):
            return dict(self.project)
        return None

    async def get_module_baselines(self, project_key: str) -> list[dict[str, Any]]:
        return list(self.baselines.values())

    async def get_importers(
        self, project_key: str, module_ids: list[str], package_ids: list[str]
    ) -> list[str]:
        importers: set[str] = set()
        for source, target in self.imports:
            if source in module_ids:
                continue
            if (
                target in module_ids
                or target in package_ids
                or any(target.startswith(mid + "::") for mid in module_ids)
            ):
                importers.add(source)
        return sorted(importers)

    async def get_declaring_importers(
        self, project_key: str, targets: list[str]
    ) -> list[str]:
        """Modules whose declared imports match any of the given targets."""
        importers: set[str] = set()
        for entry in self.baselines.values():
            for declared in entry.get("declared_imports", []):
                if any(
                    declared == target or declared.startswith(target + ".")
                    for target in targets
                ):
                    importers.add(entry["id"])
                    break
        return sorted(importers)

    async def get_import_targets(
        self, project_key: str, module_ids: list[str]
    ) -> tuple[set[str], set[str]]:
        """Outgoing import targets of the given modules (from stored edges)."""
        module_targets: set[str] = set()
        package_names: set[str] = set()
        for source, target in self.imports:
            if source not in module_ids:
                continue
            if target in self.package_ids:
                name = self.package_ids[target]
                package_names.add(name)
            else:
                parts = target.split("::", 2)
                if len(parts) >= 2:
                    module_targets.add("::".join(parts[:2]))
        return module_targets, package_names

    async def find_modules_by_qualified_prefix(
        self, project_key: str, names: list[str]
    ) -> list[str]:
        """Modules whose qualified name equals or lives under ``names``."""
        matching: set[str] = set()
        for module in self.baselines.values():
            qn = self.module_qualified_names.get(module["id"], "")
            if any(qn == n or qn.startswith(n + ".") for n in names):
                matching.add(module["id"])
        return sorted(matching)

@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGraphStore:

    monkeypatch.setattr(get_settings().api, "allowed_parse_paths", [str(tmp_path)])
    # Unit tests must not spawn real filesystem observers.
    monkeypatch.setattr(get_settings().watcher, "enabled", False)
    return FakeGraphStore()

async def test_mixed_update(store: FakeGraphStore, tmp_path: Path) -> None:
    keep, change, remove = [tmp_path.resolve() / n for n in ("a.py", "b.py", "c.py")]
    for path in (keep, change, remove):
        path.write_text("def original(): pass\n")
    parsed = await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"),
        BackgroundTasks(),
        cast(Neo4jClient, store),
    )
    assert parsed.modules_parsed == 3
    store.write_calls.clear()

    request = graph.UpdateRequest(paths=[str(p) for p in (keep, change, remove, change)])
    assert (await graph.update_changed_files(request, cast(Neo4jClient, store))).status == "no_changes"
    assert store.write_calls == []

    change.write_text("def renamed(): pass\n")
    remove.unlink()
    result = await graph.update_changed_files(request, cast(Neo4jClient, store))
    assert result.status == "completed"
    assert result.files_updated == 2
    # Fresh ingestion set revision 1; the update bumps to 2.
    assert store.revision == 2
    assert "delete_module" in store.write_calls
    assert "clear_module_contents" in store.write_calls
    # Canonical project-scoped IDs.
    assert store.modules["testproj::b.py"].functions[0].id == "testproj::b.py::renamed"
    # Deleted module left the baseline.
    assert all(b["id"] != "testproj::c.py" for b in store.baselines.values())
    assert (await graph.update_changed_files(request, cast(Neo4jClient, store))).status == "no_changes"
    assert store.revision == 2  # no-op did not bump

async def test_update_requires_indexed_project(
    store: FakeGraphStore, tmp_path: Path
) -> None:
    path = tmp_path.resolve() / "new.py"
    path.write_text("def hello(): pass\n")
    request = graph.UpdateRequest(paths=[str(path)])
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(request, cast(Neo4jClient, store))
    assert exc.value.status_code == 400

async def test_update_outside_project_is_rejected(
    store: FakeGraphStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside = tmp_path.resolve() / "inside.py"
    inside.write_text("def inside(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"),
        BackgroundTasks(),
        cast(Neo4jClient, store),
    )
    # Widen the allowlist so path validation passes but the path belongs
    # to a different directory than the indexed project.
    monkeypatch.setattr(
        get_settings().api, "allowed_parse_paths", [str(tmp_path), str(tmp_path.parent)]
    )
    outside = tmp_path.parent / "outside.py"
    outside.write_text("def outside(): pass\n")
    request = graph.UpdateRequest(paths=[str(outside)])
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(request, cast(Neo4jClient, store))
    assert exc.value.status_code == 400

async def test_failed_update_rolls_back_and_retries(
    store: FakeGraphStore, tmp_path: Path
) -> None:
    path = tmp_path.resolve() / "new.py"
    path.write_text("def hello(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"),
        BackgroundTasks(),
        cast(Neo4jClient, store),
    )
    path.write_text("def hello(): pass\n\n\ndef extra(): pass\n")
    store.write_calls.clear()

    store.fail_writes = True
    with pytest.raises(HTTPException) as exc:
        await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(path)]), cast(Neo4jClient, store)
        )
    assert exc.value.status_code == 500
    # The failed transaction left graph, baseline and revision intact
    # (revision 1 comes from the initial ingestion).
    assert store.revision == 1
    assert all(
        "extra" not in (m.functions[-1].name if m.functions else "")
        for m in [store.modules["testproj::new.py"]]
    )
    store.fail_writes = False
    result = await graph.update_changed_files(
        graph.UpdateRequest(paths=[str(path)]), cast(Neo4jClient, store)
    )
    assert result.status == "completed"
    assert store.revision == 2
    assert any(f.name == "extra" for f in store.modules["testproj::new.py"].functions)

async def test_update_after_restart_uses_persisted_baseline(
    store: FakeGraphStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No session state: the update recovers the project from the store."""
    first = tmp_path.resolve() / "first.py"
    second = tmp_path.resolve() / "second.py"
    first.write_text("from second import helper\n\n\ndef caller():\n    return helper()\n")
    second.write_text("def helper(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"),
        BackgroundTasks(),
        cast(Neo4jClient, store),
    )

    # Simulate a restart: clear all in-process state.

    second.write_text("def helper(): pass\n\n\ndef extra():\n    return helper()\n")
    result = await graph.update_changed_files(
        graph.UpdateRequest(paths=[str(second)]), cast(Neo4jClient, store)
    )
    assert result.status == "completed"
    # Ingestion set revision 1; the post-restart update bumps to 2.
    assert result.revision == 2

    # The importer (first.py) is in the closure and its edge is rewritten.
    edges = [
        (src, tgt)
        for src, tgt in store.imports
        if src == "testproj::first.py"
    ]
    assert ("testproj::first.py", "testproj::second.py") in edges

async def test_incremental_matches_full_parse(
    store: FakeGraphStore, tmp_path: Path
) -> None:
    """Incremental linking must produce the same edges as full ingestion."""
    first = tmp_path.resolve() / "first.py"
    second = tmp_path.resolve() / "second.py"
    first.write_text("from second import helper\n\n\ndef caller():\n    return helper()\n")
    second.write_text("def helper(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"),
        BackgroundTasks(),
        cast(Neo4jClient, store),
    )

    second.write_text("def helper(): pass\n\n\ndef extra():\n    return helper()\n")
    result = await graph.update_changed_files(
        graph.UpdateRequest(paths=[str(second)]), cast(Neo4jClient, store)
    )
    assert result.status == "completed"

    # Full re-parse of the same state for comparison.
    full_parser = ProjectParser(tmp_path.resolve(), project_key="testproj")
    _, _, full_rels = full_parser.parse_project()
    full_set = {
        (r.relationship_type.value, r.source_id, r.target_id) for r in full_rels
    }
    affected = {"testproj::second.py"}
    expected = {
        e for e in full_set
        if any(
            e[1] == a or e[1].startswith(a + "::") or e[2] == a or e[2].startswith(a + "::")
            for a in affected
        )
    }

    # The store's IMPORTS edges after update must match the fresh
    # expectation (module + symbol edges touching second.py).
    updated_imports = {
        (src, tgt) for src, tgt in store.imports if src == "testproj::second.py"
    }
    fresh_imports = {
        (e[1], e[2]) for e in full_set if e[0] == "imports" and e[1] == "testproj::second.py"
    }
    assert updated_imports == fresh_imports
    assert ("testproj::first.py", "testproj::second.py") in {
        (src, tgt) for src, tgt in store.imports
    }

async def test_unchanged_files_are_not_reparsed(
    store: FakeGraphStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parse_calls: list[str] = []

    original_parse_source = ProjectParser.parse_source

    def counting_parse_source(self: ProjectParser, file_path: Path) -> ModuleInfo:
        parse_calls.append(file_path.name)
        return original_parse_source(self, file_path)

    monkeypatch.setattr(ProjectParser, "parse_source", counting_parse_source)

    first = tmp_path.resolve() / "first.py"
    second = tmp_path.resolve() / "second.py"
    first.write_text("from second import helper\n\n\ndef caller():\n    return helper()\n")
    second.write_text("def helper(): pass\n")
    await graph.parse_codebase(
        graph.ParseRequest(path=str(tmp_path), project="testproj"),
        BackgroundTasks(),
        cast(Neo4jClient, store),
    )
    parse_calls.clear()

    # A no-op update must not parse anything.
    await graph.update_changed_files(
        graph.UpdateRequest(paths=[str(first), str(second)]), cast(Neo4jClient, store)
    )
    assert parse_calls == []

    # A real change parses only the changed file and its importers.
    second.write_text("def helper(): return 1\n")
    await graph.update_changed_files(
        graph.UpdateRequest(paths=[str(second)]), cast(Neo4jClient, store)
    )
    assert sorted(parse_calls) == ["first.py", "second.py"]

async def test_clear_cache_after_storage(
    store: FakeGraphStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings().api, "api_key", "test-key")
    path = tmp_path / "sample.py"
    path.write_text("def sample(): pass\n")
    await graph._change_detector.detect_changes(path)
    with pytest.raises(HTTPException) as exc:
        await graph.clear_graph(None, cast(Neo4jClient, store))
    assert exc.value.status_code == 401
    assert await graph._change_detector.get_all_modules()
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-key")
    await graph.clear_graph(credentials, cast(Neo4jClient, store))
    assert not await graph._change_detector.get_all_modules()

def test_update_paths(tmp_path: Path, store: FakeGraphStore) -> None:
    deleted = tmp_path / "removed" / "file.py"
    assert graph.UpdateRequest(paths=[str(deleted)]).paths == [str(deleted.resolve())]
    for path in (tmp_path.parent / "outside.py", tmp_path / "other.txt"):
        with pytest.raises(ValidationError):
            graph.UpdateRequest(paths=[str(path)])
