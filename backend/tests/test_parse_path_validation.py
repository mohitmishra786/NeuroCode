"""Tests for parse path allowlist enforcement (security R14)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from api.path_security import validate_parse_directory
from utils.config import get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_allows_path_under_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setenv("API_ALLOWED_PARSE_PATHS", str(tmp_path))
    get_settings.cache_clear()

    result = validate_parse_directory(str(project))
    assert Path(result) == project.resolve()


def test_rejects_outside_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("API_ALLOWED_PARSE_PATHS", str(allowed))
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="allowed"):
        validate_parse_directory(str(outside))


def test_rejects_traversal_segments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("API_ALLOWED_PARSE_PATHS", str(allowed))
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="traversal"):
        validate_parse_directory(str(allowed / ".." / "secret"))


def test_rejects_missing_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_ALLOWED_PARSE_PATHS", str(tmp_path))
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="does not exist"):
        validate_parse_directory(str(tmp_path / "nope"))


async def test_tree_and_parse_enforce_same_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException
    from pydantic import ValidationError

    from api.routes.graph import ParseRequest, get_project_tree

    root = tmp_path / "workspace"
    sibling = tmp_path / "workspace-other"
    root.mkdir()
    sibling.mkdir()
    link = root / "link"
    link.symlink_to(sibling, target_is_directory=True)
    monkeypatch.setenv("API_ALLOWED_PARSE_PATHS", str(root))

    assert ParseRequest(path=str(root)).path == str(root.resolve())
    assert (await get_project_tree(str(root)))["children"] == []
    for path in (sibling, link, root / ".." / sibling.name, sibling / "missing"):
        with pytest.raises(ValidationError, match="allowed"):
            ParseRequest(path=str(path))
        with pytest.raises(HTTPException) as exc:
            await get_project_tree(str(path))
        assert exc.value.status_code == 422
        assert str(tmp_path) not in exc.value.detail
