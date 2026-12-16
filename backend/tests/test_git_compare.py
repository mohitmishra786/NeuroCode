"""Tests for canonical graph diffing and side-labeled impact analysis (Step 4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from graph_db.git_compare import (
    ComparisonGraphResult,
    _collect_ast_fingerprints,
    compare_snapshots,
)
from graph_db.git_snapshot import read_two_snapshots
from parser.project_parser import ProjectParser
from tests.git_fixture import (
    build_comparison_repo,
    capture_repo_state,
    run_git,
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


def _init_temp_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, ["init", "-b", "main"])
    run_git(repo, ["config", "user.name", "NeuroCode Test"])
    run_git(repo, ["config", "user.email", "test@neurocode.local"])
    run_git(repo, ["config", "commit.gpgsign", "false"])


def _commit_single_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    file_path = repo / rel_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")
    run_git(repo, ["add", rel_path])
    run_git(repo, ["commit", "-m", message])
    return run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()


@pytest.mark.parametrize("caller_count", [99, 100, 101, 125, 505])
async def test_high_degree_impact_counts_and_evidence_not_undercounted(
    caller_count: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """99, 100, 101, 125, and >500 callers must yield exact summary counts and full retained lists."""

    def contents(value: int) -> str:
        return f"def core():\n    return {value}\n" + "".join(
            f"def test_{j:03}():\n    return core()\n" for j in range(caller_count)
        )

    repo = tmp_path / f"repo_{caller_count}"
    _init_temp_git_repo(repo)
    sha1 = _commit_single_file(repo, "test_core.py", contents(1), "commit 1")
    sha2 = _commit_single_file(repo, "test_core.py", contents(2), "commit 2")

    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient({"cmp": (repo, 1)})
    base_s, target_s = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=sha1,
        target_selector=sha2,
    )
    diff = await compare_snapshots(base_s, target_s, mode="commits", live_revision=1)

    assert diff.truncated is False
    assert diff.partial is False
    assert diff.summary.partial is False
    assert diff.summary.impacted_base_count == caller_count
    assert diff.summary.impacted_target_count == caller_count
    assert diff.summary.affected_tests_base_count == caller_count
    assert diff.summary.affected_tests_target_count == caller_count

    expected_ids = [f"cmp::test_core.py::test_{j:03}" for j in range(caller_count)]
    by_side = {(r.subject_id, r.side): r for r in diff.impact_results}
    for side in ("base", "target"):
        subj = by_side[("cmp::test_core.py::core", side)]
        assert subj.total_incoming == caller_count
        assert subj.total_affected_tests == caller_count
        assert subj.truncated is False
        assert subj.partial is False
        assert [item.id for item in subj.incoming] == expected_ids
        assert [item.id for item in subj.affected_tests] == expected_ids
        assert all(item.side == side for item in subj.incoming)
        assert subj.incoming[-1].id == f"cmp::test_core.py::test_{caller_count - 1:03}"


async def test_overlapping_subjects_high_outgoing_empty_and_real_traversal_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify exact union without double-counting, high outgoing, empty impact, and real 2000-node cap."""
    _allow(monkeypatch, tmp_path)

    # 1. Overlapping subjects: 80 only-A + 80 only-B + 45 both = 205 unique callers (125 each)
    def overlap_contents(value: int) -> str:
        lines = [
            f"def core_a():\n    return {value}\n",
            f"def core_b():\n    return {value + 10}\n",
        ]
        lines.extend(f"def test_a_{i:03}():\n    return core_a()\n" for i in range(80))
        lines.extend(f"def test_b_{i:03}():\n    return core_b()\n" for i in range(80))
        lines.extend(
            f"def test_both_{i:03}():\n    return core_a() + core_b()\n" for i in range(45)
        )
        return "".join(lines)

    overlap_repo = tmp_path / "overlap"
    _init_temp_git_repo(overlap_repo)
    o_sha1 = _commit_single_file(overlap_repo, "test_overlap.py", overlap_contents(1), "c1")
    o_sha2 = _commit_single_file(overlap_repo, "test_overlap.py", overlap_contents(2), "c2")
    o_client = _FakeNeo4jClient({"cmp": (overlap_repo, 1)})
    ob, ot = await read_two_snapshots(
        o_client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=o_sha1,
        target_selector=o_sha2,
    )
    o_diff = await compare_snapshots(ob, ot, mode="commits", live_revision=1)
    assert o_diff.summary.impacted_base_count == 205
    assert o_diff.summary.impacted_target_count == 205
    assert o_diff.summary.affected_tests_base_count == 205
    assert o_diff.summary.affected_tests_target_count == 205
    o_by_side = {(r.subject_id, r.side): r for r in o_diff.impact_results}
    assert o_by_side[("cmp::test_overlap.py::core_a", "base")].total_incoming == 125
    assert o_by_side[("cmp::test_overlap.py::core_b", "base")].total_incoming == 125

    # 2. High outgoing degree (130 callees) + empty isolated symbol
    def outgoing_contents(value: int) -> str:
        helpers = "".join(f"def helper_{i:03}():\n    return {i}\n" for i in range(130))
        calls = " + ".join(f"helper_{i:03}()" for i in range(130))
        dispatcher = f"def dispatcher():\n    return {value} + {calls}\n"
        isolated = f"def isolated():\n    return {value}\n"
        return helpers + dispatcher + isolated

    out_repo = tmp_path / "outgoing"
    _init_temp_git_repo(out_repo)
    out_sha1 = _commit_single_file(out_repo, "fanout.py", outgoing_contents(1), "c1")
    out_sha2 = _commit_single_file(out_repo, "fanout.py", outgoing_contents(2), "c2")
    out_client = _FakeNeo4jClient({"cmp": (out_repo, 1)})
    out_b, out_t = await read_two_snapshots(
        out_client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=out_sha1,
        target_selector=out_sha2,
    )
    out_diff = await compare_snapshots(out_b, out_t, mode="commits", live_revision=1)
    assert out_diff.truncated is False
    assert out_diff.partial is False
    assert out_diff.summary.impacted_base_count == 0
    assert out_diff.summary.impacted_target_count == 0
    out_by_side = {(r.subject_id, r.side): r for r in out_diff.impact_results}
    disp_base = out_by_side[("cmp::fanout.py::dispatcher", "base")]
    assert disp_base.total_incoming == 0
    assert disp_base.total_outgoing == 130
    assert len(disp_base.outgoing) == 130
    assert disp_base.outgoing[-1].id == "cmp::fanout.py::helper_129"
    iso_base = out_by_side[("cmp::fanout.py::isolated", "base")]
    assert iso_base.total_incoming == 0
    assert iso_base.total_outgoing == 0
    assert iso_base.total_affected_tests == 0

    # 3. Real traversal cap (> 2000 nodes) sets truncated + partial accurately
    cap_repo = tmp_path / "cap"
    _init_temp_git_repo(cap_repo)

    def write_cap_files(value: int) -> None:
        (cap_repo / "core.py").write_text(
            f"def core():\n    return {value}\n", encoding="utf-8"
        )
        for p_idx in range(21):
            body = "from core import core\n" + "".join(
                f"def test_p{p_idx:02}_{i:03}():\n    return core()\n" for i in range(100)
            )
            (cap_repo / f"test_part_{p_idx:02}.py").write_text(body, encoding="utf-8")

    write_cap_files(1)
    run_git(cap_repo, ["add", "-A"])
    run_git(cap_repo, ["commit", "-m", "cap 1"])
    cap_sha1 = run_git(cap_repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    write_cap_files(2)
    run_git(cap_repo, ["add", "-A"])
    run_git(cap_repo, ["commit", "-m", "cap 2"])
    cap_sha2 = run_git(cap_repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    cap_client = _FakeNeo4jClient({"cmp": (cap_repo, 1)})
    cb, ct = await read_two_snapshots(
        cap_client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=cap_sha1,
        target_selector=cap_sha2,
    )
    cap_diff = await compare_snapshots(cb, ct, mode="commits", live_revision=1)
    assert cap_diff.truncated is True
    assert cap_diff.partial is True
    assert cap_diff.summary.partial is True
    assert cap_diff.summary.impact_partial_base is True
    assert cap_diff.summary.impact_partial_target is True
    assert cap_diff.summary.impacted_base_count == 1999
    assert cap_diff.summary.impacted_target_count == 1999
    cap_by_side = {(r.subject_id, r.side): r for r in cap_diff.impact_results}
    for side in ("base", "target"):
        subj = cap_by_side[("cmp::core.py::core", side)]
        assert subj.truncated is True
        assert subj.partial is True
        assert subj.total_incoming == 1999
        assert len(subj.incoming) == 1999


async def test_deleted_unresolved_call_is_not_reported_as_newly_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing an unresolved call must report removed_unresolved, never newly_resolved, and preserve reversal."""
    repo = tmp_path / "repo_unres"
    _init_temp_git_repo(repo)
    sha1 = _commit_single_file(repo, "test_core.py", "def f():\n    return missing()\n", "c1")
    sha2 = _commit_single_file(repo, "test_core.py", "def f():\n    return 0\n", "c2")

    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient({"cmp": (repo, 1)})
    base_s, target_s = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=sha1,
        target_selector=sha2,
    )
    diff = await compare_snapshots(base_s, target_s, mode="commits", live_revision=1)

    assert diff.summary.unresolved_newly_resolved == 0
    assert diff.summary.unresolved_became_unresolved == 0
    assert diff.summary.unresolved_added_unresolved == 0
    assert diff.summary.unresolved_removed_unresolved == 1
    assert len(diff.unresolved_changes) == 1
    u = diff.unresolved_changes[0]
    assert u.change_type == "removed_unresolved"
    assert u.ref_type == "call"
    assert u.source_id == "cmp::test_core.py::f"
    assert u.before_source_id == "cmp::test_core.py::f"
    assert u.after_source_id is None
    assert u.reference_name == "missing"
    assert u.relative_path == "test_core.py"
    assert u.before_path == "test_core.py"
    assert u.after_path is None
    assert u.line_number == 2
    assert u.before_line_number == 2
    assert u.side_availability == "base"

    # Reverse direction: introducing missing() reports added_unresolved, never became_unresolved
    rev = await compare_snapshots(target_s, base_s, mode="commits", live_revision=1)
    assert rev.summary.unresolved_became_unresolved == 0
    assert rev.summary.unresolved_newly_resolved == 0
    assert rev.summary.unresolved_removed_unresolved == 0
    assert rev.summary.unresolved_added_unresolved == 1
    ru = rev.unresolved_changes[0]
    assert ru.change_type == "added_unresolved"
    assert ru.ref_type == "call"
    assert ru.source_id == "cmp::test_core.py::f"
    assert ru.after_source_id == "cmp::test_core.py::f"
    assert ru.before_source_id is None
    assert ru.relative_path == "test_core.py"
    assert ru.line_number == 2
    assert ru.side_availability == "target"


async def test_unresolved_reference_transitions_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify containing-function removal, real resolution + inverse, renames, aliases, repeats, line shifts, and unrelated calls."""
    _allow(monkeypatch, tmp_path)

    async def cmp_commits(
        sub_name: str, files_a: dict[str, str], files_b: dict[str, str]
    ) -> tuple[ComparisonGraphResult, ComparisonGraphResult]:
        repo = tmp_path / sub_name
        _init_temp_git_repo(repo)
        for rel, text in files_a.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        run_git(repo, ["add", "-A"])
        run_git(repo, ["commit", "-m", "A"])
        sha_a = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

        # Clear tracked python files and write B
        for py in repo.rglob("*.py"):
            py.unlink()
        for rel, text in files_b.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        run_git(repo, ["add", "-A"])
        run_git(repo, ["commit", "-m", "B"])
        sha_b = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

        client = _FakeNeo4jClient({"cmp": (repo, 1)})
        snap_a, snap_b = await read_two_snapshots(
            client,  # type: ignore[arg-type]
            project_key="cmp",
            mode="commits",
            base_selector=sha_a,
            target_selector=sha_b,
        )
        fwd = await compare_snapshots(snap_a, snap_b, mode="commits", live_revision=1)
        rev = await compare_snapshots(snap_b, snap_a, mode="commits", live_revision=1)
        return fwd, rev

    # 1. Removal of the containing function
    fwd, rev = await cmp_commits(
        "remove_fn",
        {"mod.py": "def f():\n    return missing()\n\ndef stay():\n    return 1\n"},
        {"mod.py": "def stay():\n    return 1\n"},
    )
    assert fwd.summary.unresolved_newly_resolved == 0
    assert fwd.summary.unresolved_removed_unresolved == 1
    assert fwd.unresolved_changes[0].change_type == "removed_unresolved"
    assert fwd.unresolved_changes[0].source_id == "cmp::mod.py::f"
    assert fwd.unresolved_changes[0].line_number == 2
    assert rev.summary.unresolved_added_unresolved == 1
    assert rev.summary.unresolved_became_unresolved == 0

    # 2. Real resolution when definition appears + inverse + line shift
    fwd, rev = await cmp_commits(
        "real_resolve",
        {"mod.py": "def f():\n    return helper()\n"},
        {"mod.py": "def helper():\n    return 1\n\ndef f():\n    # shifted\n    return helper()\n"},
    )
    assert fwd.summary.unresolved_newly_resolved == 1
    assert fwd.summary.unresolved_removed_unresolved == 0
    u = fwd.unresolved_changes[0]
    assert u.change_type == "newly_resolved"
    assert u.source_id == "cmp::mod.py::f"
    assert u.reference_name == "helper"
    assert u.before_line_number == 2
    assert u.after_line_number == 6
    assert u.line_number == 6
    assert u.side_availability == "both"
    assert rev.summary.unresolved_became_unresolved == 1
    assert rev.summary.unresolved_added_unresolved == 0
    assert rev.unresolved_changes[0].line_number == 2

    # 3. Renamed file: removed unresolved keeps ORIGINAL base path & side; real resolution across move pairs via move_map
    fwd, rev = await cmp_commits(
        "renamed_file",
        {
            "old_mod.py": (
                "def stay():\n    return 1\n\n"
                "def drop_call():\n    return missing()\n\n"
                "def resolve_me():\n    return late_def()\n"
            )
        },
        {
            "new_mod.py": (
                "def stay():\n    return 1\n\n"
                "def drop_call():\n    return 0\n\n"
                "def resolve_me():\n    return late_def()\n\n"
                "def late_def():\n    return 2\n"
            )
        },
    )
    by_type = {(u.change_type, u.reference_name): u for u in fwd.unresolved_changes}
    assert fwd.summary.unresolved_removed_unresolved == 1
    assert fwd.summary.unresolved_newly_resolved == 1
    rem = by_type[("removed_unresolved", "missing")]
    assert rem.source_id == "cmp::old_mod.py::drop_call"
    assert rem.relative_path == "old_mod.py"
    assert rem.before_path == "old_mod.py"
    assert rem.line_number == 5
    assert rem.side_availability == "base"
    res = by_type[("newly_resolved", "late_def")]
    assert res.source_id == "cmp::new_mod.py::resolve_me"
    assert res.before_source_id == "cmp::old_mod.py::resolve_me"
    assert res.before_path == "old_mod.py"
    assert res.after_path == "new_mod.py"
    assert res.side_availability == "both"
    assert rev.summary.unresolved_added_unresolved == 1
    assert rev.summary.unresolved_became_unresolved == 1

    # 4. Import aliases: genuine resolution when module appears vs conflicting alias rebinding
    fwd, rev = await cmp_commits(
        "alias_resolve",
        {"app.py": "from lib import helper as h\n\ndef run():\n    return h()\n"},
        {
            "lib.py": "def helper():\n    return 42\n",
            "app.py": "from lib import helper as h\n\ndef run():\n    return h()\n",
        },
    )
    assert fwd.summary.unresolved_newly_resolved == 2
    assert {(u.ref_type, u.reference_name, u.change_type) for u in fwd.unresolved_changes} == {
        ("import", "lib", "newly_resolved"),
        ("call", "h", "newly_resolved"),
    }
    assert rev.summary.unresolved_became_unresolved == 2

    # Conflicting alias rebind: `from missing_a import fn as h` -> `from real_b import fn as h`
    # `h()` did NOT resolve missing_a.fn; it switched binding to real_b.fn!
    fwd, rev = await cmp_commits(
        "alias_rebind",
        {"app.py": "from missing_a import fn as h\n\ndef run():\n    return h()\n"},
        {
            "real_b.py": "def fn():\n    return 9\n",
            "app.py": "from real_b import fn as h\n\ndef run():\n    return h()\n",
        },
    )
    assert fwd.summary.unresolved_newly_resolved == 0
    assert fwd.summary.unresolved_removed_unresolved == 2
    assert {(u.ref_type, u.reference_name, u.change_type) for u in fwd.unresolved_changes} == {
        ("import", "missing_a", "removed_unresolved"),
        ("call", "h", "removed_unresolved"),
    }
    assert rev.summary.unresolved_added_unresolved == 2
    assert rev.summary.unresolved_became_unresolved == 0

    # 5. Unrelated call in the same scope + repeated references + line shift
    fwd, rev = await cmp_commits(
        "unrelated_and_repeats",
        {
            "app.py": (
                "def other():\n    return 1\n\n"
                "def f():\n"
                "    missing()\n"
                "    missing()\n"
                "    return other()\n"
            )
        },
        {
            "app.py": (
                "def other():\n    return 1\n\n"
                "def new_ok():\n    return 2\n\n"
                "def f():\n"
                "    # comment shifts remaining call\n"
                "    missing()\n"
                "    other()\n"
                "    return new_ok()\n"
            )
        },
    )
    assert fwd.summary.unresolved_newly_resolved == 0
    assert fwd.summary.unresolved_removed_unresolved == 1
    assert len(fwd.unresolved_changes) == 1
    assert fwd.unresolved_changes[0].change_type == "removed_unresolved"
    assert fwd.unresolved_changes[0].reference_name == "missing"
    assert fwd.unresolved_changes[0].line_number == 6
    assert rev.summary.unresolved_added_unresolved == 1
    assert rev.summary.unresolved_became_unresolved == 0

    # Exact-line pairing on repeated calls: delete line 5 while line 6 stays at line 6
    fwd2, rev2 = await cmp_commits(
        "repeats_exact_line",
        {
            "app.py": (
                "def f():\n"
                "    missing()\n"
                "    missing()\n"
            )
        },
        {
            "app.py": (
                "def f():\n"
                "    # deleted first call\n"
                "    missing()\n"
            )
        },
    )
    assert fwd2.summary.unresolved_removed_unresolved == 1
    assert fwd2.unresolved_changes[0].line_number == 2
    assert rev2.summary.unresolved_added_unresolved == 1
    assert rev2.unresolved_changes[0].line_number == 2


@pytest.mark.asyncio
async def test_snapshot_adjacency_index_and_unchanged_cst_skip_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adjacency indexes and skip_fingerprint_paths preserve exact frontier & diff results."""
    from graph_db.git_compare import (
        _parse_snapshot_sync,
        _ParsedSnapshotGraph,
        _SnapshotGraphClient,
    )

    repo = tmp_path / "adj_repo"
    repo.mkdir()
    _init_temp_git_repo(repo)
    _allow(monkeypatch, tmp_path)
    (repo / "unchanged.py").write_text("def stay(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (repo / "changed.py").write_text(
        "from unchanged import stay\n\ndef driver() -> int:\n    return stay(1)\n",
        encoding="utf-8",
    )
    run_git(repo, ["add", "-A"])
    run_git(repo, ["commit", "-m", "v1"])
    sha1 = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    (repo / "changed.py").write_text(
        "from unchanged import stay\n\ndef driver() -> int:\n    return stay(2)\n",
        encoding="utf-8",
    )
    run_git(repo, ["add", "-A"])
    run_git(repo, ["commit", "-m", "v2"])
    sha2 = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode("utf-8").strip()

    client = _FakeNeo4jClient({"cmp": (repo, 1)})
    s1, s2 = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=sha1,
        target_selector=sha2,
    )
    full_g1: _ParsedSnapshotGraph = _parse_snapshot_sync(s1)
    fast_g1: _ParsedSnapshotGraph = _parse_snapshot_sync(
        s1, skip_fingerprint_paths=frozenset({"unchanged.py"})
    )
    assert full_g1.structural_edges == fast_g1.structural_edges
    assert full_g1.dependency_edges == fast_g1.dependency_edges

    snap_client = _SnapshotGraphClient(fast_g1)
    inc_rows = await snap_client.get_dependency_frontier(
        ["cmp::unchanged.py::stay"], [], "cmp", ["CALLS"], "incoming"
    )
    assert [r["node_id"] for r in inc_rows] == ["cmp::changed.py::driver"]

    full_res = await compare_snapshots(s1, s2, mode="commits", live_revision=1)
    assert sorted(c.id for c in full_res.symbol_changes if c.change_type == "modified") == [
        "cmp::changed.py",
        "cmp::changed.py::driver",
    ]
