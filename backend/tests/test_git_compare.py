"""Tests for canonical graph diffing and side-labeled impact analysis (Step 4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from graph_db.git_compare import (
    _collect_ast_fingerprints,
    compare_snapshots,
)
from graph_db.git_snapshot import read_two_snapshots
from parser.project_parser import ProjectParser
from tests.git_fixture import (
    build_comparison_repo,
    capture_repo_state,
)
from utils.config import get_settings


class _FakeNeo4jClient:
    def __init__(self, projects: dict[str, tuple[Path, int]]) -> None:
        self._projects = projects

    async def execute_query(
        self, query: str, parameters: dict[str, object] | None = None
    ) -> list[dict[str, object]]:
        key = str((parameters or {}).get("project_key", ""))
        entry = self._projects.get(key)
        if entry is None:
            return []
        root, revision = entry
        return [{"id": key, "root_path": str(root), "revision": revision}]


def _allow(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings.api, "allowed_parse_paths", [str(p) for p in paths])


def test_structural_fingerprint_invariance_and_sensitivity() -> None:
    """Whitespace and comments keep identical fingerprints; code changes flip them."""
    base_src = (
        b"@dec(arg=1)\n"
        b"class Box(Base):\n"
        b"    def method(self, x: int = 1) -> int:\n"
        b"        def inner() -> str:\n"
        b"            return 'ok'\n"
        b"        return x + 1\n"
    )
    reformatted_src = (
        b"# file header comment\n"
        b"@dec( arg = 1 )\n"
        b"class Box( Base ):\n"
        b"    # comment above method\n"
        b"    def method( self , x : int = 1 ) -> int :\n"
        b"        def inner( ) -> str :\n"
        b"            return 'ok'  # inline comment\n"
        b"\n"
        b"        return x+1\n"
    )
    mod_fp_a, syms_a = _collect_ast_fingerprints(base_src)
    mod_fp_b, syms_b = _collect_ast_fingerprints(reformatted_src)
    assert mod_fp_a == mod_fp_b
    assert syms_a == syms_b

    # Test sensitivity to decorator, default, annotation, base, literal, and nested child
    variants = [
        base_src.replace(b"@dec(arg=1)", b"@dec(arg=2)"),
        base_src.replace(b"x: int = 1", b"x: int = 2"),
        base_src.replace(b"x: int = 1", b"x: float = 1"),
        base_src.replace(b"-> int:", b"-> str:"),
        base_src.replace(b"class Box(Base):", b"class Box(Other):"),
        base_src.replace(b"return 'ok'", b"return 'changed'"),
    ]
    for variant in variants:
        mod_fp_v, syms_v = _collect_ast_fingerprints(variant)
        assert mod_fp_v != mod_fp_a
        assert syms_v[("class", ("Box",))][0] != syms_a[("class", ("Box",))][0]

    # Child edit propagates to parent method, class, and module (documented parent policy)
    nested_edit = base_src.replace(b"return 'ok'", b"return 'v2'")
    _, syms_nested = _collect_ast_fingerprints(nested_edit)
    assert syms_nested[("function", ("Box", "method", "inner"))][0] != syms_a[("function", ("Box", "method", "inner"))][0]
    assert syms_nested[("method", ("Box", "method"))][0] != syms_a[("method", ("Box", "method"))][0]
    assert syms_nested[("class", ("Box",))][0] != syms_a[("class", ("Box",))][0]


async def test_canonical_diff_renames_moves_edges_and_side_impact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full diff of B -> F2: moves, renames, ambiguity, edges, and side-labeled impact."""
    repo = tmp_path / "repo"
    fixture = build_comparison_repo(repo)
    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient({"cmp": (repo, 3)})
    repo_before = capture_repo_state(repo)

    # 1. B -> F1 tests line shifts, body edits, removals, renames, alias redirect, base swap
    base_s, f1_s = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=fixture.base_sha,
        target_selector=fixture.feature_1_sha,
    )
    diff_f1 = await compare_snapshots(
        base_s, f1_s, mode="commits", live_revision=3
    )

    sym_by_key = {(c.change_type, c.id): c for c in diff_f1.symbol_changes}

    # Comment insertion above controller.handle is location_changed only (NOT modified)
    assert ("location_changed", "cmp::app/controller.py::handle") in sym_by_key
    assert ("modified", "cmp::app/controller.py::handle") not in sym_by_key
    # Edge handle -> run did NOT change merely because handle shifted lines
    assert not any(
        e.relationship_type == "CALLS"
        and e.source_id == "cmp::app/controller.py::handle"
        and e.target_id == "cmp::app/service.py::run"
        for e in diff_f1.relationship_changes
    )

    # service.run body edit without signature change
    assert ("modified", "cmp::app/service.py::run") in sym_by_key

    # legacy_helper removed; new_helper added; core/legacy.py::ping renamed to heartbeat
    assert ("removed", "cmp::core/legacy.py::legacy_helper") in sym_by_key
    assert ("added", "cmp::core/legacy.py::new_helper") in sym_by_key
    renamed_ping = sym_by_key[("renamed", "cmp::core/legacy.py::heartbeat")]
    assert renamed_ping.before_id == "cmp::core/legacy.py::ping"
    assert renamed_ping.after_id == "cmp::core/legacy.py::heartbeat"
    # Same-named symbol in app/repository.py stays untouched
    assert all(c.id != "cmp::app/repository.py::ping" for c in diff_f1.symbol_changes)

    # Alias redirect: fetch -> target_a removed, fetch -> target_b added
    edge_keys = {
        (e.change_type, e.relationship_type, e.source_id, e.target_id): e
        for e in diff_f1.relationship_changes
    }
    assert ("removed", "CALLS", "cmp::app/repository.py::fetch", "cmp::core/legacy.py::target_a") in edge_keys
    assert ("added", "CALLS", "cmp::app/repository.py::fetch", "cmp::core/legacy.py::target_b") in edge_keys
    assert ("removed", "IMPORTS", "cmp::app/repository.py", "cmp::core/legacy.py::target_a") in edge_keys
    assert ("added", "IMPORTS", "cmp::app/repository.py", "cmp::core/legacy.py::target_b") in edge_keys

    # Unchanged file app/legacy_client.py lost resolution when legacy_helper was removed
    rem_legacy_call = edge_keys[
        ("removed", "CALLS", "cmp::app/legacy_client.py::call_legacy", "cmp::core/legacy.py::legacy_helper")
    ]
    assert rem_legacy_call.unchanged_caller_resolution_changed is True
    assert any(
        u.change_type == "became_unresolved"
        and u.source_id == "cmp::app/legacy_client.py::call_legacy"
        and u.reference_name == "legacy_helper"
        for u in diff_f1.unresolved_changes
    )

    # Base class change: CustomHandler -> BaseHandler removed, CustomHandler -> AltHandler added
    assert ("removed", "INHERITS", "cmp::core/models.py::CustomHandler", "cmp::core/models.py::BaseHandler") in edge_keys
    assert ("added", "INHERITS", "cmp::core/models.py::CustomHandler", "cmp::core/models.py::AltHandler") in edge_keys

    # Side-labeled impact:
    impact_by_subj = {(r.subject_id, r.side): r for r in diff_f1.impact_results}
    # Removed legacy_helper has former callers/importers on base side
    legacy_imp = impact_by_subj[("cmp::core/legacy.py::legacy_helper", "base")]
    assert [i.id for i in legacy_imp.incoming] == [
        "cmp::app/legacy_client.py",
        "cmp::app/legacy_client.py::call_legacy",
        "cmp::tests/test_flow.py",
        "cmp::tests/test_flow.py::test_legacy_flow",
    ]
    assert all(i.side == "base" for i in legacy_imp.incoming)
    assert [t.id for t in legacy_imp.affected_tests] == [
        "cmp::tests/test_flow.py",
        "cmp::tests/test_flow.py::test_legacy_flow",
    ]

    # With relationships="CALLS", only call dependents appear
    diff_f1_calls = await compare_snapshots(
        base_s, f1_s, mode="commits", live_revision=3, relationships="CALLS"
    )
    calls_impact = {(r.subject_id, r.side): r for r in diff_f1_calls.impact_results}
    legacy_calls_imp = calls_impact[("cmp::core/legacy.py::legacy_helper", "base")]
    assert [i.id for i in legacy_calls_imp.incoming] == [
        "cmp::app/legacy_client.py::call_legacy",
        "cmp::tests/test_flow.py::test_legacy_flow",
    ]

    # Newly redirected call target_b has fetch -> run -> handle (depth 1..3) and test_handle_flow at depth 4
    target_b_imp = impact_by_subj[("cmp::core/legacy.py::target_b", "target")]
    assert "cmp::app/repository.py::fetch" in [i.id for i in target_b_imp.incoming]
    assert "cmp::app/controller.py::handle" in [i.id for i in target_b_imp.incoming]
    assert all(i.side == "target" for i in target_b_imp.incoming)

    fetch_imp = impact_by_subj[("cmp::app/repository.py::fetch", "target")]
    assert "cmp::tests/test_flow.py::test_handle_flow" in [t.id for t in fetch_imp.affected_tests]

    diff_f1_d4 = await compare_snapshots(
        base_s, f1_s, mode="commits", live_revision=3, max_depth=4
    )
    impact_d4 = {(r.subject_id, r.side): r for r in diff_f1_d4.impact_results}
    assert "cmp::tests/test_flow.py::test_handle_flow" in [
        t.id for t in impact_d4[("cmp::core/legacy.py::target_b", "target")].affected_tests
    ]

    # Modified service.run evaluated on BOTH base and target sides
    assert ("cmp::app/service.py::run", "base") in impact_by_subj
    assert ("cmp::app/service.py::run", "target") in impact_by_subj
    assert "never predicts definite runtime breakage" in diff_f1.disclaimer

    # 2. F1 -> F2 tests file moves, preserved IDs, normalized edges, and ambiguous duplicates
    f1_s2, f2_s = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=fixture.feature_1_sha,
        target_selector=fixture.feature_2_sha,
    )
    diff_f2 = await compare_snapshots(f1_s2, f2_s, mode="commits", live_revision=3)
    f2_by_key = {(c.change_type, c.id): c for c in diff_f2.symbol_changes}

    moved_mod = f2_by_key[("moved", "cmp::app/relocated.py")] if ("moved", "cmp::app/relocated.py") in f2_by_key else f2_by_key[("modified", "cmp::app/relocated.py")]
    assert moved_mod.before_id == "cmp::app/movable.py"
    assert moved_mod.before_path == "app/movable.py"
    assert moved_mod.after_path == "app/relocated.py"

    # keep_me stayed unchanged across the file move -> moved
    keep_me = f2_by_key[("moved", "cmp::app/relocated.py::keep_me")]
    assert keep_me.before_id == "cmp::app/movable.py::keep_me"
    assert keep_me.content_changed is False
    assert keep_me.path_changed is True

    # evolve_me moved AND modified
    evolve_me = f2_by_key[("modified", "cmp::app/relocated.py::evolve_me")]
    assert evolve_me.before_id == "cmp::app/movable.py::evolve_me"
    assert evolve_me.content_changed is True
    assert evolve_me.path_changed is True

    # Normalized move means consume -> keep_me / evolve_me did NOT invent spurious CALLS changes
    assert not any(
        e.source_id == "cmp::app/consumer.py::consume"
        and e.target_id in ("cmp::app/relocated.py::keep_me", "cmp::app/relocated.py::evolve_me")
        for e in diff_f2.relationship_changes
    )

    # Ambiguous duplicates dup_one/dup_two vs dup_alpha/dup_beta stay removed + added
    assert ("removed", "cmp::core/dup_one.py::dup_worker") in f2_by_key
    assert ("removed", "cmp::core/dup_two.py::dup_worker") in f2_by_key
    assert ("added", "cmp::core/dup_alpha.py::dup_worker") in f2_by_key
    assert ("added", "cmp::core/dup_beta.py::dup_worker") in f2_by_key
    assert diff_f2.summary.rename_ambiguous_count > 0

    # Raw source code never leaks into serialized comparison output
    payload_text = json.dumps(diff_f1.model_dump())
    assert "return fetch(item_id + 1)" not in payload_text
    assert str(tmp_path) not in payload_text
    assert capture_repo_state(repo) == repo_before


async def test_identical_graphs_reversal_symmetry_and_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical snapshots produce an empty diff; reversal swaps add/remove counts."""
    repo = tmp_path / "repo"
    fixture = build_comparison_repo(repo)
    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient({"cmp": (repo, 1)})

    same_b, same_t = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=fixture.base_sha,
        target_selector=fixture.base_sha,
    )
    empty_diff = await compare_snapshots(same_b, same_t, mode="commits", live_revision=1)
    assert empty_diff.symbol_changes == []
    assert empty_diff.relationship_changes == []
    assert empty_diff.unresolved_changes == []
    assert empty_diff.impact_results == []
    assert empty_diff.summary.symbols_added == 0
    assert empty_diff.summary.symbols_removed == 0
    assert empty_diff.summary.edges_added == 0
    assert empty_diff.summary.edges_removed == 0

    # Reversal symmetry B -> F2 vs F2 -> B
    b_snap, f2_snap = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=fixture.base_sha,
        target_selector=fixture.feature_2_sha,
    )
    fwd = await compare_snapshots(b_snap, f2_snap, mode="commits", live_revision=1)
    rev = await compare_snapshots(f2_snap, b_snap, mode="commits", live_revision=1)

    assert fwd.summary.symbols_added == rev.summary.symbols_removed
    assert fwd.summary.symbols_removed == rev.summary.symbols_added
    assert fwd.summary.symbols_modified == rev.summary.symbols_modified
    assert fwd.summary.symbols_moved == rev.summary.symbols_moved
    assert fwd.summary.symbols_renamed == rev.summary.symbols_renamed
    assert fwd.summary.edges_added == rev.summary.edges_removed
    assert fwd.summary.edges_removed == rev.summary.edges_added

    # Parity with direct clean ProjectParser run on a materialized snapshot
    with f2_snap.materialized_directory() as clean_dir:
        pp = ProjectParser(clean_dir, project_key="cmp")
        _pkgs, modules, rels = pp.parse_project()
        assert len(modules) == f2_snap.endpoint.file_count
        assert all(m.id.startswith("cmp::") for m in modules)
        assert all(str(clean_dir) not in r.source_id for r in rels)
