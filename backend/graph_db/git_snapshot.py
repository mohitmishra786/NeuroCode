"""Read-only Git and working-tree snapshot extraction for NeuroCode.

Resolves an indexed project's allowed root on disk, validates selectors, reads
committed trees via read-only Git plumbing (``rev-parse``, ``merge-base``,
``ls-tree -z``, ``cat-file --batch``), reads working-tree files with canonical
exclusions and drift rechecking, and never modifies repository state or the
live Neo4j database.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel

from graph_db.neo4j_client import Neo4jClient
from utils.config import get_settings
from utils.logger import get_logger

logger = get_logger("graph_db.git_snapshot")

ComparisonMode = Literal["commits", "branches", "merge_base", "working_tree"]
EndpointKind = Literal["commit", "branch", "merge_base", "working_tree"]

MAX_SNAPSHOT_FILES = 5_000
MAX_FILE_BYTES = 1_048_576
MAX_SNAPSHOT_TOTAL_BYTES = 52_428_800
SNAPSHOT_TIMEOUT_SECONDS = 30.0
MAX_WORKING_TREE_ATTEMPTS = 3
MAX_CONCURRENT_COMPARISONS = 4

_IGNORE_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
        ".egg-info",
        ".tox",
    }
)
_IGNORE_EXTENSIONS = frozenset({".pyc", ".pyo", ".so", ".pyd"})
_SELECTOR_PATTERN = re.compile(r"^[A-Za-z0-9._/\-^~]+$")
_HEX_OID_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")
_CONCURRENCY_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_COMPARISONS)


class GitCompareError(Exception):
    """Structured comparison failure without leaking paths or raw Git stderr."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra

    def detail(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        body.update(self.extra)
        return body


@dataclass(frozen=True, slots=True)
class SnapshotLimits:
    """Resource bounds applied when reading one Git or working-tree snapshot."""

    max_files: int = MAX_SNAPSHOT_FILES
    max_file_bytes: int = MAX_FILE_BYTES
    max_total_bytes: int = MAX_SNAPSHOT_TOTAL_BYTES
    timeout_seconds: float = SNAPSHOT_TIMEOUT_SECONDS
    max_drift_attempts: int = MAX_WORKING_TREE_ATTEMPTS


class EndpointSnapshotInfo(BaseModel):
    """Requested and resolved identity for one side of a comparison."""

    requested: str
    resolved: str
    kind: EndpointKind
    commit_sha: str | None = None
    working_tree_digest: str | None = None
    head_commit_sha: str | None = None
    file_count: int = 0
    total_bytes: int = 0
    skipped_symlinks: int = 0
    skipped_submodules: int = 0


@dataclass(frozen=True, slots=True)
class SnapshotFile:
    """One Python source file captured inside an immutable snapshot."""

    relative_path: str
    content: bytes
    content_hash: str
    blob_oid: str | None = None


@dataclass(slots=True)
class SnapshotData:
    """Complete frozen file map for one comparison side."""

    project_key: str
    endpoint: EndpointSnapshotInfo
    files: dict[str, SnapshotFile] = field(default_factory=dict)
    manifest_digest: str = ""
    repo_root: Path | None = None
    repo_relative_prefix: str = ""

    @contextmanager
    def materialized_directory(self) -> Iterator[Path]:
        """Write snapshot files into a clean temporary directory outside watched roots."""
        with tempfile.TemporaryDirectory(prefix="neurocode-git-snap-") as tmp_dir:
            root = Path(tmp_dir)
            for rel_path, file_entry in self.files.items():
                dest = root / rel_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(file_entry.content)
            yield root


@dataclass(frozen=True, slots=True)
class ProjectGitContext:
    """Validated project root and Git repository coordinates."""

    project_key: str
    project_root: Path
    live_revision: int
    repo_toplevel: Path
    repo_relative_prefix: str
    head_commit_sha: str | None


@dataclass(frozen=True, slots=True)
class BranchRefSummary:
    """Local branch metadata returned by GET /graph/git/refs."""

    name: str
    commit_sha: str
    is_current: bool = False


@dataclass(frozen=True, slots=True)
class ProjectRefsInfo:
    """Repository refs overview for one indexed project."""

    project: str
    is_git_repo: bool
    live_revision: int
    head_commit_sha: str | None = None
    current_branch: str | None = None
    detached_head: bool = False
    branches: list[BranchRefSummary] = field(default_factory=list)


def validate_selector(selector: str, *, allow_empty: bool = False) -> str:
    """Validate a Git commit or branch selector before passing it to Git."""
    cleaned = selector.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise GitCompareError(422, "invalid_selector", "Selector must not be empty")
    if len(cleaned) > 256:
        raise GitCompareError(422, "invalid_selector", "Selector exceeds maximum length")
    if cleaned.startswith("-") or cleaned.startswith("/"):
        raise GitCompareError(422, "invalid_selector", "Selector format is not allowed")
    if ".." in cleaned or "//" in cleaned or "@{" in cleaned or cleaned.endswith("/"):
        raise GitCompareError(422, "invalid_selector", "Selector format is not allowed")
    if cleaned.endswith(".lock") or not _SELECTOR_PATTERN.fullmatch(cleaned):
        raise GitCompareError(422, "invalid_selector", "Selector contains unsupported characters")
    if cleaned.startswith("refs/remotes/"):
        raise GitCompareError(422, "invalid_selector", "Remote-tracking refs are not supported")
    return cleaned


def _contained(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _under_allowed(path: Path) -> bool:
    allowed_raw = get_settings().api.allowed_parse_paths
    if not allowed_raw:
        return False
    for raw in allowed_raw:
        base = Path(raw).expanduser().resolve()
        if _contained(path, base):
            return True
    return False


def _should_ignore_rel(rel_path: str) -> bool:
    pure = PurePosixPath(rel_path)
    for part in pure.parts[:-1]:
        if part in _IGNORE_DIRS or part.endswith(".egg-info"):
            return True
    if pure.name in _IGNORE_DIRS or pure.name.endswith(".egg-info"):
        return True
    return pure.suffix in _IGNORE_EXTENSIONS


def _remaining_timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GitCompareError(504, "comparison_timeout", "Git comparison timed out")
    return remaining


def _run_git_readonly(
    repo_dir: Path,
    args: list[str],
    *,
    deadline: float,
    stdin_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Execute read-only Git plumbing with no shell, optional locks, filters, or network."""
    timeout = _remaining_timeout(deadline)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["LC_ALL"] = "C"

    cmd = [
        "git",
        "-C",
        str(repo_dir),
        "-c",
        "core.quotePath=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.autocrlf=false",
        *args,
    ]
    try:
        return subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            env=env,
            timeout=timeout,
            check=check,
        )
    except subprocess.TimeoutExpired:
        raise GitCompareError(504, "comparison_timeout", "Git operation timed out") from None
    except subprocess.CalledProcessError as exc:
        raise GitCompareError(
            500,
            "git_failed",
            "Git command failed while inspecting the repository",
            returncode=exc.returncode,
        ) from None
    except OSError:
        raise GitCompareError(
            500,
            "git_failed",
            "Git executable is unavailable",
        ) from None


async def resolve_project_record(client: Neo4jClient, project_key: str) -> dict[str, Any]:
    """Fetch and validate an indexed project's Neo4j record and allowed root."""
    rows = await client.execute_query(
        """
        MATCH (proj:Project {id: $project_key})
        WHERE coalesce(proj.published, true) = true
        RETURN proj.id AS id,
               proj.root_path AS root_path,
               coalesce(proj.revision, 0) AS revision
        LIMIT 1
        """,
        {"project_key": project_key},
    )
    if not rows:
        raise GitCompareError(
            404,
            "project_not_found",
            f"Project '{project_key}' is not indexed",
            project=project_key,
        )
    row = rows[0]
    root_raw = row.get("root_path")
    if not isinstance(root_raw, str) or not root_raw:
        raise GitCompareError(
            404,
            "unavailable",
            "Indexed project root is not available",
            project=project_key,
        )
    root = Path(root_raw).expanduser().resolve()
    if not _under_allowed(root):
        raise GitCompareError(
            403,
            "outside_root",
            "Indexed project root is outside allowed paths",
            project=project_key,
        )
    if not root.is_dir():
        raise GitCompareError(
            404,
            "unavailable",
            "Indexed project root is not available",
            project=project_key,
        )
    return {
        "id": str(row["id"]),
        "root_path": root,
        "revision": int(row["revision"]),
    }


def _inspect_git_context_sync(
    project_key: str,
    project_root: Path,
    live_revision: int,
    *,
    deadline: float,
) -> ProjectGitContext:
    inside = _run_git_readonly(
        project_root,
        ["rev-parse", "--is-inside-work-tree"],
        deadline=deadline,
        check=False,
    )
    if inside.returncode != 0 or inside.stdout.strip() != b"true":
        raise GitCompareError(
            422,
            "not_git_repository",
            "Indexed project is not inside a Git working tree",
            project=project_key,
        )

    top_proc = _run_git_readonly(
        project_root,
        ["rev-parse", "--show-toplevel"],
        deadline=deadline,
        check=False,
    )
    if top_proc.returncode != 0:
        raise GitCompareError(
            422,
            "not_git_repository",
            "Unable to locate Git repository root",
            project=project_key,
        )
    repo_toplevel = Path(top_proc.stdout.decode("utf-8", errors="surrogateescape").strip()).resolve()
    if not _contained(project_root, repo_toplevel):
        raise GitCompareError(
            403,
            "outside_root",
            "Indexed project root is outside the Git repository",
            project=project_key,
        )
    rel = project_root.relative_to(repo_toplevel).as_posix()
    prefix = "" if rel == "." else f"{rel}/"

    head_proc = _run_git_readonly(
        repo_toplevel,
        ["rev-parse", "--verify", "--end-of-options", "HEAD^{commit}"],
        deadline=deadline,
        check=False,
    )
    head_sha = (
        head_proc.stdout.decode("ascii", errors="ignore").strip()
        if head_proc.returncode == 0
        else None
    )
    return ProjectGitContext(
        project_key=project_key,
        project_root=project_root,
        live_revision=live_revision,
        repo_toplevel=repo_toplevel,
        repo_relative_prefix=prefix,
        head_commit_sha=head_sha or None,
    )


async def list_project_git_refs(
    client: Neo4jClient,
    project_key: str,
    *,
    timeout_seconds: float = SNAPSHOT_TIMEOUT_SECONDS,
) -> ProjectRefsInfo:
    """List local branches and HEAD metadata for an indexed project."""
    record = await resolve_project_record(client, project_key)
    project_root: Path = record["root_path"]
    live_revision: int = record["revision"]

    def _collect() -> ProjectRefsInfo:
        deadline = time.monotonic() + timeout_seconds
        try:
            ctx = _inspect_git_context_sync(
                project_key, project_root, live_revision, deadline=deadline
            )
        except GitCompareError as exc:
            if exc.code == "not_git_repository":
                return ProjectRefsInfo(
                    project=project_key,
                    is_git_repo=False,
                    live_revision=live_revision,
                )
            raise

        sym_proc = _run_git_readonly(
            ctx.repo_toplevel,
            ["symbolic-ref", "--quiet", "--short", "HEAD"],
            deadline=deadline,
            check=False,
        )
        current_branch = (
            sym_proc.stdout.decode("utf-8", errors="replace").strip()
            if sym_proc.returncode == 0
            else None
        )
        detached = ctx.head_commit_sha is not None and current_branch is None

        refs_proc = _run_git_readonly(
            ctx.repo_toplevel,
            [
                "for-each-ref",
                "--format=%(refname:short)%09%(objectname)",
                "refs/heads",
            ],
            deadline=deadline,
            check=False,
        )
        branches: list[BranchRefSummary] = []
        if refs_proc.returncode == 0:
            for line in refs_proc.stdout.decode("utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                name, _, oid = line.partition("\t")
                if name and _HEX_OID_PATTERN.fullmatch(oid):
                    branches.append(
                        BranchRefSummary(
                            name=name,
                            commit_sha=oid,
                            is_current=(name == current_branch),
                        )
                    )
        branches.sort(key=lambda b: b.name)
        return ProjectRefsInfo(
            project=project_key,
            is_git_repo=True,
            live_revision=live_revision,
            head_commit_sha=ctx.head_commit_sha,
            current_branch=current_branch,
            detached_head=detached,
            branches=branches,
        )

    return await asyncio.to_thread(_collect)


def _resolve_commit_ref(
    ctx: ProjectGitContext,
    selector: str,
    *,
    local_branch_only: bool = False,
    deadline: float,
) -> str:
    validated = validate_selector(selector)
    target = f"refs/heads/{validated}^{{commit}}" if local_branch_only else f"{validated}^{{commit}}"
    proc = _run_git_readonly(
        ctx.repo_toplevel,
        ["rev-parse", "--verify", "--end-of-options", target],
        deadline=deadline,
        check=False,
    )
    if proc.returncode != 0:
        kind_label = "Branch" if local_branch_only else "Ref or commit"
        raise GitCompareError(
            404,
            "ref_not_found",
            f"{kind_label} '{validated}' was not found",
            selector=validated,
        )
    oid = proc.stdout.decode("ascii", errors="ignore").strip()
    if not _HEX_OID_PATTERN.fullmatch(oid):
        raise GitCompareError(
            404,
            "ref_not_found",
            f"Ref '{validated}' did not resolve to a commit",
            selector=validated,
        )
    return oid


def _resolve_merge_base(
    ctx: ProjectGitContext,
    base_sha: str,
    target_sha: str,
    *,
    deadline: float,
) -> str:
    proc = _run_git_readonly(
        ctx.repo_toplevel,
        ["merge-base", "--all", base_sha, target_sha],
        deadline=deadline,
        check=False,
    )
    if proc.returncode != 0:
        raise GitCompareError(
            422,
            "no_merge_base",
            "Selected refs have no common ancestor (unrelated histories)",
        )
    bases = [
        line.strip()
        for line in proc.stdout.decode("ascii", errors="ignore").splitlines()
        if _HEX_OID_PATTERN.fullmatch(line.strip())
    ]
    if not bases:
        raise GitCompareError(
            422,
            "no_merge_base",
            "Selected refs have no common ancestor (unrelated histories)",
        )
    if len(bases) > 1:
        raise GitCompareError(
            422,
            "ambiguous_merge_base",
            f"Selected refs have {len(bases)} merge bases; compare explicit commits instead",
            merge_bases=bases,
        )
    return bases[0]


def _manifest_digest(files: dict[str, SnapshotFile]) -> str:
    hasher = hashlib.sha256()
    for rel_path in sorted(files):
        hasher.update(rel_path.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(files[rel_path].content_hash.encode("ascii"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def _strip_prefix(repo_rel: str, prefix: str) -> str | None:
    if not prefix:
        return repo_rel
    if not repo_rel.startswith(prefix):
        return None
    return repo_rel[len(prefix) :]


def _read_cat_file_batch(
    repo_toplevel: Path,
    entries: list[tuple[str, str]],
    *,
    limits: SnapshotLimits,
    deadline: float,
) -> dict[str, SnapshotFile]:
    """Read repository blobs in a single ``git cat-file --batch`` invocation."""
    if not entries:
        return {}
    stdin_payload = ("\n".join(oid for _, oid in entries) + "\n").encode("ascii")
    proc = _run_git_readonly(
        repo_toplevel,
        ["cat-file", "--batch"],
        deadline=deadline,
        stdin_bytes=stdin_payload,
    )
    buf = proc.stdout
    offset = 0
    total_bytes = 0
    files: dict[str, SnapshotFile] = {}

    for rel_path, expected_oid in entries:
        _remaining_timeout(deadline)
        nl = buf.find(b"\n", offset)
        if nl == -1:
            raise GitCompareError(500, "git_failed", "Unexpected end of Git blob stream")
        header = buf[offset:nl].decode("ascii", errors="replace")
        offset = nl + 1
        parts = header.split(" ")
        if len(parts) < 3 or parts[1] != "blob":
            raise GitCompareError(
                404,
                "object_missing",
                "Requested Git object is missing or is not a blob",
            )
        if parts[0] != expected_oid:
            raise GitCompareError(500, "git_failed", "Mismatched Git object stream")
        try:
            size = int(parts[2])
        except ValueError:
            raise GitCompareError(500, "git_failed", "Invalid Git blob size") from None

        if size > limits.max_file_bytes:
            raise GitCompareError(
                413,
                "snapshot_too_large",
                f"File '{rel_path}' exceeds the {limits.max_file_bytes}-byte limit",
            )
        total_bytes += size
        if total_bytes > limits.max_total_bytes:
            raise GitCompareError(
                413,
                "snapshot_too_large",
                f"Snapshot exceeds the {limits.max_total_bytes}-byte total limit",
            )
        if offset + size > len(buf):
            raise GitCompareError(500, "git_failed", "Truncated Git blob stream")
        raw = buf[offset : offset + size]
        offset += size
        if offset < len(buf) and buf[offset : offset + 1] == b"\n":
            offset += 1

        digest = hashlib.sha256(raw).hexdigest()
        files[rel_path] = SnapshotFile(
            relative_path=rel_path,
            content=raw,
            content_hash=digest,
            blob_oid=expected_oid,
        )
    return files


def read_committed_blob_sync(
    repo_toplevel: Path,
    repo_relative_prefix: str,
    *,
    commit_sha: str,
    relative_path: str,
    blob_oid: str | None,
    expected_hash: str,
    limits: SnapshotLimits,
    deadline: float,
) -> bytes:
    """Read one historical blob from Git and verify its content hash."""
    spec = blob_oid if blob_oid else f"{commit_sha}:{repo_relative_prefix}{relative_path}"
    proc = _run_git_readonly(
        repo_toplevel,
        ["cat-file", "--batch"],
        deadline=deadline,
        stdin_bytes=(spec + "\n").encode("utf-8"),
        check=False,
    )
    if proc.returncode != 0:
        raise GitCompareError(
            404,
            "object_missing",
            "Historical Git object is missing from the repository",
        )
    buf = proc.stdout
    nl = buf.find(b"\n")
    if nl == -1:
        raise GitCompareError(
            404,
            "object_missing",
            "Historical Git object is missing from the repository",
        )
    parts = buf[:nl].decode("ascii", errors="replace").split(" ")
    if len(parts) < 3 or parts[1] != "blob":
        raise GitCompareError(
            404,
            "object_missing",
            "Historical Git object is missing from the repository",
        )
    try:
        size = int(parts[2])
    except ValueError:
        raise GitCompareError(500, "git_failed", "Invalid Git blob size") from None
    if size > limits.max_file_bytes:
        raise GitCompareError(
            413,
            "snapshot_too_large",
            f"File '{relative_path}' exceeds the {limits.max_file_bytes}-byte limit",
        )
    start = nl + 1
    if start + size > len(buf):
        raise GitCompareError(
            404,
            "object_missing",
            "Historical Git object stream was truncated",
        )
    raw = buf[start : start + size]
    if hashlib.sha256(raw).hexdigest() != expected_hash:
        raise GitCompareError(
            409,
            "stale_source",
            "Historical Git blob hash does not match the comparison snapshot",
            retryable=True,
        )
    return raw


def read_committed_snapshot_sync(
    ctx: ProjectGitContext,
    *,
    requested: str,
    commit_sha: str,
    kind: EndpointKind,
    limits: SnapshotLimits,
    deadline: float,
) -> SnapshotData:
    """Read all scoped Python files for ``commit_sha`` via read-only Git plumbing."""
    ls_args = ["ls-tree", "-r", "-z", commit_sha]
    if ctx.repo_relative_prefix:
        ls_args.extend(["--", ctx.repo_relative_prefix.rstrip("/")])
    ls_proc = _run_git_readonly(ctx.repo_toplevel, ls_args, deadline=deadline)

    selected: list[tuple[str, str]] = []
    skipped_symlinks = 0
    skipped_submodules = 0

    for record in ls_proc.stdout.split(b"\x00"):
        if not record:
            continue
        _remaining_timeout(deadline)
        meta, sep, raw_path = record.partition(b"\t")
        if not sep:
            continue
        meta_parts = meta.decode("ascii", errors="replace").split(" ")
        if len(meta_parts) != 3:
            continue
        mode, obj_type, oid = meta_parts
        repo_rel = raw_path.decode("utf-8", errors="surrogateescape")
        rel_path = _strip_prefix(repo_rel, ctx.repo_relative_prefix)
        if rel_path is None:
            continue
        if mode == "120000":
            if rel_path.endswith(".py"):
                skipped_symlinks += 1
            continue
        if mode == "160000" or obj_type == "commit":
            skipped_submodules += 1
            continue
        if obj_type != "blob" or not rel_path.endswith(".py"):
            continue
        if _should_ignore_rel(rel_path):
            continue
        if len(selected) >= limits.max_files:
            raise GitCompareError(
                413,
                "snapshot_too_large",
                f"Snapshot exceeds the {limits.max_files}-file limit",
            )
        selected.append((rel_path, oid))

    selected.sort(key=lambda item: item[0])
    files = _read_cat_file_batch(
        ctx.repo_toplevel,
        selected,
        limits=limits,
        deadline=deadline,
    )
    total_bytes = sum(len(f.content) for f in files.values())
    manifest = _manifest_digest(files)
    return SnapshotData(
        project_key=ctx.project_key,
        endpoint=EndpointSnapshotInfo(
            requested=requested,
            resolved=commit_sha,
            kind=kind,
            commit_sha=commit_sha,
            file_count=len(files),
            total_bytes=total_bytes,
            skipped_symlinks=skipped_symlinks,
            skipped_submodules=skipped_submodules,
        ),
        files=files,
        manifest_digest=manifest,
        repo_root=ctx.repo_toplevel,
        repo_relative_prefix=ctx.repo_relative_prefix,
    )


def _has_symlink_component(root: Path, rel_path: str) -> bool:
    """Return True if any path segment below ``root`` is a symlink."""
    cur = root
    for part in PurePosixPath(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _read_working_tree_once(
    ctx: ProjectGitContext,
    *,
    limits: SnapshotLimits,
    deadline: float,
) -> tuple[dict[str, SnapshotFile], int, int]:
    prefix_arg = ["--", ctx.repo_relative_prefix.rstrip("/")] if ctx.repo_relative_prefix else []

    staged_proc = _run_git_readonly(
        ctx.repo_toplevel,
        ["ls-files", "--stage", "-z", *prefix_arg],
        deadline=deadline,
    )
    others_proc = _run_git_readonly(
        ctx.repo_toplevel,
        ["ls-files", "--others", "--exclude-standard", "-z", *prefix_arg],
        deadline=deadline,
    )

    candidate_paths: set[str] = set()
    skipped_symlinks = 0
    skipped_submodules = 0

    for record in staged_proc.stdout.split(b"\x00"):
        if not record:
            continue
        meta, sep, raw_path = record.partition(b"\t")
        if not sep:
            continue
        mode = meta.decode("ascii", errors="replace").split(" ")[0]
        repo_rel = raw_path.decode("utf-8", errors="surrogateescape")
        rel_path = _strip_prefix(repo_rel, ctx.repo_relative_prefix)
        if rel_path is None:
            continue
        if mode == "160000":
            skipped_submodules += 1
            continue
        if mode == "120000":
            if rel_path.endswith(".py"):
                skipped_symlinks += 1
            continue
        if not rel_path.endswith(".py") or _should_ignore_rel(rel_path):
            continue
        candidate_paths.add(rel_path)

    for raw_path in others_proc.stdout.split(b"\x00"):
        if not raw_path:
            continue
        repo_rel = raw_path.decode("utf-8", errors="surrogateescape")
        rel_path = _strip_prefix(repo_rel, ctx.repo_relative_prefix)
        if rel_path is None or not rel_path.endswith(".py") or _should_ignore_rel(rel_path):
            continue
        candidate_paths.add(rel_path)

    ordered = sorted(candidate_paths)
    files: dict[str, SnapshotFile] = {}
    total_bytes = 0
    project_root_resolved = ctx.project_root.resolve()

    for rel_path in ordered:
        _remaining_timeout(deadline)
        pure = PurePosixPath(rel_path)
        if pure.is_absolute() or ".." in pure.parts:
            continue
        candidate = ctx.project_root / rel_path
        if _has_symlink_component(ctx.project_root, rel_path):
            skipped_symlinks += 1
            continue
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            # Tracked file deleted on disk (or vanished before inclusion).
            continue
        except PermissionError:
            raise GitCompareError(
                422,
                "incomplete_snapshot",
                f"Working-tree file '{rel_path}' is not readable",
            ) from None
        except OSError:
            raise GitCompareError(
                422,
                "incomplete_snapshot",
                f"Failed to inspect working-tree file '{rel_path}'",
            ) from None

        if stat.S_ISLNK(st.st_mode):
            skipped_symlinks += 1
            continue
        if stat.S_ISDIR(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue

        resolved = candidate.resolve()
        if not _contained(resolved, project_root_resolved) or not _under_allowed(resolved):
            raise GitCompareError(
                403,
                "outside_root",
                "Working-tree file resolves outside allowed project root",
            )

        if len(files) >= limits.max_files:
            raise GitCompareError(
                413,
                "snapshot_too_large",
                f"Snapshot exceeds the {limits.max_files}-file limit",
            )
        if st.st_size > limits.max_file_bytes:
            raise GitCompareError(
                413,
                "snapshot_too_large",
                f"File '{rel_path}' exceeds the {limits.max_file_bytes}-byte limit",
            )

        try:
            with resolved.open("rb") as handle:
                raw = handle.read(limits.max_file_bytes + 1)
        except FileNotFoundError:
            # Disappeared mid-pass; retry/drift check will detect.
            raise _WorkingTreeDriftError() from None
        except PermissionError:
            raise GitCompareError(
                422,
                "incomplete_snapshot",
                f"Working-tree file '{rel_path}' is not readable",
            ) from None
        except OSError:
            raise GitCompareError(
                422,
                "incomplete_snapshot",
                f"Failed to read working-tree file '{rel_path}'",
            ) from None

        if len(raw) > limits.max_file_bytes:
            raise GitCompareError(
                413,
                "snapshot_too_large",
                f"File '{rel_path}' exceeds the {limits.max_file_bytes}-byte limit",
            )
        total_bytes += len(raw)
        if total_bytes > limits.max_total_bytes:
            raise GitCompareError(
                413,
                "snapshot_too_large",
                f"Snapshot exceeds the {limits.max_total_bytes}-byte total limit",
            )

        files[rel_path] = SnapshotFile(
            relative_path=rel_path,
            content=raw,
            content_hash=hashlib.sha256(raw).hexdigest(),
        )

    return files, skipped_symlinks, skipped_submodules


class _WorkingTreeDriftError(Exception):
    """Internal signal that a file changed while freezing the working tree."""


def read_working_tree_snapshot_sync(
    ctx: ProjectGitContext,
    *,
    requested: str,
    limits: SnapshotLimits,
    deadline: float,
) -> SnapshotData:
    """Freeze and double-verify a working-tree snapshot against concurrent edits."""
    for _attempt in range(limits.max_drift_attempts):
        _remaining_timeout(deadline)
        try:
            files_a, symlinks_a, submodules_a = _read_working_tree_once(
                ctx, limits=limits, deadline=deadline
            )
            digest_a = _manifest_digest(files_a)
            files_b, _, _ = _read_working_tree_once(
                ctx, limits=limits, deadline=deadline
            )
            digest_b = _manifest_digest(files_b)
        except _WorkingTreeDriftError:
            continue

        if digest_a != digest_b:
            continue

        total_bytes = sum(len(f.content) for f in files_a.values())
        return SnapshotData(
            project_key=ctx.project_key,
            endpoint=EndpointSnapshotInfo(
                requested=requested or "WORKING_TREE",
                resolved=digest_a,
                kind="working_tree",
                commit_sha=None,
                working_tree_digest=digest_a,
                head_commit_sha=ctx.head_commit_sha,
                file_count=len(files_a),
                total_bytes=total_bytes,
                skipped_symlinks=symlinks_a,
                skipped_submodules=submodules_a,
            ),
            files=files_a,
            manifest_digest=digest_a,
            repo_root=ctx.repo_toplevel,
            repo_relative_prefix=ctx.repo_relative_prefix,
        )

    raise GitCompareError(
        409,
        "working_tree_changed",
        "Working tree changed during comparison; retry the request",
        retryable=True,
    )


def verify_working_tree_digest_sync(
    ctx: ProjectGitContext,
    expected_digest: str,
    *,
    limits: SnapshotLimits,
    deadline: float,
) -> None:
    """Verify the current working tree still matches ``expected_digest``."""
    files, _, _ = _read_working_tree_once(ctx, limits=limits, deadline=deadline)
    if _manifest_digest(files) != expected_digest:
        raise GitCompareError(
            409,
            "working_tree_changed",
            "Working tree changed since this comparison ran; refresh the comparison",
            retryable=True,
        )


def read_two_snapshots_sync(
    *,
    project_key: str,
    project_root: Path,
    live_revision: int,
    mode: ComparisonMode,
    base_selector: str,
    target_selector: str,
    limits: SnapshotLimits | None = None,
) -> tuple[SnapshotData, SnapshotData]:
    """Resolve endpoints once and return two immutable SnapshotData objects."""
    effective_limits = limits or SnapshotLimits()
    deadline = time.monotonic() + effective_limits.timeout_seconds
    ctx = _inspect_git_context_sync(
        project_key, project_root, live_revision, deadline=deadline
    )

    if mode == "branches":
        base_sha = _resolve_commit_ref(ctx, base_selector, local_branch_only=True, deadline=deadline)
        target_sha = _resolve_commit_ref(ctx, target_selector, local_branch_only=True, deadline=deadline)
        base_snap = read_committed_snapshot_sync(
            ctx,
            requested=base_selector,
            commit_sha=base_sha,
            kind="branch",
            limits=effective_limits,
            deadline=deadline,
        )
        target_snap = read_committed_snapshot_sync(
            ctx,
            requested=target_selector,
            commit_sha=target_sha,
            kind="branch",
            limits=effective_limits,
            deadline=deadline,
        )
        return base_snap, target_snap

    if mode == "commits":
        base_sha = _resolve_commit_ref(ctx, base_selector, deadline=deadline)
        target_sha = _resolve_commit_ref(ctx, target_selector, deadline=deadline)
        base_snap = read_committed_snapshot_sync(
            ctx,
            requested=base_selector,
            commit_sha=base_sha,
            kind="commit",
            limits=effective_limits,
            deadline=deadline,
        )
        target_snap = read_committed_snapshot_sync(
            ctx,
            requested=target_selector,
            commit_sha=target_sha,
            kind="commit",
            limits=effective_limits,
            deadline=deadline,
        )
        return base_snap, target_snap

    if mode == "merge_base":
        base_input_sha = _resolve_commit_ref(ctx, base_selector, deadline=deadline)
        target_sha = _resolve_commit_ref(ctx, target_selector, deadline=deadline)
        mb_sha = _resolve_merge_base(ctx, base_input_sha, target_sha, deadline=deadline)
        base_snap = read_committed_snapshot_sync(
            ctx,
            requested=base_selector,
            commit_sha=mb_sha,
            kind="merge_base",
            limits=effective_limits,
            deadline=deadline,
        )
        target_snap = read_committed_snapshot_sync(
            ctx,
            requested=target_selector,
            commit_sha=target_sha,
            kind="commit",
            limits=effective_limits,
            deadline=deadline,
        )
        return base_snap, target_snap

    if mode == "working_tree":
        base_ref = base_selector.strip() or "HEAD"
        base_sha = _resolve_commit_ref(ctx, base_ref, deadline=deadline)
        target_label = target_selector.strip() or "WORKING_TREE"
        base_snap = read_committed_snapshot_sync(
            ctx,
            requested=base_ref,
            commit_sha=base_sha,
            kind="commit",
            limits=effective_limits,
            deadline=deadline,
        )
        target_snap = read_working_tree_snapshot_sync(
            ctx,
            requested=target_label,
            limits=effective_limits,
            deadline=deadline,
        )
        return base_snap, target_snap

    raise GitCompareError(422, "unsupported_mode", f"Unsupported comparison mode: {mode}")


async def read_two_snapshots(
    client: Neo4jClient,
    *,
    project_key: str,
    mode: ComparisonMode,
    base_selector: str,
    target_selector: str,
    limits: SnapshotLimits | None = None,
) -> tuple[SnapshotData, SnapshotData]:
    """Bounded async entry point that reads two isolated snapshots off the event loop."""
    record = await resolve_project_record(client, project_key)
    effective_limits = limits or SnapshotLimits()

    async with _CONCURRENCY_SEMAPHORE:
        return await asyncio.wait_for(
            asyncio.to_thread(
                read_two_snapshots_sync,
                project_key=record["id"],
                project_root=record["root_path"],
                live_revision=record["revision"],
                mode=mode,
                base_selector=base_selector,
                target_selector=target_selector,
                limits=effective_limits,
            ),
            timeout=effective_limits.timeout_seconds + 5.0,
        )
