"""Step 2 contract tests for the deterministic temporary Git comparison fixture."""

from __future__ import annotations

from pathlib import Path

from parser.project_parser import ProjectParser
from tests.git_fixture import (
    BASE_EXPECTED_CALLS,
    BASE_EXPECTED_CHAIN_PATHS,
    BASE_EXPECTED_IMPORTS,
    BASE_EXPECTED_INHERITS,
    BASE_EXPECTED_MODULES,
    BASE_EXPECTED_PACKAGES,
    BASE_EXPECTED_SYMBOLS,
    DIRTY_DELETED_TRACKED,
    DIRTY_DISK_SERVICE,
    DIRTY_IGNORED_FILES,
    DIRTY_STAGED_SERVICE,
    DIRTY_UNTRACKED_FILE,
    apply_dirty_checkout,
    build_comparison_repo,
    build_subdir_repo,
    canonical_parse_commit,
    capture_repo_state,
    run_git,
)


def test_base_b_matches_hand_written_symbols_edges_and_paths(tmp_path: Path) -> None:
    """Base B matches every hand-written symbol, edge tuple, count, and path."""
    repo = tmp_path / "repo"
    fixture = build_comparison_repo(repo)

    parsed = canonical_parse_commit(
        repo,
        fixture.base_sha,
        tmp_path / "scratch_base",
        project_key="cmp",
    )

    assert parsed["packages"] == list(BASE_EXPECTED_PACKAGES)
    assert parsed["modules"] == list(BASE_EXPECTED_MODULES)
    assert parsed["symbols"] == list(BASE_EXPECTED_SYMBOLS)
    assert parsed["calls"] == list(BASE_EXPECTED_CALLS)
    assert parsed["imports"] == list(BASE_EXPECTED_IMPORTS)
    assert parsed["inherits"] == list(BASE_EXPECTED_INHERITS)

    # Counts
    assert len(parsed["packages"]) == 3
    assert len(parsed["modules"]) == 14
    assert len(parsed["symbols"]) == 23
    assert len(parsed["calls"]) == 8
    assert len(parsed["imports"]) == 15
    assert len(parsed["inherits"]) == 1

    # Chain: test_handle_flow -> handle -> run -> fetch
    calls_set = set(parsed["calls"])
    chain = BASE_EXPECTED_CHAIN_PATHS["test_to_repository"]
    for src, dst in zip(chain, chain[1:], strict=False):
        assert (src, dst) in calls_set

    # Unrelated same-named symbol ping exists in both core/legacy.py and app/repository.py
    assert "cmp::core/legacy.py::ping" in parsed["symbols"]
    assert "cmp::app/repository.py::ping" in parsed["symbols"]

    # legacy_helper dependents in Base B
    assert ("cmp::app/legacy_client.py::call_legacy", "cmp::core/legacy.py::legacy_helper") in calls_set
    assert ("cmp::tests/test_flow.py::test_legacy_flow", "cmp::app/legacy_client.py::call_legacy") in calls_set


def test_history_commits_and_merge_base_observations(tmp_path: Path) -> None:
    """Verify M1, F1, F2, merge-base, slashed branch, detached HEAD, and unrelated histories."""
    repo = tmp_path / "repo"
    fixture = build_comparison_repo(repo)

    # Merge-base(main, feature/change-impact) == Base B
    mb_sha = (
        run_git(repo, ["merge-base", fixture.main_branch, fixture.feature_branch])
        .stdout.decode()
        .strip()
    )
    assert mb_sha == fixture.base_sha

    main_parsed = canonical_parse_commit(
        repo, fixture.main_sha, tmp_path / "scratch_main", project_key="cmp"
    )
    f1_parsed = canonical_parse_commit(
        repo, fixture.feature_1_sha, tmp_path / "scratch_f1", project_key="cmp"
    )
    f2_parsed = canonical_parse_commit(
        repo, fixture.feature_2_sha, tmp_path / "scratch_f2", project_key="cmp"
    )

    # Main-only addition appears on main, absent from merge-base(B) and feature tip(F2)
    assert "cmp::core/main_only.py::main_only_feature" in main_parsed["symbols"]
    assert "cmp::core/main_only.py::main_only_feature" not in f1_parsed["symbols"]
    assert "cmp::core/main_only.py::main_only_feature" not in f2_parsed["symbols"]

    # F1: removed legacy_helper, added new_helper, renamed ping -> heartbeat,
    # redirected alias target_a -> target_b, swapped CustomHandler base to AltHandler
    assert "cmp::core/legacy.py::legacy_helper" not in f1_parsed["symbols"]
    assert "cmp::core/legacy.py::new_helper" in f1_parsed["symbols"]
    assert "cmp::core/legacy.py::ping" not in f1_parsed["symbols"]
    assert "cmp::core/legacy.py::heartbeat" in f1_parsed["symbols"]
    assert "cmp::app/repository.py::ping" in f1_parsed["symbols"]
    assert ("cmp::app/repository.py::fetch", "cmp::core/legacy.py::target_b") in f1_parsed["calls"]
    assert ("cmp::app/repository.py::fetch", "cmp::core/legacy.py::target_a") not in f1_parsed["calls"]
    assert ("cmp::core/models.py::CustomHandler", "cmp::core/models.py::AltHandler") in f1_parsed["inherits"]
    assert ("cmp::core/models.py::CustomHandler", "cmp::core/models.py::BaseHandler") not in f1_parsed["inherits"]
    # Unchanged app/legacy_client.py loses its resolved edges when legacy_helper disappears
    assert (
        "cmp::app/legacy_client.py::call_legacy",
        "cmp::core/legacy.py::legacy_helper",
    ) not in f1_parsed["calls"]

    # F2: app/movable.py -> app/relocated.py, consumer updated, ambiguous duplicate definitions
    assert "cmp::app/movable.py" not in f2_parsed["modules"]
    assert "cmp::app/relocated.py" in f2_parsed["modules"]
    assert ("cmp::app/consumer.py::consume", "cmp::app/relocated.py::keep_me") in f2_parsed["calls"]
    assert ("cmp::app/consumer.py::consume", "cmp::app/relocated.py::evolve_me") in f2_parsed["calls"]
    assert "cmp::core/dup_one.py::dup_worker" not in f2_parsed["symbols"]
    assert "cmp::core/dup_two.py::dup_worker" not in f2_parsed["symbols"]
    assert "cmp::core/dup_alpha.py::dup_worker" in f2_parsed["symbols"]
    assert "cmp::core/dup_beta.py::dup_worker" in f2_parsed["symbols"]

    # Missing ref and unrelated histories
    missing_proc = run_git(repo, ["rev-parse", "--verify", "refs/heads/does-not-exist"], check=False)
    assert missing_proc.returncode != 0
    orphan_mb = run_git(
        repo, ["merge-base", fixture.main_branch, fixture.orphan_branch], check=False
    )
    assert orphan_mb.returncode != 0

    # Detached HEAD check
    run_git(repo, ["checkout", "--detach", fixture.feature_1_sha])
    snap_detached = capture_repo_state(repo)
    assert snap_detached.head == fixture.feature_1_sha
    assert snap_detached.symbolic_branch is None


def test_dirty_checkout_and_repo_state_preservation(tmp_path: Path) -> None:
    """Dirty checkout keeps staged vs disk difference, untracked, deleted, and ignored files."""
    repo = tmp_path / "repo"
    build_comparison_repo(repo)
    apply_dirty_checkout(repo)

    before = capture_repo_state(repo)
    # Index has DIRTY_STAGED_SERVICE while disk has DIRTY_DISK_SERVICE
    staged_blob = run_git(repo, ["show", ":app/service.py"]).stdout.decode("utf-8")
    assert staged_blob == DIRTY_STAGED_SERVICE
    assert (repo / "app/service.py").read_text(encoding="utf-8") == DIRTY_DISK_SERVICE
    assert not (repo / DIRTY_DELETED_TRACKED).exists()
    untracked_rel, untracked_content = DIRTY_UNTRACKED_FILE
    assert before.untracked_files[untracked_rel] == untracked_content.encode("utf-8")
    for ignored_rel in DIRTY_IGNORED_FILES:
        assert (repo / ignored_rel).exists()
        assert ignored_rel not in before.untracked_files

    after = capture_repo_state(repo)
    assert before == after


def test_non_git_and_indexed_subdirectory_scoping(tmp_path: Path) -> None:
    """Verify non-Git detection and indexed subdirectory isolation from sibling packages."""
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "mod.py").write_text("def hello() -> int:\n    return 1\n", encoding="utf-8")
    not_git = run_git(plain, ["rev-parse", "--is-inside-work-tree"], check=False)
    assert not_git.returncode != 0

    parent, indexed_subdir, _b, _t = build_subdir_repo(tmp_path / "monorepo")
    pp = ProjectParser(indexed_subdir, project_key="svc_a")
    _pkgs, modules, _rels = pp.parse_project()
    assert [m.id for m in modules] == ["svc_a::__init__.py", "svc_a::api.py"]
    assert all("sibling" not in m.id for m in modules)
    assert (parent / "packages/svc_b/sibling.py").exists()


def test_docs_git_comparison_contract_exists() -> None:
    doc = Path(__file__).resolve().parents[2] / "docs" / "GIT_COMPARISON.md"
    text = doc.read_text(encoding="utf-8")
    for required in ("merge_base", "working_tree", "structural", "409", "MAX_TRAVERSAL_NODES"):
        assert required in text
