"""Deterministic temporary Git fixtures and hand-written comparison expectations.

Used across Steps 2-5 and E2E verification to ensure Git comparison operates
strictly read-only against real Git histories without mutating the repository
or the live Neo4j graph.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Hand-written file payloads per commit stage.

GITIGNORE_TEXT = "ignored_*.py\nscratch_dir/\n"

BASE_FILES: dict[str, str] = {
    ".gitignore": GITIGNORE_TEXT,
    "app/__init__.py": '"""App package."""\n',
    "core/__init__.py": '"""Core package."""\n',
    "tests/__init__.py": '"""Tests package."""\n',
    "core/models.py": (
        "class BaseHandler:\n"
        "    def handle_base(self) -> str:\n"
        '        return "base"\n'
        "\n\n"
        "class AltHandler:\n"
        "    def handle_base(self) -> str:\n"
        '        return "alt"\n'
        "\n\n"
        "class CustomHandler(BaseHandler):\n"
        "    def handle_custom(self) -> str:\n"
        '        return "custom"\n'
    ),
    "core/legacy.py": (
        "def legacy_helper(x: int) -> int:\n"
        "    return x + 1\n"
        "\n\n"
        "def target_a() -> str:\n"
        '    return "a"\n'
        "\n\n"
        "def target_b() -> str:\n"
        '    return "b"\n'
        "\n\n"
        "def ping() -> str:\n"
        '    return "core.ping"\n'
    ),
    "core/dup_one.py": "def dup_worker() -> int:\n    return 99\n",
    "core/dup_two.py": "def dup_worker() -> int:\n    return 99\n",
    "app/repository.py": (
        "from core.legacy import target_a as selected_target\n"
        "\n\n"
        "def fetch(item_id: int) -> str:\n"
        "    return selected_target()\n"
        "\n\n"
        "def compute(value: int) -> int:\n"
        "    return value * 2\n"
        "\n\n"
        "def ping() -> str:\n"
        '    return "app.ping"\n'
    ),
    "app/service.py": (
        "from app.repository import fetch\n"
        "\n\n"
        "def run(item_id: int) -> str:\n"
        "    return fetch(item_id)\n"
    ),
    "app/legacy_client.py": (
        "from core.legacy import legacy_helper\n"
        "\n\n"
        "def call_legacy(x: int) -> int:\n"
        "    return legacy_helper(x)\n"
    ),
    "app/controller.py": (
        "from app.service import run\n"
        "\n\n"
        "def handle(item_id: int) -> str:\n"
        "    return run(item_id)\n"
    ),
    "app/movable.py": (
        "def keep_me() -> str:\n"
        '    return "unchanged"\n'
        "\n\n"
        "def evolve_me(x: int) -> int:\n"
        "    return x + 1\n"
    ),
    "app/consumer.py": (
        "from app.movable import evolve_me, keep_me\n"
        "\n\n"
        "def consume() -> str:\n"
        "    evolve_me(1)\n"
        "    return keep_me()\n"
    ),
    "tests/test_flow.py": (
        "from app.controller import handle\n"
        "from app.legacy_client import call_legacy\n"
        "\n\n"
        "def test_handle_flow() -> None:\n"
        '    assert handle(1) == "a"\n'
        "\n\n"
        "def test_legacy_flow() -> None:\n"
        "    assert call_legacy(1) == 2\n"
    ),
}

MAIN_ADVANCE_FILES: dict[str, str] = {
    "core/main_only.py": (
        "def main_only_feature() -> str:\n"
        '    return "on main"\n'
    ),
}

FEATURE_1_UPDATES: dict[str, str] = {
    "app/controller.py": (
        "from app.service import run\n"
        "\n\n"
        "# Line-shift comment 1\n"
        "# Line-shift comment 2\n"
        "def handle(item_id: int) -> str:\n"
        "    return run(item_id)\n"
    ),
    "app/service.py": (
        "from app.repository import fetch\n"
        "\n\n"
        "def run(item_id: int) -> str:\n"
        "    return fetch(item_id + 1)\n"
    ),
    "core/legacy.py": (
        "def new_helper(x: int) -> int:\n"
        "    return x + 2\n"
        "\n\n"
        "def target_a() -> str:\n"
        '    return "a"\n'
        "\n\n"
        "def target_b() -> str:\n"
        '    return "b"\n'
        "\n\n"
        "def heartbeat() -> str:\n"
        '    return "core.ping"\n'
    ),
    "app/repository.py": (
        "from core.legacy import target_b as selected_target\n"
        "\n\n"
        "def fetch(item_id: int) -> str:\n"
        "    return selected_target()\n"
        "\n\n"
        "def compute(value: int) -> int:\n"
        "    return value * 2\n"
        "\n\n"
        "def ping() -> str:\n"
        '    return "app.ping"\n'
    ),
    "core/models.py": (
        "class BaseHandler:\n"
        "    def handle_base(self) -> str:\n"
        '        return "base"\n'
        "\n\n"
        "class AltHandler:\n"
        "    def handle_base(self) -> str:\n"
        '        return "alt"\n'
        "\n\n"
        "class CustomHandler(AltHandler):\n"
        "    def handle_custom(self) -> str:\n"
        '        return "custom"\n'
    ),
}

FEATURE_2_UPDATES: dict[str, str] = {
    "app/relocated.py": (
        "def keep_me() -> str:\n"
        '    return "unchanged"\n'
        "\n\n"
        "def evolve_me(x: int) -> int:\n"
        "    return x + 10\n"
    ),
    "app/consumer.py": (
        "from app.relocated import evolve_me, keep_me\n"
        "\n\n"
        "def consume() -> str:\n"
        "    evolve_me(1)\n"
        "    return keep_me()\n"
    ),
    "core/dup_alpha.py": "def dup_worker() -> int:\n    return 99\n",
    "core/dup_beta.py": "def dup_worker() -> int:\n    return 99\n",
}

FEATURE_2_DELETES: tuple[str, ...] = (
    "app/movable.py",
    "core/dup_one.py",
    "core/dup_two.py",
)

DIRTY_STAGED_SERVICE = (
    "from app.repository import fetch\n"
    "\n\n"
    "def run(item_id: int) -> str:\n"
    "    return fetch(item_id + 10)\n"
)

DIRTY_DISK_SERVICE = (
    "from app.repository import fetch\n"
    "\n\n"
    "def run(item_id: int) -> str:\n"
    "    return fetch(item_id + 20)\n"
)

DIRTY_DELETED_TRACKED = "app/legacy_client.py"
DIRTY_UNTRACKED_FILE = ("app/untracked_mod.py", 'def untracked_fn() -> str:\n    return "untracked"\n')
DIRTY_IGNORED_FILES: dict[str, str] = {
    "app/ignored_secret.py": 'def ignored_fn() -> str:\n    return "secret"\n',
    "scratch_dir/tmp_mod.py": 'def scratch_fn() -> str:\n    return "scratch"\n',
}


# Hand-written expected canonical graph baseline for Base B (project key "cmp").
BASE_EXPECTED_MODULES: tuple[str, ...] = (
    "cmp::app/__init__.py",
    "cmp::app/consumer.py",
    "cmp::app/controller.py",
    "cmp::app/legacy_client.py",
    "cmp::app/movable.py",
    "cmp::app/repository.py",
    "cmp::app/service.py",
    "cmp::core/__init__.py",
    "cmp::core/dup_one.py",
    "cmp::core/dup_two.py",
    "cmp::core/legacy.py",
    "cmp::core/models.py",
    "cmp::tests/__init__.py",
    "cmp::tests/test_flow.py",
)

BASE_EXPECTED_PACKAGES: tuple[str, ...] = (
    "cmp::app",
    "cmp::core",
    "cmp::tests",
)

BASE_EXPECTED_SYMBOLS: tuple[str, ...] = (
    "cmp::app/consumer.py::consume",
    "cmp::app/controller.py::handle",
    "cmp::app/legacy_client.py::call_legacy",
    "cmp::app/movable.py::evolve_me",
    "cmp::app/movable.py::keep_me",
    "cmp::app/repository.py::compute",
    "cmp::app/repository.py::fetch",
    "cmp::app/repository.py::ping",
    "cmp::app/service.py::run",
    "cmp::core/dup_one.py::dup_worker",
    "cmp::core/dup_two.py::dup_worker",
    "cmp::core/legacy.py::legacy_helper",
    "cmp::core/legacy.py::ping",
    "cmp::core/legacy.py::target_a",
    "cmp::core/legacy.py::target_b",
    "cmp::core/models.py::AltHandler",
    "cmp::core/models.py::AltHandler::handle_base",
    "cmp::core/models.py::BaseHandler",
    "cmp::core/models.py::BaseHandler::handle_base",
    "cmp::core/models.py::CustomHandler",
    "cmp::core/models.py::CustomHandler::handle_custom",
    "cmp::tests/test_flow.py::test_handle_flow",
    "cmp::tests/test_flow.py::test_legacy_flow",
)

BASE_EXPECTED_CALLS: tuple[tuple[str, str], ...] = (
    ("cmp::app/consumer.py::consume", "cmp::app/movable.py::evolve_me"),
    ("cmp::app/consumer.py::consume", "cmp::app/movable.py::keep_me"),
    ("cmp::app/controller.py::handle", "cmp::app/service.py::run"),
    ("cmp::app/legacy_client.py::call_legacy", "cmp::core/legacy.py::legacy_helper"),
    ("cmp::app/repository.py::fetch", "cmp::core/legacy.py::target_a"),
    ("cmp::app/service.py::run", "cmp::app/repository.py::fetch"),
    ("cmp::tests/test_flow.py::test_handle_flow", "cmp::app/controller.py::handle"),
    ("cmp::tests/test_flow.py::test_legacy_flow", "cmp::app/legacy_client.py::call_legacy"),
)

BASE_EXPECTED_IMPORTS: tuple[tuple[str, str], ...] = (
    ("cmp::app/consumer.py", "cmp::app/movable.py"),
    ("cmp::app/consumer.py", "cmp::app/movable.py::evolve_me"),
    ("cmp::app/consumer.py", "cmp::app/movable.py::keep_me"),
    ("cmp::app/controller.py", "cmp::app/service.py"),
    ("cmp::app/controller.py", "cmp::app/service.py::run"),
    ("cmp::app/legacy_client.py", "cmp::core/legacy.py"),
    ("cmp::app/legacy_client.py", "cmp::core/legacy.py::legacy_helper"),
    ("cmp::app/repository.py", "cmp::core/legacy.py"),
    ("cmp::app/repository.py", "cmp::core/legacy.py::target_a"),
    ("cmp::app/service.py", "cmp::app/repository.py"),
    ("cmp::app/service.py", "cmp::app/repository.py::fetch"),
    ("cmp::tests/test_flow.py", "cmp::app/controller.py"),
    ("cmp::tests/test_flow.py", "cmp::app/controller.py::handle"),
    ("cmp::tests/test_flow.py", "cmp::app/legacy_client.py"),
    ("cmp::tests/test_flow.py", "cmp::app/legacy_client.py::call_legacy"),
)

BASE_EXPECTED_INHERITS: tuple[tuple[str, str], ...] = (
    ("cmp::core/models.py::CustomHandler", "cmp::core/models.py::BaseHandler"),
)

BASE_EXPECTED_CHAIN_PATHS: dict[str, list[str]] = {
    "test_to_repository": [
        "cmp::tests/test_flow.py::test_handle_flow",
        "cmp::app/controller.py::handle",
        "cmp::app/service.py::run",
        "cmp::app/repository.py::fetch",
    ],
    "legacy_helper_dependents": [
        "cmp::app/legacy_client.py::call_legacy",
        "cmp::tests/test_flow.py::test_legacy_flow",
    ],
}


@dataclass(frozen=True, slots=True)
class ComparisonRepoFixture:
    """Paths and commit SHAs of a deterministic multi-branch temporary Git repo."""

    root: Path
    project_key: str
    base_sha: str
    main_sha: str
    feature_1_sha: str
    feature_2_sha: str
    orphan_sha: str
    main_branch: str
    feature_branch: str
    orphan_branch: str


@dataclass(frozen=True, slots=True)
class RepoStateSnapshot:
    """Complete read-only snapshot of a Git repository's mutable state."""

    head: str
    symbolic_branch: str | None
    refs: str
    index_entries: str
    staged_diff: bytes
    unstaged_diff: bytes
    untracked_files: dict[str, bytes]
    worktree_list: str


def run_git(
    repo: Path,
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run git against ``repo`` with non-interactive environment."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        env=env,
        check=check,
    )


def _write_files(root: Path, mapping: dict[str, str]) -> None:
    for rel, content in mapping.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str, step: int) -> str:
    timestamp = f"2026-01-01T00:00:{step:02d}+00:00"
    env = {
        "GIT_AUTHOR_DATE": timestamp,
        "GIT_COMMITTER_DATE": timestamp,
    }
    run_git(repo, ["add", "-A"], env_extra=env)
    run_git(repo, ["commit", "--no-verify", "-m", message], env_extra=env)
    return run_git(repo, ["rev-parse", "HEAD"]).stdout.decode().strip()


def build_comparison_repo(
    root: Path,
    *,
    project_key: str = "cmp",
    with_dirty: bool = False,
) -> ComparisonRepoFixture:
    """Create the deterministic multi-commit Git fixture at ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    run_git(root, ["init", "-b", "main"])
    run_git(root, ["config", "user.name", "NeuroCode Test"])
    run_git(root, ["config", "user.email", "test@neurocode.local"])
    run_git(root, ["config", "commit.gpgsign", "false"])

    # Commit 1: Base B on main
    _write_files(root, BASE_FILES)
    base_sha = _commit(root, "Base B", 1)

    # Branch feature/change-impact from B
    feature_branch = "feature/change-impact"
    run_git(root, ["checkout", "-b", feature_branch])

    # Commit 3 (chronologically step 2 on feature): F1
    _write_files(root, FEATURE_1_UPDATES)
    feature_1_sha = _commit(root, "Feature F1: edits, renames, alias redirect, base swap", 2)

    # Commit 4: F2
    for rel in FEATURE_2_DELETES:
        (root / rel).unlink()
    _write_files(root, FEATURE_2_UPDATES)
    feature_2_sha = _commit(root, "Feature F2: file move and ambiguous duplicates", 3)

    # Switch back to main and advance with M1
    run_git(root, ["checkout", "main"])
    _write_files(root, MAIN_ADVANCE_FILES)
    main_sha = _commit(root, "Main M1: main-only addition", 4)

    # Create an unrelated orphan branch for missing-merge-base checks
    orphan_branch = "orphan/unrelated"
    run_git(root, ["checkout", "--orphan", orphan_branch])
    run_git(root, ["rm", "-rf", "."])
    _write_files(root, {"unrelated.py": "def standalone() -> int:\n    return 0\n"})
    orphan_sha = _commit(root, "Orphan O1", 5)

    # Leave repository checked out at feature/change-impact tip (F2)
    run_git(root, ["checkout", feature_branch])
    if with_dirty:
        apply_dirty_checkout(root)

    return ComparisonRepoFixture(
        root=root,
        project_key=project_key,
        base_sha=base_sha,
        main_sha=main_sha,
        feature_1_sha=feature_1_sha,
        feature_2_sha=feature_2_sha,
        orphan_sha=orphan_sha,
        main_branch="main",
        feature_branch=feature_branch,
        orphan_branch=orphan_branch,
    )


def apply_dirty_checkout(repo: Path) -> None:
    """Apply staged, unstaged, deleted, untracked, and ignored working-tree edits."""
    service = repo / "app/service.py"
    service.write_text(DIRTY_STAGED_SERVICE, encoding="utf-8")
    run_git(repo, ["add", "app/service.py"])
    service.write_text(DIRTY_DISK_SERVICE, encoding="utf-8")

    (repo / DIRTY_DELETED_TRACKED).unlink()

    untracked_rel, untracked_text = DIRTY_UNTRACKED_FILE
    untracked_path = repo / untracked_rel
    untracked_path.parent.mkdir(parents=True, exist_ok=True)
    untracked_path.write_text(untracked_text, encoding="utf-8")

    _write_files(repo, DIRTY_IGNORED_FILES)


def capture_repo_state(repo: Path) -> RepoStateSnapshot:
    """Capture complete Git repository state so read-only invariants can be asserted."""
    head = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode().strip()
    sym = run_git(repo, ["symbolic-ref", "--quiet", "HEAD"], check=False)
    symbolic_branch = sym.stdout.decode().strip() if sym.returncode == 0 else None
    refs = run_git(repo, ["show-ref"]).stdout.decode()
    index_entries = run_git(repo, ["ls-files", "--stage", "-z"]).stdout.decode(
        "utf-8", errors="surrogateescape"
    )
    staged_diff = run_git(repo, ["diff", "--cached", "--binary"]).stdout
    unstaged_diff = run_git(repo, ["diff", "--binary"]).stdout
    untracked_raw = run_git(
        repo, ["ls-files", "--others", "--exclude-standard", "-z"]
    ).stdout
    untracked_files: dict[str, bytes] = {}
    for entry in untracked_raw.split(b"\x00"):
        if not entry:
            continue
        rel = entry.decode("utf-8", errors="surrogateescape")
        path = repo / rel
        if path.is_file():
            untracked_files[rel] = path.read_bytes()
    worktree_list = run_git(repo, ["worktree", "list", "--porcelain"]).stdout.decode()
    return RepoStateSnapshot(
        head=head,
        symbolic_branch=symbolic_branch,
        refs=refs,
        index_entries=index_entries,
        staged_diff=staged_diff,
        unstaged_diff=unstaged_diff,
        untracked_files=untracked_files,
        worktree_list=worktree_list,
    )


def build_subdir_repo(parent: Path) -> tuple[Path, Path, str, str]:
    """Create a Git repo with an indexed subdirectory and an unrelated sibling.

    Returns ``(repo_root, indexed_subdir, base_sha, target_sha)``.
    """
    parent.mkdir(parents=True, exist_ok=True)
    run_git(parent, ["init", "-b", "main"])
    run_git(parent, ["config", "user.name", "NeuroCode Test"])
    run_git(parent, ["config", "user.email", "test@neurocode.local"])
    run_git(parent, ["config", "commit.gpgsign", "false"])

    _write_files(
        parent,
        {
            "packages/svc_a/__init__.py": "",
            "packages/svc_a/api.py": "def endpoint() -> int:\n    return 1\n",
            "packages/svc_b/__init__.py": "",
            "packages/svc_b/sibling.py": "def sibling_fn() -> int:\n    return 100\n",
        },
    )
    base_sha = _commit(parent, "Initial monorepo", 10)

    _write_files(
        parent,
        {
            "packages/svc_a/api.py": "def endpoint() -> int:\n    return 2\n",
            "packages/svc_b/sibling.py": "def sibling_fn() -> int:\n    return 200\n",
        },
    )
    target_sha = _commit(parent, "Update both packages", 11)
    return parent, parent / "packages/svc_a", base_sha, target_sha


def canonical_parse_commit(
    repo: Path,
    ref: str,
    scratch: Path,
    *,
    project_key: str,
) -> dict[str, Any]:
    """Checkout ``ref`` via git archive into ``scratch`` and run ProjectParser."""
    from parser.project_parser import ProjectParser

    scratch.mkdir(parents=True, exist_ok=True)
    archive = run_git(repo, ["archive", "--format=tar", ref]).stdout
    subprocess.run(
        ["tar", "-xf", "-", "-C", str(scratch)],
        input=archive,
        check=True,
    )
    pp = ProjectParser(scratch, project_key=project_key)
    packages, modules, relationships = pp.parse_project()
    symbol_ids = sorted(
        s_id for s_id, entry in pp.symbols.items() if entry.kind in {"class", "function", "method"}
    )
    return {
        "packages": sorted(p.id for p in packages),
        "modules": sorted(m.id for m in modules),
        "symbols": symbol_ids,
        "calls": sorted((r.source_id, r.target_id) for r in relationships if r.relationship_type.value == "calls"),
        "imports": sorted((r.source_id, r.target_id) for r in relationships if r.relationship_type.value == "imports"),
        "inherits": sorted((r.source_id, r.target_id) for r in relationships if r.relationship_type.value == "inherits"),
    }
