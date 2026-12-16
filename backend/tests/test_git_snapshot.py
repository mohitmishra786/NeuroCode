"""Tests for isolated read-only Git and working-tree snapshots (Step 3)."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from graph_db import git_snapshot
from graph_db.git_snapshot import (
    GitCompareError,
    SnapshotLimits,
    list_project_git_refs,
    read_two_snapshots,
    validate_selector,
)
from tests.git_fixture import (
    DIRTY_DELETED_TRACKED,
    DIRTY_DISK_SERVICE,
    DIRTY_IGNORED_FILES,
    DIRTY_STAGED_SERVICE,
    DIRTY_UNTRACKED_FILE,
    apply_dirty_checkout,
    build_comparison_repo,
    build_subdir_repo,
    capture_repo_state,
    run_git,
)
from utils.config import get_settings


class _FakeNeo4jClient:
    """Minimal Neo4j stub returning indexed Project records without a DB."""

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


async def test_snapshot_modes_preserve_repo_state_and_distinguish_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commits, branches (with slash), merge-base, and working-tree modes work read-only."""
    repo = tmp_path / "repo"
    fixture = build_comparison_repo(repo)
    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient({"cmp": (repo, 7)})

    before = capture_repo_state(repo)

    # List refs (slashed branch + current branch + live revision)
    refs = await list_project_git_refs(client, "cmp")  # type: ignore[arg-type]
    assert refs.is_git_repo is True
    assert refs.live_revision == 7
    assert refs.current_branch == "feature/change-impact"
    assert refs.detached_head is False
    assert {b.name for b in refs.branches} == {"main", "feature/change-impact", "orphan/unrelated"}

    # 1. Branch vs branch (direct main..feature/change-impact includes core/main_only.py in base)
    base_b, target_b = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="branches",
        base_selector="main",
        target_selector="feature/change-impact",
    )
    assert base_b.endpoint.requested == "main"
    assert base_b.endpoint.resolved == fixture.main_sha
    assert base_b.endpoint.commit_sha == fixture.main_sha
    assert target_b.endpoint.resolved == fixture.feature_2_sha
    assert "core/main_only.py" in base_b.files
    assert "core/main_only.py" not in target_b.files

    # 2. Merge-base vs target (merge-base(main, feature) == B, so core/main_only.py disappears)
    mb_base, mb_target = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="merge_base",
        base_selector="main",
        target_selector="feature/change-impact",
    )
    assert mb_base.endpoint.kind == "merge_base"
    assert mb_base.endpoint.resolved == fixture.base_sha
    assert "core/main_only.py" not in mb_base.files
    assert mb_target.endpoint.resolved == fixture.feature_2_sha

    # 3. Commit vs commit (including detached HEAD)
    run_git(repo, ["checkout", "--detach", fixture.feature_1_sha])
    detached_refs = await list_project_git_refs(client, "cmp")  # type: ignore[arg-type]
    assert detached_refs.detached_head is True
    assert detached_refs.current_branch is None
    c_base, c_target = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector=fixture.base_sha,
        target_selector="HEAD",
    )
    assert c_base.endpoint.commit_sha == fixture.base_sha
    assert c_target.endpoint.commit_sha == fixture.feature_1_sha

    # Restore branch and test dirty working tree
    run_git(repo, ["checkout", "feature/change-impact"])
    apply_dirty_checkout(repo)
    dirty_before = capture_repo_state(repo)

    wt_base, wt_target = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="working_tree",
        base_selector="HEAD",
        target_selector="WORKING_TREE",
    )
    assert wt_base.endpoint.commit_sha == fixture.feature_2_sha
    assert wt_target.endpoint.kind == "working_tree"
    assert wt_target.endpoint.commit_sha is None
    assert wt_target.endpoint.working_tree_digest == wt_target.manifest_digest
    # Disk wins over staged index version; index itself remains untouched
    assert wt_target.files["app/service.py"].content.decode("utf-8") == DIRTY_DISK_SERVICE
    staged_after = run_git(repo, ["show", ":app/service.py"]).stdout.decode("utf-8")
    assert staged_after == DIRTY_STAGED_SERVICE
    # Deleted tracked file omitted; untracked included; ignored excluded
    assert DIRTY_DELETED_TRACKED not in wt_target.files
    assert DIRTY_UNTRACKED_FILE[0] in wt_target.files
    for ignored in DIRTY_IGNORED_FILES:
        assert ignored not in wt_target.files

    assert capture_repo_state(repo) == dirty_before

    # Materialization preserves project key and cleans up temp dir
    with wt_target.materialized_directory() as mat_dir:
        assert mat_dir.is_dir()
        assert (mat_dir / "app/service.py").read_text(encoding="utf-8") == DIRTY_DISK_SERVICE
    assert not mat_dir.exists()

    # Non-dirty check at earlier branch state
    run_git(repo, ["reset", "--hard", "HEAD"])
    run_git(repo, ["clean", "-fdx"])
    assert capture_repo_state(repo) == before


async def test_subdirectory_scoping_and_overlapping_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Subdirectory projects stay scoped to their subtree even when overlapping."""
    parent, subdir, base_sha, target_sha = build_subdir_repo(tmp_path / "monorepo")
    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient(
        {
            "mono": (parent, 1),
            "svc_a": (subdir, 2),
        }
    )

    mono_b, mono_t = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="mono",
        mode="commits",
        base_selector=base_sha,
        target_selector=target_sha,
    )
    sub_b, sub_t = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="svc_a",
        mode="commits",
        base_selector=base_sha,
        target_selector=target_sha,
    )

    assert sorted(mono_b.files) == [
        "packages/svc_a/__init__.py",
        "packages/svc_a/api.py",
        "packages/svc_b/__init__.py",
        "packages/svc_b/sibling.py",
    ]
    assert sorted(sub_b.files) == ["__init__.py", "api.py"]
    assert sorted(sub_t.files) == ["__init__.py", "api.py"]
    assert sub_b.project_key == "svc_a"
    assert "return 1" in sub_b.files["api.py"].content.decode()
    assert "return 2" in sub_t.files["api.py"].content.decode()
    assert mono_t.project_key == "mono"


async def test_working_tree_unicode_spaces_crlf_symlinks_and_submodules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spaces, Unicode, CRLF survive; symlinks, submodules, and canonical ignores are skipped."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, ["init", "-b", "main"])
    run_git(repo, ["config", "user.name", "NeuroCode Test"])
    run_git(repo, ["config", "user.email", "test@neurocode.local"])
    run_git(repo, ["config", "commit.gpgsign", "false"])

    special_name = "pkg with space/café 🚀.py"
    special_bytes = b"# \xf0\x9f\x9a\x80\r\ndef greet():\r\n    return 'caf\xc3\xa9'\r\n"
    (repo / "pkg with space").mkdir()
    (repo / special_name).write_bytes(special_bytes)
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__/cached.py").write_text("x = 1\n", encoding="utf-8")

    # External secret file + symlink inside repo
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    (repo / "escape.py").symlink_to(outside)

    # Gitlink (mode 160000) entry simulating a submodule without network
    sub_repo = tmp_path / "submod"
    sub_repo.mkdir()
    run_git(sub_repo, ["init", "-b", "main"])
    run_git(sub_repo, ["config", "user.name", "NeuroCode Test"])
    run_git(sub_repo, ["config", "user.email", "test@neurocode.local"])
    (sub_repo / "sub.py").write_text("y = 2\n", encoding="utf-8")
    run_git(sub_repo, ["add", "-A"])
    run_git(sub_repo, ["commit", "-m", "sub"])
    sub_sha = run_git(sub_repo, ["rev-parse", "HEAD"]).stdout.decode().strip()

    run_git(repo, ["add", special_name, "escape.py"])
    run_git(repo, ["update-index", "--add", "--cacheinfo", f"160000,{sub_sha},vendor/sub"])
    (repo / "vendor/sub").mkdir(parents=True)
    run_git(repo, ["commit", "-m", "initial"])

    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient({"uni": (repo, 1)})

    c_base, wt_target = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="uni",
        mode="working_tree",
        base_selector="HEAD",
        target_selector="WORKING_TREE",
    )
    assert list(c_base.files) == [special_name]
    assert c_base.files[special_name].content == special_bytes
    assert c_base.endpoint.skipped_symlinks == 1
    assert c_base.endpoint.skipped_submodules == 1

    assert list(wt_target.files) == [special_name]
    assert wt_target.files[special_name].content == special_bytes
    assert wt_target.endpoint.skipped_symlinks == 1
    assert wt_target.endpoint.skipped_submodules >= 1


async def test_merge_base_failures_missing_refs_non_git_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing refs, unrelated histories, criss-cross merge bases, non-Git, and bad selectors fail cleanly."""
    repo = tmp_path / "repo"
    fixture = build_comparison_repo(repo)
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.py").write_text("x = 1\n", encoding="utf-8")
    _allow(monkeypatch, tmp_path)

    client = _FakeNeo4jClient({"cmp": (repo, 1), "plain": (plain, 1)})

    # Missing ref
    with pytest.raises(GitCompareError) as exc_missing:
        await read_two_snapshots(
            client,  # type: ignore[arg-type]
            project_key="cmp",
            mode="branches",
            base_selector="main",
            target_selector="no/such/branch",
        )
    assert exc_missing.value.status_code == 404
    assert exc_missing.value.code == "ref_not_found"

    # Unrelated histories -> no_merge_base
    with pytest.raises(GitCompareError) as exc_orphan:
        await read_two_snapshots(
            client,  # type: ignore[arg-type]
            project_key="cmp",
            mode="merge_base",
            base_selector="main",
            target_selector=fixture.orphan_branch,
        )
    assert exc_orphan.value.status_code == 422
    assert exc_orphan.value.code == "no_merge_base"

    # Non-Git project
    refs_plain = await list_project_git_refs(client, "plain")  # type: ignore[arg-type]
    assert refs_plain.is_git_repo is False
    with pytest.raises(GitCompareError) as exc_non_git:
        await read_two_snapshots(
            client,  # type: ignore[arg-type]
            project_key="plain",
            mode="commits",
            base_selector="HEAD",
            target_selector="HEAD",
        )
    assert exc_non_git.value.code == "not_git_repository"

    # Invalid selectors (option injection, range syntax, pathspec)
    for bad in ("--exec=sh", "main..HEAD", "HEAD:app/service.py", "", "../evil", "refs/remotes/origin/main"):
        with pytest.raises(GitCompareError) as exc_sel:
            validate_selector(bad)
        assert exc_sel.value.code == "invalid_selector"

    # Criss-cross history producing 2 merge bases -> ambiguous_merge_base
    cc = tmp_path / "crisscross"
    cc.mkdir()
    run_git(cc, ["init", "-b", "main"])
    run_git(cc, ["config", "user.name", "NeuroCode Test"])
    run_git(cc, ["config", "user.email", "test@neurocode.local"])
    (cc / "a.py").write_text("x = 1\n", encoding="utf-8")
    run_git(cc, ["add", "-A"])
    run_git(cc, ["commit", "-m", "root"])
    run_git(cc, ["checkout", "-b", "b1"])
    (cc / "b1.py").write_text("b1 = 1\n", encoding="utf-8")
    run_git(cc, ["add", "-A"])
    run_git(cc, ["commit", "-m", "b1"])
    c1 = run_git(cc, ["rev-parse", "HEAD"]).stdout.decode().strip()
    run_git(cc, ["checkout", "main"])
    run_git(cc, ["checkout", "-b", "b2"])
    (cc / "b2.py").write_text("b2 = 2\n", encoding="utf-8")
    run_git(cc, ["add", "-A"])
    run_git(cc, ["commit", "-m", "b2"])
    c2 = run_git(cc, ["rev-parse", "HEAD"]).stdout.decode().strip()
    # Merge c2 into b1 and c1 into b2 to create two merge bases (c1 and c2)
    run_git(cc, ["checkout", "b1"])
    run_git(cc, ["merge", "--no-ff", "-m", "m1", c2])
    run_git(cc, ["checkout", "b2"])
    run_git(cc, ["merge", "--no-ff", "-m", "m2", c1])

    cc_client = _FakeNeo4jClient({"cc": (cc, 1)})
    with pytest.raises(GitCompareError) as exc_amb:
        await read_two_snapshots(
            cc_client,  # type: ignore[arg-type]
            project_key="cc",
            mode="merge_base",
            base_selector="b1",
            target_selector="b2",
        )
    assert exc_amb.value.status_code == 422
    assert exc_amb.value.code == "ambiguous_merge_base"


async def test_working_tree_drift_incomplete_read_limits_and_cancellation_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drift retries cleanly or returns 409; unreadable fails explicitly; limits & cleanup hold."""
    repo = tmp_path / "repo"
    build_comparison_repo(repo)
    _allow(monkeypatch, tmp_path)
    client = _FakeNeo4jClient({"cmp": (repo, 1)})

    # 1. Single drift between pass 1 and pass 2 recovers on retry
    orig_read_once = git_snapshot._read_working_tree_once
    drifted = False

    def drift_once(
        ctx: git_snapshot.ProjectGitContext,
        *,
        limits: SnapshotLimits,
        deadline: float,
    ) -> tuple[dict[str, git_snapshot.SnapshotFile], int, int]:
        nonlocal drifted
        result = orig_read_once(ctx, limits=limits, deadline=deadline)
        if not drifted:
            drifted = True
            (repo / "app/extra_drift.py").write_text("def added() -> int:\n    return 1\n", encoding="utf-8")
        return result

    monkeypatch.setattr(git_snapshot, "_read_working_tree_once", drift_once)
    _, wt_ok = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="working_tree",
        base_selector="HEAD",
        target_selector="WORKING_TREE",
    )
    assert drifted is True
    assert "app/extra_drift.py" in wt_ok.files

    # 2. Sustained drift fails with 409 working_tree_changed
    counter = 0

    def drift_forever(
        ctx: git_snapshot.ProjectGitContext,
        *,
        limits: SnapshotLimits,
        deadline: float,
    ) -> tuple[dict[str, git_snapshot.SnapshotFile], int, int]:
        nonlocal counter
        counter += 1
        (repo / "app/extra_drift.py").write_text(f"def added() -> int:\n    return {counter}\n", encoding="utf-8")
        return orig_read_once(ctx, limits=limits, deadline=deadline)

    monkeypatch.setattr(git_snapshot, "_read_working_tree_once", drift_forever)
    with pytest.raises(GitCompareError) as exc_drift:
        await read_two_snapshots(
            client,  # type: ignore[arg-type]
            project_key="cmp",
            mode="working_tree",
            base_selector="HEAD",
            target_selector="WORKING_TREE",
        )
    assert exc_drift.value.status_code == 409
    assert exc_drift.value.code == "working_tree_changed"
    monkeypatch.setattr(git_snapshot, "_read_working_tree_once", orig_read_once)
    (repo / "app/extra_drift.py").unlink()

    # 3. Unreadable existing file fails explicitly as incomplete_snapshot (never deletion)
    target_file = repo / "app/controller.py"
    target_file.chmod(0)
    try:
        with pytest.raises(GitCompareError) as exc_perm:
            await read_two_snapshots(
                client,  # type: ignore[arg-type]
                project_key="cmp",
                mode="working_tree",
                base_selector="HEAD",
                target_selector="WORKING_TREE",
            )
        assert exc_perm.value.code == "incomplete_snapshot"
    finally:
        target_file.chmod(0o644)

    # 4. At-limit succeeds; beyond max_files / max_file_bytes / max_total_bytes fails 413
    _, exact_snap = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector="HEAD",
        target_selector="HEAD",
    )
    file_count = exact_snap.endpoint.file_count
    total_bytes = exact_snap.endpoint.total_bytes
    max_single = max(len(f.content) for f in exact_snap.files.values())

    _, at_limit = await read_two_snapshots(
        client,  # type: ignore[arg-type]
        project_key="cmp",
        mode="commits",
        base_selector="HEAD",
        target_selector="HEAD",
        limits=SnapshotLimits(
            max_files=file_count,
            max_file_bytes=max_single,
            max_total_bytes=total_bytes,
        ),
    )
    assert at_limit.endpoint.file_count == file_count

    for bad_limits in (
        SnapshotLimits(max_files=file_count - 1),
        SnapshotLimits(max_file_bytes=max_single - 1),
        SnapshotLimits(max_total_bytes=total_bytes - 1),
    ):
        with pytest.raises(GitCompareError) as exc_lim:
            await read_two_snapshots(
                client,  # type: ignore[arg-type]
                project_key="cmp",
                mode="commits",
                base_selector="HEAD",
                target_selector="HEAD",
                limits=bad_limits,
            )
        assert exc_lim.value.status_code == 413
        assert exc_lim.value.code == "snapshot_too_large"

    # 5. Cancellation and repo state preservation + zero leaked temp dirs
    before_cancel = capture_repo_state(repo)
    tmp_root = Path(tempfile.gettempdir())
    before_temp = {p.name for p in tmp_root.glob("neurocode-git-snap-*")}
    task = asyncio.create_task(
        read_two_snapshots(
            client,  # type: ignore[arg-type]
            project_key="cmp",
            mode="branches",
            base_selector="main",
            target_selector="feature/change-impact",
        )
    )
    task.cancel()
    with pytest.raises((asyncio.CancelledError, GitCompareError)):
        await task
    after_temp = {p.name for p in tmp_root.glob("neurocode-git-snap-*")}
    assert after_temp == before_temp
    assert capture_repo_state(repo) == before_cancel
