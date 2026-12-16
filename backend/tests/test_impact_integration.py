"""Real Neo4j integration tests for Phase 5 change impact analysis."""

import asyncio
import json
import shutil
from collections.abc import AsyncIterator, Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import BackgroundTasks

from api.dependencies import require_neo4j_client
from api.main import app
from api.routes import graph
from graph_db.impact_service import ImpactRetryableError, impact_service
from graph_db.neo4j_client import Neo4jClient
from tests.conftest import NEO4J_IT_PASSWORD
from utils.config import get_settings

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "impact_pkg"
EXPECTED_PATH = Path(__file__).parent / "fixtures" / "impact_expected.json"


async def _commit_during_first_frontier(
    client: Neo4jClient,
    reader: Callable[[], Coroutine[Any, Any, Any]],
    writer: Neo4jClient,
    mutate: Callable[[], list[Path]],
) -> Any:
    """Pause the first traversal hop, commit ``mutate``, then resume."""
    entered = asyncio.Event()
    release = asyncio.Event()
    original = client.get_dependency_frontier
    calls = 0

    async def pause_first(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)  # type: ignore[arg-type]

    client.get_dependency_frontier = pause_first  # type: ignore[assignment]
    read_task: asyncio.Task[Any] = asyncio.create_task(reader())
    try:
        await asyncio.wait_for(entered.wait(), timeout=30)
        await graph.apply_file_changes(mutate(), writer)
        release.set()
        return await asyncio.wait_for(read_task, timeout=30)
    finally:
        release.set()
        if not read_task.done():
            read_task.cancel()
        client.get_dependency_frontier = original  # type: ignore[method-assign]


async def _commit_during_first_node_read(
    client: Neo4jClient,
    reader: Callable[[], Coroutine[Any, Any, Any]],
    writer: Neo4jClient,
    mutate: Callable[[], list[Path]],
) -> Any:
    """Pause after the first metadata lookup, commit, then resume."""
    entered = asyncio.Event()
    release = asyncio.Event()
    original = client.get_impact_node
    calls = 0

    async def pause_first(node_id: str) -> dict[str, Any] | None:
        nonlocal calls
        record = await original(node_id)
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return record

    client.get_impact_node = pause_first  # type: ignore[method-assign]
    read_task: asyncio.Task[Any] = asyncio.create_task(reader())
    try:
        await asyncio.wait_for(entered.wait(), timeout=30)
        await graph.apply_file_changes(mutate(), writer)
        release.set()
        return await asyncio.wait_for(read_task, timeout=30)
    finally:
        release.set()
        if not read_task.done():
            read_task.cancel()
        client.get_impact_node = original  # type: ignore[method-assign]


@pytest.fixture()
async def impact_client(
    neo4j_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Neo4jClient]:
    settings = get_settings()
    monkeypatch.setattr(
        settings.api, "allowed_parse_paths", [str(tmp_path), str(FIXTURE_DIR)]
    )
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


async def _index_impact_and_second_project(
    db: Neo4jClient, tmp_path: Path
) -> tuple[Path, Path]:
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    shutil.copytree(FIXTURE_DIR, primary)
    shutil.copytree(FIXTURE_DIR, secondary)

    await graph.parse_codebase(
        graph.ParseRequest(path=str(primary), project="impact"),
        BackgroundTasks(),
        db,
    )
    await graph.parse_codebase(
        graph.ParseRequest(path=str(secondary), project="impact_other"),
        BackgroundTasks(),
        db,
    )
    return primary, secondary


class TestImpactIntegration:
    async def test_hand_reviewed_fixture_expectations(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        expected = json.loads(EXPECTED_PATH.read_text())
        await _index_impact_and_second_project(impact_client, tmp_path)

        app.dependency_overrides[require_neo4j_client] = lambda: impact_client
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as http:
                # 1. repository.fetch CALLS-only depth 1 & depth 2
                fetch_id = expected["repository_fetch_calls_only"]["start_id"]
                r1 = await http.get(
                    f"/graph/impact/{fetch_id}",
                    params={"max_depth": 1, "relationships": "CALLS"},
                )
                assert r1.status_code == 200
                b1 = r1.json()
                assert b1["project"] == "impact"
                assert b1["revision"] == 1
                assert b1["semantics"] == "static_reachability"
                assert [n["id"] for n in b1["incoming"]] == [
                    x["id"]
                    for x in expected["repository_fetch_calls_only"]["incoming_depth_1"]
                ]
                assert [n["id"] for n in b1["outgoing"]] == [
                    x["id"]
                    for x in expected["repository_fetch_calls_only"]["outgoing_depth_1"]
                ]
                assert b1["incoming"][0]["path"] == expected[
                    "repository_fetch_calls_only"
                ]["incoming_depth_1"][0]["path"]

                r2 = await http.get(
                    f"/graph/impact/{fetch_id}",
                    params={"max_depth": 2, "relationships": "CALLS"},
                )
                assert r2.status_code == 200
                b2 = r2.json()
                exp_d2 = expected["repository_fetch_calls_only"]["incoming_depth_2"]
                assert [(n["id"], n["depth"]) for n in b2["incoming"]] == [
                    (x["id"], x["depth"]) for x in exp_d2
                ]
                for actual, exp_item in zip(b2["incoming"], exp_d2, strict=True):
                    assert actual["path"] == exp_item["path"]
                all_ids = {n["id"] for n in b2["incoming"] + b2["outgoing"]}
                for excluded in expected["repository_fetch_calls_only"]["excluded_ids"]:
                    assert excluded not in all_ids
                assert not any(nid.startswith("impact_other::") for nid in all_ids)

                # 2. CALLS + IMPORTS separation
                r_imp = await http.get(
                    f"/graph/impact/{fetch_id}",
                    params={"max_depth": 2, "relationships": "CALLS,IMPORTS"},
                )
                assert r_imp.status_code == 200
                got_imp_ids = {n["id"] for n in r_imp.json()["incoming"]}
                assert got_imp_ids == set(
                    expected["repository_fetch_calls_and_imports"][
                        "incoming_depth_2_ids"
                    ]
                )
                assert "impact::service.py::auxiliary" not in got_imp_ids

                # 3. Direct callers & callees endpoints
                r_callers = await http.get(f"/graph/callers/{fetch_id}")
                assert r_callers.status_code == 200
                assert [c["id"] for c in r_callers.json()["callers"]] == [
                    "impact::service.py::run"
                ]

                r_callees = await http.get(f"/graph/callees/{fetch_id}")
                assert r_callees.status_code == 200
                assert [c["id"] for c in r_callees.json()["callees"]] == [
                    "impact::database.py::read"
                ]

                # 4. Shortest path controller.handle -> database.read
                sp_exp = expected["shortest_path_handle_to_read"]
                r_sp = await http.get(
                    "/graph/dependency-path",
                    params={
                        "from": sp_exp["from_id"],
                        "to": sp_exp["to_id"],
                        "relationships": "CALLS",
                    },
                )
                assert r_sp.status_code == 200
                sp_body = r_sp.json()
                assert sp_body["found"] is True
                assert sp_body["depth"] == sp_exp["depth"]
                assert sp_body["path"] == sp_exp["path"]
                assert [n["id"] for n in sp_body["nodes"]] == sp_exp["node_ids"]

                # 5. Affected tests heuristic
                r_tests = await http.get(
                    f"/graph/affected-tests/{fetch_id}",
                    params={"max_depth": 3, "relationships": "CALLS"},
                )
                assert r_tests.status_code == 200
                tb = r_tests.json()
                assert tb["detection_method"] == "naming_heuristic"
                assert tb["tests"][0]["id"] == expected[
                    "repository_fetch_calls_only"
                ]["affected_tests"][0]["id"]
                assert tb["tests"][0]["path"] == expected[
                    "repository_fetch_calls_only"
                ]["affected_tests"][0]["path"]

                # 6. Diamond deterministic tie-breaking & deduplication
                d_exp = expected["diamond_tie_breaking"]
                r_dia = await http.get(
                    f"/graph/impact/{d_exp['start_id']}",
                    params={"max_depth": 3, "relationships": "CALLS"},
                )
                assert r_dia.status_code == 200
                dia_items = r_dia.json()["incoming"]
                assert [x["id"] for x in dia_items].count(
                    "impact::diamond_top.py::entry"
                ) == 1
                entry_item = next(
                    x for x in dia_items if x["id"] == "impact::diamond_top.py::entry"
                )
                assert entry_item["depth"] == 2
                assert entry_item["path"] == d_exp["incoming_depth_2_entry_path"]

                r_dia_sp = await http.get(
                    "/graph/dependency-path",
                    params={
                        "from": d_exp["shortest_path_top_to_bottom"]["from_id"],
                        "to": d_exp["shortest_path_top_to_bottom"]["to_id"],
                        "relationships": "CALLS",
                    },
                )
                assert r_dia_sp.status_code == 200
                assert r_dia_sp.json()["path"] == d_exp["incoming_depth_2_entry_path"]

                # 7. Cycle termination & start exclusion
                cyc = expected["cycle_termination"]
                r_cyc = await http.get(
                    f"/graph/impact/{cyc['start_id']}",
                    params={"max_depth": cyc["max_depth"], "relationships": "CALLS"},
                )
                assert r_cyc.status_code == 200
                assert [x["id"] for x in r_cyc.json()["incoming"]] == cyc[
                    "incoming_ids"
                ]
                assert [x["id"] for x in r_cyc.json()["outgoing"]] == cyc[
                    "outgoing_ids"
                ]

                # 8. Imported alias + same-named function isolation
                alias_exp = expected["imported_alias_and_same_name_disambiguation"]
                r_alias = await http.get(
                    f"/graph/impact/{alias_exp['start_id']}",
                    params={"max_depth": 2, "relationships": "CALLS"},
                )
                assert r_alias.status_code == 200
                assert [x["id"] for x in r_alias.json()["incoming"]] == alias_exp[
                    "incoming_depth_1_ids"
                ]

                # 9. Inheritance
                inh = expected["inheritance"]
                r_inh = await http.get(
                    f"/graph/impact/{inh['start_id']}",
                    params={"max_depth": 2, "relationships": "INHERITS"},
                )
                assert r_inh.status_code == 200
                assert [x["id"] for x in r_inh.json()["incoming"]] == inh[
                    "incoming_depth_1_ids"
                ]

                # 10. Class & module ownership expansion
                cls_exp = expected["class_ownership_expansion"]
                r_cls = await http.get(
                    f"/graph/impact/{cls_exp['start_id']}",
                    params={"max_depth": 1, "relationships": "CALLS,INHERITS"},
                )
                assert r_cls.status_code == 200
                assert [x["id"] for x in r_cls.json()["incoming"]] == cls_exp[
                    "incoming_depth_1_ids"
                ]
                assert [x["id"] for x in r_cls.json()["outgoing"]] == cls_exp[
                    "outgoing_depth_1_ids"
                ]
                r_method = await http.get(
                    f"/graph/impact/{cls_exp['owned_method_target_id']}",
                    params={"max_depth": 1, "relationships": "CALLS"},
                )
                assert r_method.status_code == 200
                assert [x["id"] for x in r_method.json()["incoming"]] == cls_exp[
                    "owned_method_incoming_depth_1_ids"
                ]

                mod_exp = expected["module_ownership_expansion"]
                r_mod = await http.get(
                    f"/graph/impact/{mod_exp['start_id']}",
                    params={"max_depth": 1, "relationships": "CALLS"},
                )
                assert r_mod.status_code == 200
                mod_body = r_mod.json()
                assert mod_body["incoming"][0]["id"] == mod_exp["incoming_depth_1"][0]["id"]
                assert mod_body["incoming"][0]["depth"] == 1
                assert mod_body["incoming"][0]["via_owned_symbol"] == mod_exp[
                    "incoming_depth_1"
                ][0]["via_owned_symbol"]
                assert mod_body["incoming"][0]["path"] == mod_exp[
                    "incoming_depth_1"
                ][0]["path"]
                assert mod_body["outgoing"][0]["path"] == mod_exp[
                    "outgoing_depth_1"
                ][0]["path"]
        finally:
            app.dependency_overrides.clear()

    async def test_pagination_validation_slashed_project_and_empty_paths(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "slashed"
        shutil.copytree(FIXTURE_DIR, root)
        key = "github.com/owner/repo"
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project=key),
            BackgroundTasks(),
            impact_client,
        )

        app.dependency_overrides[require_neo4j_client] = lambda: impact_client
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as http:
                fetch_id = f"{key}::repository.py::fetch"
                p1 = await http.get(
                    f"/graph/impact/{fetch_id}",
                    params={"max_depth": 2, "relationships": "CALLS", "limit": 1, "offset": 0},
                )
                assert p1.status_code == 200
                b1 = p1.json()
                assert b1["total_incoming"] == 3
                assert b1["has_more_incoming"] is True
                assert [x["id"] for x in b1["incoming"]] == [f"{key}::service.py::run"]

                p2 = await http.get(
                    f"/graph/impact/{fetch_id}",
                    params={"max_depth": 2, "relationships": "CALLS", "limit": 2, "offset": 1},
                )
                assert p2.status_code == 200
                b2 = p2.json()
                assert b2["has_more_incoming"] is False
                assert [x["id"] for x in b2["incoming"]] == [
                    f"{key}::controller.py::handle",
                    f"{key}::tests/test_service.py::test_run",
                ]

                # Unreachable dependency path returns found=False, empty path
                unreach = await http.get(
                    "/graph/dependency-path",
                    params={
                        "from": f"{key}::unrelated.py::entry",
                        "to": f"{key}::database.py::read",
                    },
                )
                assert unreach.status_code == 200
                assert unreach.json()["found"] is False
                assert unreach.json()["path"] == []

                # Error cases: missing node, invalid depth, invalid relationship
                assert (await http.get(f"/graph/impact/{key}::missing.py::fn")).status_code == 404
                assert (
                    await http.get(f"/graph/impact/{fetch_id}", params={"max_depth": 0})
                ).status_code == 422
                assert (
                    await http.get(f"/graph/impact/{fetch_id}", params={"max_depth": 11})
                ).status_code == 422
                assert (
                    await http.get(
                        f"/graph/impact/{fetch_id}", params={"relationships": "CONTAINS"}
                    )
                ).status_code == 400
        finally:
            app.dependency_overrides.clear()

    async def test_updates_advance_revision_and_concurrent_reads_stay_consistent(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        primary, _secondary = await _index_impact_and_second_project(
            impact_client, tmp_path
        )
        fetch_id = "impact::repository.py::fetch"
        initial = await impact_service.analyze_impact(
            impact_client, fetch_id, max_depth=2, relationships="CALLS"
        )
        assert initial.revision == 1
        assert [i.id for i in initial.incoming] == [
            "impact::service.py::run",
            "impact::controller.py::handle",
            "impact::tests/test_service.py::test_run",
        ]

        # Add a new direct caller and update incrementally -> revision 2.
        extra = primary / "extra_caller.py"
        extra.write_text(
            "from repository import fetch\n\n\ndef invoke_direct() -> str:\n    return fetch()\n"
        )

        # Run concurrent impact reads alongside the incremental commit and
        # verify every response observes a consistent (graph, revision) pair.
        async def reader_loop() -> list[tuple[int, list[str]]]:
            observed: list[tuple[int, list[str]]] = []
            for _ in range(8):
                res = await impact_service.analyze_impact(
                    impact_client, fetch_id, max_depth=2, relationships="CALLS"
                )
                observed.append((res.revision, [item.id for item in res.incoming]))
                await asyncio.sleep(0.005)
            return observed

        read_task = asyncio.create_task(reader_loop())
        await asyncio.sleep(0.01)
        upd = await graph.update_changed_files(
            graph.UpdateRequest(paths=[str(extra)]), impact_client
        )
        assert upd.status == "completed"
        assert upd.revision == 2
        observations = await read_task

        for rev, ids in observations:
            if rev == 1:
                assert "impact::extra_caller.py::invoke_direct" not in ids
            elif rev == 2:
                assert "impact::extra_caller.py::invoke_direct" in ids
            else:
                pytest.fail(f"Unexpected revision {rev}")

        after = await impact_service.analyze_impact(
            impact_client, fetch_id, max_depth=2, relationships="CALLS"
        )
        assert after.revision == 2
        assert "impact::extra_caller.py::invoke_direct" in [i.id for i in after.incoming]

    async def test_read_does_not_pair_old_revision_with_a_newer_caller(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """A response marked revision N must not contain a caller committed at N+1.

        The writer is a second client on the same disposable database. The
        reader is paused inside the first dependency traversal, after it has
        already captured the revision, until the writer commits.
        """
        root = tmp_path / "one"
        root.mkdir()
        (root / "library.py").write_text("def helper() -> int:\n    return 1\n")
        (root / "caller.py").write_text(
            "from library import helper\n\n\ndef run() -> int:\n    return helper()\n"
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="one"),
            BackgroundTasks(),
            impact_client,
        )
        helper_id = "one::library.py::helper"
        caller_id = "one::caller.py::run"
        added_id = "one::new.py::another"

        initial = await impact_service.analyze_impact(
            impact_client, helper_id, relationships="CALLS"
        )
        assert initial.revision == 1
        assert [item.id for item in initial.incoming] == [caller_id]

        writer = Neo4jClient()
        assert await writer.connect(timeout=10.0)
        entered = asyncio.Event()
        release = asyncio.Event()
        original = impact_client.get_dependency_frontier
        calls = 0

        async def pause_first_frontier(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return await original(*args, **kwargs)  # type: ignore[arg-type]

        impact_client.get_dependency_frontier = pause_first_frontier  # type: ignore[assignment]
        read_task = asyncio.create_task(
            impact_service.analyze_impact(
                impact_client, helper_id, relationships="CALLS"
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=30)
            new_path = root / "new.py"
            new_path.write_text(
                "from library import helper\n\n\n"
                "def another() -> int:\n"
                "    return helper()\n"
            )
            committed = await graph.apply_file_changes([new_path], writer)
            assert committed and committed[0][0] == "one"
            assert committed[0][1].revision == 2
            assert await writer.get_project_revision("one") == 2
            release.set()
            result = await asyncio.wait_for(read_task, timeout=30)
        finally:
            release.set()
            if not read_task.done():
                read_task.cancel()
                try:
                    await read_task
                except asyncio.CancelledError:
                    pass
            impact_client.get_dependency_frontier = original  # type: ignore[method-assign]
            await writer.close()

        incoming_ids = [item.id for item in result.incoming]
        if result.revision == 1:
            assert incoming_ids == [caller_id]
        elif result.revision == 2:
            assert incoming_ids == [caller_id, added_id]
        else:
            pytest.fail(
                f"revision {result.revision} is not a consistent pair "
                f"for callers {incoming_ids}"
            )
        assert not (result.revision == 1 and added_id in incoming_ids)

        fresh = await impact_service.analyze_impact(
            impact_client, helper_id, relationships="CALLS"
        )
        assert fresh.revision == 2
        assert [item.id for item in fresh.incoming] == [caller_id, added_id]

    async def test_deleted_caller_is_not_reported_at_the_previous_revision(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "one"
        root.mkdir()
        (root / "library.py").write_text("def helper() -> int:\n    return 1\n")
        caller = root / "caller.py"
        caller.write_text(
            "from library import helper\n\n\ndef run() -> int:\n    return helper()\n"
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="one"),
            BackgroundTasks(),
            impact_client,
        )
        helper_id = "one::library.py::helper"
        caller_id = "one::caller.py::run"
        entered = asyncio.Event()
        release = asyncio.Event()
        original = impact_client.get_dependency_frontier
        calls = 0

        async def pause_first(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return await original(*args, **kwargs)  # type: ignore[arg-type]

        impact_client.get_dependency_frontier = pause_first  # type: ignore[assignment]
        writer = Neo4jClient()
        assert await writer.connect(timeout=10.0)
        read_task = asyncio.create_task(
            impact_service.analyze_impact(
                impact_client, helper_id, relationships="CALLS"
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=30)
            caller.unlink()
            committed = await graph.apply_file_changes([caller], writer)
            assert committed[0][1].revision == 2
            release.set()
            result = await asyncio.wait_for(read_task, timeout=30)
        finally:
            release.set()
            if not read_task.done():
                read_task.cancel()
            impact_client.get_dependency_frontier = original  # type: ignore[method-assign]
            await writer.close()

        ids = [item.id for item in result.incoming]
        if result.revision == 1:
            assert ids == [caller_id]
        elif result.revision == 2:
            assert ids == []
        else:
            pytest.fail(f"revision {result.revision} with callers {ids}")

    async def test_sustained_writes_are_retryable(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "one"
        root.mkdir()
        (root / "library.py").write_text("def helper() -> int:\n    return 1\n")
        (root / "caller.py").write_text(
            "from library import helper\n\n\ndef run() -> int:\n    return helper()\n"
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="one"),
            BackgroundTasks(),
            impact_client,
        )
        releases: asyncio.Queue[asyncio.Event] = asyncio.Queue()
        original = impact_client.get_dependency_frontier

        async def pause_every(*args: object, **kwargs: object) -> object:
            gate = asyncio.Event()
            await releases.put(gate)
            await gate.wait()
            return await original(*args, **kwargs)  # type: ignore[arg-type]

        impact_client.get_dependency_frontier = pause_every  # type: ignore[assignment]
        writer = Neo4jClient()
        assert await writer.connect(timeout=10.0)
        read_task: asyncio.Task[object] = asyncio.create_task(
            impact_service.analyze_impact(
                impact_client,
                "one::library.py::helper",
                relationships="CALLS",
            )
        )
        writes = 0
        try:
            while True:
                getter = asyncio.create_task(releases.get())
                done, _pending = await asyncio.wait(
                    {getter, read_task},
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=30,
                )
                if getter not in done:
                    getter.cancel()
                    break
                gate = getter.result()
                writes += 1
                extra = root / f"extra_{writes}.py"
                extra.write_text(
                    "from library import helper\n\n\n"
                    f"def extra_{writes}() -> int:\n    return helper()\n"
                )
                committed = await graph.apply_file_changes([extra], writer)
                assert committed[0][1].revision == writes + 1
                gate.set()
            with pytest.raises(ImpactRetryableError) as raised:
                await read_task
            assert raised.value.project_key == "one"
            assert writes >= 2
        finally:
            if not read_task.done():
                read_task.cancel()
            impact_client.get_dependency_frontier = original  # type: ignore[method-assign]
            await writer.close()

    async def test_callees_tests_and_same_node_path_keep_one_revision(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        root = tmp_path / "one"
        root.mkdir()
        library = root / "library.py"
        caller = root / "caller.py"
        library.write_text("def helper() -> int:\n    return 1\n")
        caller.write_text(
            "from library import helper\n\n\ndef run() -> int:\n    return helper()\n"
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="one"),
            BackgroundTasks(),
            impact_client,
        )
        helper_id = "one::library.py::helper"
        caller_id = "one::caller.py::run"
        writer = Neo4jClient()
        assert await writer.connect(timeout=10.0)
        try:
            def add_another() -> list[Path]:
                path = root / "new.py"
                path.write_text(
                    "from library import helper\n\n\n"
                    "def another() -> int:\n    return helper()\n"
                )
                return [path]

            callers = await _commit_during_first_frontier(
                impact_client,
                lambda: impact_service.get_callers(impact_client, helper_id),
                writer,
                add_another,
            )
            assert callers.revision == 2
            assert [item.id for item in callers.callers] == [
                caller_id,
                "one::new.py::another",
            ]

            def add_other_callee() -> list[Path]:
                library.write_text(
                    "def helper() -> int:\n    return 1\n\n\n"
                    "def other() -> int:\n    return 2\n"
                )
                caller.write_text(
                    "from library import helper, other\n\n\n"
                    "def run() -> int:\n    return helper() + other()\n"
                )
                return [library, caller]

            callees = await _commit_during_first_frontier(
                impact_client,
                lambda: impact_service.get_callees(impact_client, caller_id),
                writer,
                add_other_callee,
            )
            assert callees.revision == 3
            assert [item.id for item in callees.callees] == [
                helper_id,
                "one::library.py::other",
            ]

            def add_test() -> list[Path]:
                path = root / "tests" / "test_helper.py"
                path.parent.mkdir(exist_ok=True)
                path.write_text(
                    "from library import helper\n\n\n"
                    "def test_helper() -> None:\n    assert helper() == 1\n"
                )
                return [path]

            tests = await _commit_during_first_frontier(
                impact_client,
                lambda: impact_service.get_affected_tests(
                    impact_client, helper_id
                ),
                writer,
                add_test,
            )
            assert tests.revision == 4
            assert [item.id for item in tests.tests] == [
                "one::tests/test_helper.py",
                "one::tests/test_helper.py::test_helper",
            ]

            def shift_helper() -> list[Path]:
                library.write_text("# shifted\n" + library.read_text())
                return [library]

            shifted = await _commit_during_first_node_read(
                impact_client,
                lambda: impact_service.get_dependency_path(
                    impact_client, helper_id, helper_id
                ),
                writer,
                shift_helper,
            )
            assert shifted.revision == 5
            assert shifted.found is True
            assert shifted.depth == 0
            assert shifted.from_node.line_number == 2
            assert shifted.to_node.line_number == 2
            assert shifted.path == []
        finally:
            await writer.close()

    async def test_ownership_path_keeps_stored_directions_and_one_chain(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """Module impact must show the call and the real CONTAINS edges.

        The caller and the owning module both meet at the helper. Walking
        every returned edge in its traversal direction is continuous, the
        helper appears once, and no CONTAINS edge is stored backwards.
        """
        root = tmp_path / "owned"
        root.mkdir()
        (root / "leaf.py").write_text("def read() -> int:\n    return 1\n")
        (root / "library.py").write_text(
            "from leaf import read\n\n\n"
            "def helper() -> int:\n"
            "    return read()\n\n\n"
            "def unused() -> int:\n"
            "    return 0\n\n\n"
            "class Outer:\n"
            "    class Inner:\n"
            "        def method(self) -> int:\n"
            "            return read()\n"
        )
        (root / "caller.py").write_text(
            "from library import helper\n"
            "from library import Outer\n\n\n"
            "def run() -> int:\n"
            "    return helper()\n\n\n"
            "def call_method() -> int:\n"
            "    return Outer.Inner.method()\n"
        )
        (root / "mid.py").write_text(
            "from caller import run\n\n\n"
            "def entry() -> int:\n"
            "    return run()\n"
        )
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="one"),
            BackgroundTasks(),
            impact_client,
        )

        module_id = "one::library.py"
        helper_id = "one::library.py::helper"
        method_id = "one::library.py::Outer::Inner::method"
        caller_id = "one::caller.py::run"
        method_caller_id = "one::caller.py::call_method"
        entry_id = "one::mid.py::entry"
        read_id = "one::leaf.py::read"
        unused_id = "one::library.py::unused"

        result = await impact_service.analyze_impact(
            impact_client, module_id, max_depth=2, relationships="CALLS"
        )
        by_id = {item.id: item for item in result.incoming}
        assert unused_id not in by_id
        assert unused_id not in {item.id for item in result.outgoing}

        run_item = by_id[caller_id]
        assert run_item.depth == 1
        assert _walk_impact_path(run_item.path) == [caller_id, helper_id, module_id]
        assert [edge.relationship_type for edge in run_item.path] == ["CALLS", "CONTAINS"]
        assert run_item.path[1].source_id == module_id
        assert run_item.path[1].target_id == helper_id
        assert run_item.path[1].traversal == "reverse"

        method_item = by_id[method_caller_id]
        assert method_item.depth == 1
        assert _walk_impact_path(method_item.path) == [
            method_caller_id,
            method_id,
            "one::library.py::Outer::Inner",
            "one::library.py::Outer",
            module_id,
        ]
        assert [edge.relationship_type for edge in method_item.path] == [
            "CALLS",
            "CONTAINS",
            "CONTAINS",
            "CONTAINS",
        ]
        assert all(edge.traversal == "reverse" for edge in method_item.path[1:])
        assert all(edge.source_id != edge.target_id for edge in method_item.path)

        entry_item = by_id[entry_id]
        assert entry_item.depth == 2
        assert _walk_impact_path(entry_item.path) == [
            entry_id,
            caller_id,
            helper_id,
            module_id,
        ]

        direct = await impact_service.analyze_impact(
            impact_client, helper_id, max_depth=1, relationships="CALLS"
        )
        direct_caller = next(item for item in direct.incoming if item.id == caller_id)
        assert _walk_impact_path(direct_caller.path) == [caller_id, helper_id]
        assert [edge.relationship_type for edge in direct_caller.path] == ["CALLS"]
        assert direct_caller.path[0].traversal == "forward"

        outgoing = next(item for item in result.outgoing if item.id == read_id)
        assert outgoing.depth == 1
        assert _walk_impact_path(outgoing.path) == [module_id, helper_id, read_id]
        assert [edge.relationship_type for edge in outgoing.path] == ["CONTAINS", "CALLS"]
        assert all(edge.traversal == "forward" for edge in outgoing.path)

        for edge in (*run_item.path, *method_item.path, *outgoing.path):
            rows = await impact_client.execute_query(
                "MATCH (a {id: $src})-[r]->(b {id: $dst}) "
                "WHERE type(r) = $rel RETURN count(r) AS n",
                {
                    "src": edge.source_id,
                    "dst": edge.target_id,
                    "rel": edge.relationship_type,
                },
            )
            assert rows[0]["n"] >= 1
            if edge.relationship_type == "CONTAINS":
                swapped = await impact_client.execute_query(
                    "MATCH (a {id: $src})-[r:CONTAINS]->(b {id: $dst}) RETURN count(r) AS n",
                    {"src": edge.target_id, "dst": edge.source_id},
                )
                assert swapped[0]["n"] == 0


def _nested_caller(depth: int) -> str:
    """Nest ``depth`` functions. The innermost one calls ``helper``."""
    source = "from library import helper\n"
    source += "".join("    " * i + f"def f{i}():\n" for i in range(depth))
    source += "    " * depth + "return helper()\n"
    return source


class TestOwnershipDepth:
    async def test_ownership_depth_reports_omitted_descendants(
        self, impact_client: Neo4jClient, tmp_path: Path
    ) -> None:
        """Eight nested functions hide the inner CALLS edge unless truncation is set.

        Five and six levels stay complete. Six is the ownership limit and has
        no omitted child. Eight stops early and must not look like a module
        with no callees.
        """
        root = tmp_path / "depth"
        root.mkdir()
        (root / "library.py").write_text("def helper() -> int:\n    return 1\n")
        for depth, name in ((5, "below.py"), (6, "exact.py"), (8, "deep.py")):
            (root / name).write_text(_nested_caller(depth))
        await graph.parse_codebase(
            graph.ParseRequest(path=str(root), project="one"),
            BackgroundTasks(),
            impact_client,
        )
        helper_id = "one::library.py::helper"
        inner = "one::deep.py::" + "::".join(f"f{i}" for i in range(8))
        calls = await impact_client.execute_query(
            "MATCH (a {id: $src})-[r:CALLS]->(b {id: $dst}) RETURN count(r) AS n",
            {"src": inner, "dst": helper_id},
        )
        assert calls[0]["n"] >= 1

        below = await impact_service.analyze_impact(
            impact_client, "one::below.py", max_depth=1, relationships="CALLS"
        )
        assert below.truncated is False
        assert [item.id for item in below.outgoing] == [helper_id]

        exact = await impact_service.analyze_impact(
            impact_client, "one::exact.py", max_depth=1, relationships="CALLS"
        )
        assert exact.truncated is False
        assert [item.id for item in exact.outgoing] == [helper_id]

        deep = await impact_service.analyze_impact(
            impact_client, "one::deep.py", max_depth=1, relationships="CALLS"
        )
        assert not (deep.outgoing == [] and deep.truncated is False)
        assert deep.truncated is True
        assert all(item.id.startswith("one::") for item in deep.incoming + deep.outgoing)
        assert [item.id for item in deep.outgoing] == sorted(item.id for item in deep.outgoing)


def _walk_impact_path(path: list[Any]) -> list[str]:
    """Walk stored edges. Reverse is a display direction, not a new edge."""
    nodes: list[str] = []
    for index, edge in enumerate(path):
        traversal = getattr(edge, "traversal", "forward")
        start = edge.source_id if traversal == "forward" else edge.target_id
        end = edge.target_id if traversal == "forward" else edge.source_id
        if index == 0:
            nodes.append(start)
        else:
            assert nodes[-1] == start
        nodes.append(end)
    return nodes
