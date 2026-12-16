"""
Project identity detection for stable graph scoping.

A project key makes node IDs stable across machines and checkouts of the
same logical repository, and keeps unrelated repositories isolated in a
shared Neo4j database.

Key derivation:
1. Explicit override (caller-supplied ``--project`` / request field).
2. Normalized ``origin`` git remote URL (``github.com/owner/repo``), when
   the project root is a git repository with a remote.
3. Root directory name (fallback for plain directories).

Keys never contain the ``::`` ID delimiter.

Requires Python 3.11+.
"""

import re
import subprocess
from pathlib import Path

# Bumped when the node/ID scheme changes in a way that requires reindexing.
# 1: pre-scoping IDs (absolute or bare relative paths, no Project nodes)
# 2: project-scoped IDs (``project_key::relative/path::scope``)
INDEX_VERSION = 2

_GIT_TIMEOUT_SECONDS = 5.0


def normalize_git_url(url: str) -> str:
    """
    Normalize a git remote URL to a stable, portable key fragment.

    ``git@github.com:owner/repo.git`` -> ``github.com/owner/repo``
    ``https://github.com/owner/repo.git`` -> ``github.com/owner/repo``
    """
    key = url.strip()
    if key.startswith("git@"):
        key = key[len("git@"):].replace(":", "/", 1)
    elif "://" in key:
        key = key.split("://", 1)[1]
    # Strip credentials embedded in HTTPS URLs.
    if "@" in key:
        host, _, rest = key.partition("/")
        if "@" in host:
            key = f"{host.rsplit('@', 1)[1]}/{rest}" if rest else host.rsplit("@", 1)[1]
    if key.endswith(".git"):
        key = key[: -len(".git")]
    return key


def detect_project(root: Path, override: str | None = None) -> tuple[str, str | None]:
    """
    Detect the stable identity of the project at ``root``.

    Args:
        root: Project root directory
        override: Explicit project key (wins over detection)

    Returns:
        Tuple of (project_key, remote_url_or_None)
    """
    if override:
        key = _sanitize_key(override)
        return key, None

    remote = _git_origin_url(root)
    if remote:
        return _sanitize_key(normalize_git_url(remote)), remote

    return _sanitize_key(root.name), None


def _git_origin_url(root: Path) -> str | None:
    """Read the origin remote URL of a git checkout, if any."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    return url or None


def _sanitize_key(key: str) -> str:
    """Make a string safe for use inside ``::``-delimited node IDs."""
    sanitized = key.strip().replace("::", "__")
    sanitized = re.sub(r"\s+", "_", sanitized)
    return sanitized or "default-project"
