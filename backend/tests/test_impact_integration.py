"""Real Neo4j integration tests for Phase 5 change impact analysis."""

import asyncio
import json
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import BackgroundTasks

from api.dependencies import require_neo4j_client
from api.main import app
from api.routes import graph
from graph_db.impact_service import impact_service
from graph_db.neo4j_client import Neo4jClient
from tests.conftest import NEO4J_IT_PASSWORD
from utils.config import get_settings

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "impact_pkg"
EXPECTED_PATH = Path(__file__).parent / "fixtures" / "impact_expected.json"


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
