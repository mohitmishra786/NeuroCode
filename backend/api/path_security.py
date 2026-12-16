"""Filesystem path validation for local codebase operations."""

from __future__ import annotations

import os
from pathlib import Path

from utils.config import get_settings


def validate_parse_directory(path: str) -> str:
    """Return a canonical directory inside a configured parse root."""
    if not path or "\x00" in path:
        raise ValueError("Invalid project directory")
    if ".." in Path(path).parts:
        raise ValueError("Path traversal not allowed")

    roots = get_settings().api.allowed_parse_paths
    if not roots:
        raise ValueError("No allowed parse paths configured (API_ALLOWED_PARSE_PATHS)")

    try:
        resolved = os.path.normpath(os.path.realpath(os.path.expanduser(path)))
    except (OSError, RuntimeError) as exc:
        raise ValueError("Invalid project directory") from exc

    for raw in roots:
        base = os.path.realpath(os.path.expanduser(raw))
        # Include the directory separator so sibling names cannot match a prefix.
        if resolved == base:
            return _require_directory(base)
        if resolved.startswith(os.path.join(base, "")):
            return _require_directory(resolved)
    raise ValueError("Path not in allowed directories (API_ALLOWED_PARSE_PATHS)")


def _require_directory(path: str) -> str:
    if not os.path.exists(path):
        raise ValueError("Path does not exist")
    if not os.path.isdir(path):
        raise ValueError("Path must be a directory")
    return path
