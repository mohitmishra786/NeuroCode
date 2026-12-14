"""
Differential indexing integration suite (Phase 4.5 Task 7).

For every scenario: full index → capture the canonical graph → apply a
controlled sequence of edits through the incremental pipeline → capture
again → perform a clean full reindex → compare the two snapshots exactly.

Snapshots compare node IDs, labels, qualified names, source lines, symbol
hashes, content hashes, paths, flags, all relationship types with
properties, project ownership, duplicate relationships and dangling
endpoints. Only intentionally variable metadata (index timestamps) is
excluded.

Deterministic randomized sequences are driven by recorded seeds so any
failure reproduces exactly.
"""

import random
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import BackgroundTasks

from api.routes import graph
from graph_db.neo4j_client import Neo4jClient
from tests.conftest import NEO4J_IT_PASSWORD
from utils.config import get_settings


@pytest.fixture()
async def diff_client(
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


# ---------------------------------------------------------------------------
# Snapshot machinery
# ---------------------------------------------------------------------------

async def snapshot(client: Neo4jClient, project_key: str) -> dict[str, Any]:
    """Canonical, timestamp-free snapshot of a project's subgraph.

    Covers the Project node itself, project-to-root containment, all
    nodes and relationships with their metadata (including declared
    import targets), orphaned symbols, duplicate nodes and edges, and
    any relationship crossing into another project's ID space.
    """
    # The project node (id equals the key, so prefix queries exclude it).
    project_rows = await client.execute_query(
        "MATCH (proj:Project {id: $key}) "
        "RETURN proj.id as id, proj.name as name, proj.root_path as root, "
        "proj.index_version as version",
        {"key": project_key},
    )
    project = tuple(sorted(project_rows[0].items())) if project_rows else None

    nodes = await client.execute_query(
        """
        MATCH (n) WHERE n.id STARTS WITH $prefix
        RETURN n.id as id, labels(n) as labels, n.qualified_name as qn,
               n.line_number as line, n.path as path, n.hash as hash,
               n.content_hash as chash, n.is_async as is_async,
               n.is_method as is_method, n.is_staticmethod as is_static,
               n.is_classmethod as is_classmethod, n.is_property as is_prop,
               n.complexity as complexity, n.bases as bases,
               n.is_abstract as is_abstract, n.scope as scope,
               n.declared_imports as declared
        ORDER BY id
        """,
        {"prefix": f"{project_key}::"},
    )
    edges = await client.execute_query(
        """
        MATCH (a)-[r]->(b)
        WHERE a.id STARTS WITH $prefix AND b.id STARTS WITH $prefix
        RETURN a.id as source, b.id as target, type(r) as type,
               properties(r) as props
        ORDER BY source, target, type
        """,
        {"prefix": f"{project_key}::"},
    )
    # Project-to-root containment (the Project id is the key itself, so
    # the prefix query above cannot see these edges).
    root_edges = await client.execute_query(
        "MATCH (proj:Project {id: $key})-[:CONTAINS]->(root) "
        "RETURN root.id as id",
        {"key": project_key},
    )
    # Unexpected relationships crossing project boundaries (excluding
    # the Project->root containment edges, which legitimately point at
    # the key itself).
    cross_edges = await client.execute_query(
        """
        MATCH (a)-[r]->(b)
        WHERE (a.id STARTS WITH $prefix AND NOT b.id STARTS WITH $prefix)
           OR (b.id STARTS WITH $prefix AND NOT a.id STARTS WITH $prefix
               AND NOT a.id = $key)
        RETURN a.id as source, b.id as target, type(r) as type
        """,
        {"prefix": f"{project_key}::", "key": project_key},
    )

    node_ids = [n["id"] for n in nodes]
    duplicates = len(node_ids) - len(set(node_ids))
    orphaned_symbols = sorted(
        n["id"] for n in nodes
        if "Module" not in n["labels"] and "Package" not in n["labels"]
        and not any(
            e["source"] == n["id"] or e["target"] == n["id"] for e in edges
        )
    )
    node_keys = set(node_ids)
    dangling = [
        e for e in edges
        if e["source"] not in node_keys or e["target"] not in node_keys
    ]
    edge_tuples = [(e["source"], e["target"], e["type"]) for e in edges]
    revision_rows = await client.execute_query(
        "MATCH (proj:Project {id: $key}) "
        "RETURN coalesce(proj.revision, 0) as revision",
        {"key": project_key},
    )
    return {
        "project": project,
        # Monotonic per-project revision; excluded from snapshot equality
        # because a fresh clean reindex legitimately restarts at 1.
        "revision": revision_rows[0]["revision"] if revision_rows else 0,
        "nodes": sorted(
            tuple(n[k] for k in (
                "id", "labels", "qn", "line", "path", "hash", "chash",
                "is_async", "is_method", "is_static", "is_classmethod",
                "is_prop", "complexity", "bases", "is_abstract", "scope",
                "declared",
            ))
            for n in nodes
        ),
        "edges": sorted(
            (e["source"], e["target"], e["type"], _canon(e["props"]))
            for e in edges
        ),
        "root_edges": sorted(r["id"] for r in root_edges),
        "cross_project_edges": sorted(
            (e["source"], e["target"], e["type"]) for e in cross_edges
        ),
        "orphaned_symbols": orphaned_symbols,
        "dangling": dangling,
        "duplicate_nodes": duplicates,
        "duplicate_edges": len(edge_tuples) - len(set(edge_tuples)),
    }


def _canon(props: dict[str, Any] | None) -> tuple[tuple[str, str], ...]:
    """Order-independent canonical form of relationship properties."""
    if not props:
        return ()
    return tuple(sorted((k, str(v)) for k, v in props.items()))


def assert_graph_intact(snap: dict[str, Any]) -> None:
    assert not snap["dangling"], f"dangling edges: {snap['dangling'][:3]}"
    assert snap["duplicate_edges"] == 0, "duplicate relationships present"
    assert snap["duplicate_nodes"] == 0, "duplicate nodes present"
    assert snap["project"] is not None, "project node missing"
    assert snap["revision"] >= 1, "project revision missing"
    assert snap["cross_project_edges"] == [], (
        f"cross-project relationships: {snap['cross_project_edges'][:3]}"
    )


def comparable(snap: dict[str, Any]) -> dict[str, Any]:
    """Snapshot view for equality comparison (revision excluded)."""
    return {k: v for k, v in snap.items() if k != "revision"}



# ---------------------------------------------------------------------------
# Fixture repository: chain, cross-package imports, aliases, circular,
# re-export, nested classes.
# ---------------------------------------------------------------------------

def build_repository(root: Path) -> None:
    root.mkdir(parents=True)
    (root / "alpha.py").write_text(
        "from gamma import helper\n"
        "from delta.omega import tool as omega_tool\n"
        "from gamma import helper as h2\n\n\n"
        "class Alpha:\n"
        "    def call_helper(self) -> str:\n"
        "        return helper() + h2()\n\n\n"
        "def use_tool() -> str:\n"
        "    return omega_tool()\n"
    )
    (root / "beta.py").write_text(
        "from alpha import Alpha\n\n\n"
        "class Outer:\n"
        "    class Inner:\n"
        "        def run(self) -> str:\n"
        "            return 'inner'\n\n"
        "    def helper2(self) -> str:\n"
        "        return 'outer'\n\n\n"
        "def standalone() -> int:\n"
        "    return 1\n"
    )
    (root / "gamma.py").write_text(
        "def helper() -> str:\n"
        "    return 'hello'\n"
    )
    pkg = root / "delta"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from .omega import tool\n")
    (pkg / "omega.py").write_text(
        "from gamma import helper\n\n\n"
        "def tool() -> str:\n"
        "    return helper()\n"
    )
    circular = root / "circular"
    circular.mkdir()
    (circular / "__init__.py").write_text("")
    (circular / "a.py").write_text(
        "from circular.b import finish\n\n\n"
        "def start() -> str:\n"
        "    return finish()\n"
    )
    (circular / "b.py").write_text(
        "from circular.a import start\n\n\n"
        "def finish() -> str:\n"
 "            return start()\n"
    )


# ---------------------------------------------------------------------------
# Edit engine (deterministic, seeded)
# ---------------------------------------------------------------------------

Edit = Callable[[Path], list[str]]
"""An edit returns the relative paths it touched."""


def edit_menu() -> list[Edit]:
    def comment_only(root: Path) -> list[str]:
        p = root / "gamma.py"
        p.write_text("# new comment\n" + p.read_text())
        return ["gamma.py"]

    def whitespace_only(root: Path) -> list[str]:
        p = root / "beta.py"
        p.write_text(p.read_text().replace("\n", "\n\n", 1))
        return ["beta.py"]

    def modify_body(root: Path) -> list[str]:
        p = root / "gamma.py"
        p.write_text("def helper() -> str:\n    return 'changed'\n")
        return ["gamma.py"]

    def add_function(root: Path) -> list[str]:
        p = root / "gamma.py"
        p.write_text(p.read_text() + "\n\ndef added_later() -> int:\n    return 2\n")
        return ["gamma.py"]

    def remove_function(root: Path) -> list[str]:
        p = root / "alpha.py"
        p.write_text(p.read_text().replace("def use_tool", "def renamed_tool"))
        return ["alpha.py"]

    def add_import(root: Path) -> list[str]:
        p = root / "beta.py"
        p.write_text(
            "from gamma import helper\n\n" + p.read_text()
        )
        return ["beta.py"]

    def remove_import(root: Path) -> list[str]:
        p = root / "alpha.py"
        p.write_text(p.read_text().replace("from delta.omega import tool as omega_tool\n", ""))
        return ["alpha.py"]

    def new_file(root: Path) -> list[str]:
        (root / "fresh.py").write_text(
            "from gamma import helper\n\n\ndef fresh_call() -> str:\n"
            "    return helper()\n"
        )
        return ["fresh.py"]

    def delete_file(root: Path) -> list[str]:
        target = root / "fresh.py"
        if target.exists():
            target.unlink()
            return ["fresh.py"]
        return []

    def rename_file(root: Path) -> list[str]:
        source = root / "fresh.py"
        target = root / "fresh_renamed.py"
        if source.exists():
            source.rename(target)
            return ["fresh.py", "fresh_renamed.py"]
        if target.exists():
            target.rename(source)
            return ["fresh_renamed.py", "fresh.py"]
        return []

    def rename_package(root: Path) -> list[str]:
        source = root / "circular"
        target = root / "circular2"
        if source.exists():
            source.rename(target)
            return [
                "circular/a.py", "circular/b.py", "circular/__init__.py",
                "circular2/a.py", "circular2/b.py", "circular2/__init__.py",
            ]
        return []

    def cross_package_import(root: Path) -> list[str]:
        p = root / "circular/a.py"
        if p.exists():
            p.write_text(
                "from circular.b import finish\n"
                "from delta.omega import tool\n\n\n"
                "def start() -> str:\n"
                "    return finish() + tool()\n"
            )
            return ["circular/a.py"]
        p2 = root / "circular2/a.py"
        if p2.exists():
            p2.write_text(
                "from circular2.b import finish\n"
                "from delta.omega import tool\n\n\n"
                "def start() -> str:\n"
                "    return finish() + tool()\n"
            )
            return ["circular2/a.py"]
        return []

    def add_nested(root: Path) -> list[str]:
        p = root / "beta.py"
        p.write_text(p.read_text() + "\n\nclass Extra:\n    def m(self) -> int:\n        return 3\n")
        return ["beta.py"]

    return [
        comment_only, whitespace_only, modify_body, add_function,
        remove_function, add_import, remove_import, new_file,
        delete_file, rename_file, rename_package, cross_package_import,
        add_nested,
    ]


async def run_incremental(client: Neo4jClient, root: Path, rels: list[str]) -> None:
    if not rels:
        return
    results = await graph.apply_file_changes(
        [root / rel for rel in rels], client
    )
    for _project, response, _affected in results:
        assert response.status == "completed", f"incremental update failed: {response}"


async def clean_reindex(
    client: Neo4jClient, root: Path, project_key: str
) -> dict[str, Any]:
    await client.clear_database()
    await client.initialize_schema()
    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=project_key),
        BackgroundTasks(),
        client,
    )
    return await snapshot(client, project_key)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

async def differential_cycle(
    client: Neo4jClient,
    root: Path,
    project_key: str,
    edits: list[Edit],
    per_step: bool = False,
) -> None:
    """Index, apply edits incrementally, compare against clean reindex."""
    await graph.parse_codebase(
        graph.ParseRequest(path=str(root), project=project_key),
        BackgroundTasks(),
        client,
    )
    incremental = await snapshot(client, project_key)
    assert_graph_intact(incremental)

    for edit in edits:
        touched = edit(root)
        if not touched:
            continue
        await run_incremental(client, root, touched)
        if per_step:
            step = await snapshot(client, project_key)
            assert_graph_intact(step)
            clean = await clean_reindex(client, root, project_key)
            assert_graph_intact(clean)
            assert comparable(step) == comparable(clean), (
                f"incremental diverges from clean reindex after edit "
                f"{edit.__name__} (seeded scenario {project_key})"
            )

    final = await snapshot(client, project_key)
    assert_graph_intact(final)
    clean = await clean_reindex(client, root, project_key)
    assert_graph_intact(clean)
    assert comparable(final) == comparable(clean), (
        f"incremental diverges from clean reindex (scenario {project_key})"
    )


class TestNamedDifferentialScenarios:
    async def test_caller_only_edits(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """Edits confined to a caller preserve callee relationships."""
        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        await differential_cycle(
            diff_client, root, "caller-only",
            [menu[0], menu[1], menu[4], menu[6], menu[12]],
            per_step=True,
        )

    async def test_callee_only_edits(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """Edits confined to a callee preserve caller relationships."""
        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        await differential_cycle(
            diff_client, root, "callee-only",
            [menu[2], menu[3]],
            per_step=True,
        )

    async def test_unrelated_and_structural_edits(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        await differential_cycle(
            diff_client, root, "structural",
            [
                menu[7], menu[8], menu[7], menu[9], menu[9],
                menu[10], menu[11], menu[12],
            ],
        )

    async def test_rename_and_circular_chain(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        await differential_cycle(
            diff_client, root, "rename-chain",
            [menu[7], menu[9], menu[9], menu[10], menu[11]],
        )

    async def test_two_projects_simultaneously(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root_a = tmp_path / "repo_a"
        root_b = tmp_path / "repo_b"
        build_repository(root_a)
        build_repository(root_b)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root_a), project="two-a"),
            BackgroundTasks(),
            diff_client,
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root_b), project="two-b"),
            BackgroundTasks(),
            diff_client,
        )

        menu = edit_menu()
        for i, edit in enumerate(menu[:6]):
            touched_a = edit(root_a)
            touched_b = edit(root_b)
            if not touched_a:
                continue
            results = await graph.apply_file_changes(
                [root_a / rel for rel in touched_a]
                + [root_b / rel for rel in touched_b],
                diff_client,
            )
            assert len(results) == 2, "both projects must update independently"
            # Independent revisions advancing on both projects.
            revisions = {
                p["id"]: p["revision"]
                for p in await diff_client.list_projects()
            }
            assert revisions["two-a"] >= 1 + (i + 1)
            assert revisions["two-b"] >= 1 + (i + 1)

        snap_a = await snapshot(diff_client, "two-a")
        snap_b = await snapshot(diff_client, "two-b")
        assert_graph_intact(snap_a)
        assert_graph_intact(snap_b)
        # Identical logical projects produce identical structure: compare
        # everything except the per-checkout ID prefix, absolute path and
        # the path-derived module hash. (The hash legitimately embeds the
        # absolute path; same-root comparisons elsewhere still check it.)
        def logical(nodes: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
            return sorted(
                tuple(v for i, v in enumerate(n) if i not in (0, 4, 5))
                for n in nodes
            )
        assert logical(snap_a["nodes"]) == logical(snap_b["nodes"])
        assert len(snap_a["edges"]) == len(snap_b["edges"])
        ids_a = {n[0] for n in snap_a["nodes"]}
        ids_b = {n[0] for n in snap_b["nodes"]}
        assert all(i.startswith("two-a::") for i in ids_a)
        assert all(i.startswith("two-b::") for i in ids_b)

    async def test_restart_recovery_within_cycle(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """Edits continue to match a clean reindex after 'restart'.

        Route-level process state (the watch service) is dropped between
        edit batches to simulate an application restart.
        """
        from watcher.service import get_watch_service

        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="restart-mid"),
            BackgroundTasks(),
            diff_client,
        )
        for edit in menu[:6]:
            touched = edit(root)
            if not touched:
                continue
            get_watch_service().stop_all()  # simulate restart
            await run_incremental(diff_client, root, touched)
        final = await snapshot(diff_client, "restart-mid")
        assert_graph_intact(final)
        clean = await clean_reindex(diff_client, root, "restart-mid")
        assert comparable(final) == comparable(clean)


class TestSequentialAccumulation:
    async def test_consecutive_updates_accumulate_correctly(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """A long edit run must stay correct without intermediate repairs.

        The clean reference graph is generated exactly once, at the end,
        from the final tree state; nothing mid-sequence may use a clean
        reindex to fix incremental state.
        """
        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        key = "accumulate"
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project=key),
            BackgroundTasks(),
            diff_client,
        )

        # Deliberate mix of structural and content edits, incl. the
        # previously-failing scenarios: new file, rename, nested class.
        sequence = [
            menu[7], menu[3], menu[7], menu[9], menu[12],
        ]
        for edit in sequence:
            touched = edit(root)
            if not touched:
                continue
            results = await graph.apply_file_changes(
                [root / rel for rel in touched], diff_client
            )
            assert all(r.status == "completed" for _k, r, _a in results)

        # Package initializer removal + restoration mid-run.
        pkg_init = root / "circular" / "__init__.py"
        pkg_init.unlink()
        await graph.apply_file_changes([pkg_init], diff_client)
        pkg_init.write_text("")
        await graph.apply_file_changes([pkg_init], diff_client)

        final = await snapshot(diff_client, key)
        assert_graph_intact(final)
        clean = await clean_reindex(diff_client, root, key)
        assert_graph_intact(clean)
        assert comparable(final) == comparable(clean), (
            "accumulated incremental state diverged from a single clean index"
        )

    async def test_revision_monotonic_across_sequence(
        self, diff_client: Neo4jClient, tmp_path: Path
    ) -> None:
        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        key = "monotonic"
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project=key),
            BackgroundTasks(),
            diff_client,
        )

        last_revision = (await snapshot(diff_client, key))["revision"]
        for edit in menu[:8]:
            touched = edit(root)
            if not touched:
                continue
            results = await graph.apply_file_changes(
                [root / rel for rel in touched], diff_client
            )
            if not results:
                continue  # byte-identical no-op must not bump
            current = (await snapshot(diff_client, key))["revision"]
            assert current >= last_revision, (
                f"revision regressed: {last_revision} -> {current}"
            )
            last_revision = current


class TestSeededRandomDifferential:
    @pytest.mark.parametrize("seed", [11, 22, 33, 44, 55])
    async def test_random_edit_sequence(
        self, diff_client: Neo4jClient, tmp_path: Path, seed: int
    ) -> None:
        rng = random.Random(seed)
        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        project_key = f"seed-{seed}"

        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project=project_key),
            BackgroundTasks(),
            diff_client,
        )
        for step in range(12):
            edit = rng.choice(menu)
            touched = edit(root)
            if not touched:
                continue
            await run_incremental(diff_client, root, touched)
            step_snap = await snapshot(diff_client, project_key)
            assert_graph_intact(step_snap)

        final = await snapshot(diff_client, project_key)
        assert_graph_intact(final)
        clean = await clean_reindex(diff_client, root, project_key)
        assert_graph_intact(clean)
        assert comparable(final) == comparable(clean), (
            f"seeded random sequence diverged (seed={seed})"
        )


class TestFailedTransactionDifferential:
    async def test_interrupted_then_retried_sequence(
        self, diff_client: Neo4jClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed write mid-sequence does not corrupt the final graph."""

        menu = edit_menu()
        root = tmp_path / "repo"
        build_repository(root)
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="retry-seq"),
            BackgroundTasks(),
            diff_client,
        )

        edits = [menu[2], menu[7], menu[3]]
        for i, edit in enumerate(edits):
            touched = edit(root)
            if i == 1:
                # Fail this one update, then retry it.
                original = Neo4jClient.bulk_create_relationships

                async def flaky(self: Neo4jClient, rels: list[Any]) -> int:
                    raise RuntimeError("simulated write failure")

                monkeypatch.setattr(Neo4jClient, "bulk_create_relationships", flaky)
                # apply_file_changes is the watcher entry point and lets
                # the raw error propagate (the REST route maps it to 500).
                with pytest.raises(RuntimeError):
                    await graph.apply_file_changes(
                        [root / rel for rel in touched], diff_client
                    )
                monkeypatch.setattr(
                    Neo4jClient, "bulk_create_relationships", original
                )
            await run_incremental(diff_client, root, touched)

        final = await snapshot(diff_client, "retry-seq")
        assert_graph_intact(final)
        clean = await clean_reindex(diff_client, root, "retry-seq")
        assert comparable(final) == comparable(clean)
