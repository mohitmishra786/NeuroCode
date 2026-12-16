"""Read a bounded local excerpt for one indexed symbol.

The node id is the only caller input. The file path comes from the index.
Bytes are read once; the content hash and the excerpt both use that buffer.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any, NoReturn

from pydantic import BaseModel, Field

from graph_db.neo4j_client import Neo4jClient
from utils.config import get_settings
from utils.logger import get_logger

logger = get_logger("graph_db.source")

MAX_CONTEXT_LINES = 20
MAX_FILE_BYTES = 1_048_576
MAX_EXCERPT_BYTES = 65_536
MAX_CONSISTENCY_ATTEMPTS = 5

_SUPPORTED_LABELS = frozenset({"Module", "Class", "Function", "Variable"})
_RANGE_FIELDS = (
    "start_line",
    "start_column",
    "end_line",
    "end_column",
    "start_byte",
    "end_byte",
)


class SourceError(Exception):
    """A source read that should become an HTTP error, without a file path."""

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


class SourceRangeModel(BaseModel):
    """Exclusive UTF-8 span. Lines are 1-indexed. Columns are byte columns."""

    start_line: int
    start_column: int
    end_line: int
    end_column: int
    start_byte: int
    end_byte: int


class SourceExcerptResponse(BaseModel):
    """Local excerpt for one symbol. Paths are project-relative."""

    project: str
    node_id: str
    revision: int
    relative_path: str
    language: str
    content_hash: str
    definition: SourceRangeModel
    excerpt: SourceRangeModel
    text: str
    selection_start: int = Field(description="UTF-8 byte offset of the symbol in text")
    selection_end: int = Field(description="Exclusive UTF-8 byte offset of the symbol in text")


class _RevisionMovedError(Exception):
    """Internal signal that a project commit landed during a source read."""

    def __init__(self, project_id: str, current_revision: int) -> None:
        self.project_id = project_id
        self.current_revision = current_revision
        super().__init__(project_id)


async def read_source(
    client: Neo4jClient,
    node_id: str,
    *,
    context_lines: int = 0,
    expected_revision: int | None = None,
) -> SourceExcerptResponse:
    """Return the symbol's source, or raise SourceError."""
    last_project_id: str | None = None
    last_revision = 0
    for _attempt in range(MAX_CONSISTENCY_ATTEMPTS):
        try:
            return await _read_source_once(
                client,
                node_id,
                context_lines=context_lines,
                expected_revision=expected_revision,
            )
        except _RevisionMovedError as exc:
            last_project_id = exc.project_id
            last_revision = exc.current_revision
            if expected_revision is not None:
                _refuse(
                    409,
                    "revision_conflict",
                    "Project revision does not match the request",
                    node_id=node_id,
                    project=last_project_id,
                    revision=last_revision,
                    retryable=True,
                )
            continue

    _refuse(
        409,
        "revision_conflict",
        (
            f"Project '{last_project_id}' changed during each of "
            f"{MAX_CONSISTENCY_ATTEMPTS} source reads; retry the request"
        ),
        node_id=node_id,
        project=last_project_id,
        revision=last_revision,
        retryable=True,
    )


async def _raise_if_revision_moved(
    client: Neo4jClient, project_id: str, expected: int
) -> None:
    current = await client.get_project_revision(project_id)
    if current != expected:
        raise _RevisionMovedError(project_id, current)


async def _read_source_metadata(
    client: Neo4jClient,
    node_id: str,
    project: dict[str, Any],
    project_id: str,
    revision: int,
) -> tuple[SourceRangeModel, str, str, str]:
    node = await client.get_node_by_id(node_id)
    if node is None:
        _refuse(404, "not_found", "Symbol is not in the index", node_id=node_id)

    labels = set(node.get("labels") or [])
    if not labels & _SUPPORTED_LABELS:
        _refuse(
            422,
            "unsupported",
            "This symbol has no source range",
            node_id=node_id,
        )

    stored = _stored_range(node)
    relative_path = node.get("relative_path")
    if stored is None or not isinstance(relative_path, str) or not relative_path:
        _refuse(
            422,
            "unsupported",
            "This symbol has no source range",
            node_id=node_id,
        )

    module_id = node.get("module_id") if node.get("module_id") else node_id
    if not isinstance(module_id, str):
        _refuse(422, "unsupported", "This symbol has no source range", node_id=node_id)
    module = node if module_id == node_id else await client.get_node_by_id(module_id)
    content_hash = ""
    if module is not None:
        raw_hash = module.get("content_hash")
        content_hash = raw_hash if isinstance(raw_hash, str) else ""
    if not content_hash:
        _refuse(
            409,
            "stale_source",
            "File changed since it was indexed",
            node_id=node_id,
            project=project_id,
            relative_path=relative_path,
            revision=revision,
            retryable=True,
        )

    root_raw = project.get("root_path")
    if not isinstance(root_raw, str) or not root_raw:
        _refuse(404, "unavailable", "Indexed file is not available", node_id=node_id)
    return stored, relative_path, content_hash, root_raw


async def _read_source_once(
    client: Neo4jClient,
    node_id: str,
    *,
    context_lines: int,
    expected_revision: int | None,
) -> SourceExcerptResponse:
    """Read one consistent revision's metadata and bytes, or raise _RevisionMovedError."""
    async with client.graph_read():
        project = await _project_for(client, node_id)
        if project is None:
            _refuse(404, "not_found", "Symbol is not in the index", node_id=node_id)

        project_id = str(project["id"])
        revision = int(project["revision"])
        if expected_revision is not None and expected_revision != revision:
            _refuse(
                409,
                "revision_conflict",
                "Project revision does not match the request",
                node_id=node_id,
                project=project_id,
                revision=revision,
                retryable=True,
            )

        try:
            stored, relative_path, content_hash, root_raw = await _read_source_metadata(
                client, node_id, project, project_id, revision
            )
        except SourceError:
            await _raise_if_revision_moved(client, project_id, revision)
            raise

    try:
        data = await _read_indexed_file(root_raw, relative_path, node_id)
        digest = hashlib.sha256(data).hexdigest()
        if digest != content_hash:
            _refuse(
                409,
                "stale_source",
                "File changed since it was indexed",
                node_id=node_id,
                project=project_id,
                relative_path=relative_path,
                revision=revision,
                retryable=True,
            )

        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            _refuse(
                422,
                "unsupported",
                "Source encoding is not supported",
                node_id=node_id,
            )

        start_byte = stored.start_byte
        end_byte = stored.end_byte
        if not 0 <= start_byte <= end_byte <= len(data):
            _refuse(
                422,
                "unsupported",
                "Stored source range does not match the file",
                node_id=node_id,
            )

        excerpt_start, excerpt_end = _fit_excerpt(
            data, start_byte, end_byte, context_lines, node_id
        )
        try:
            data[start_byte:end_byte].decode("utf-8")
            text = data[excerpt_start:excerpt_end].decode("utf-8")
        except UnicodeDecodeError:
            _refuse(
                422,
                "unsupported",
                "Stored source range does not match the file",
                node_id=node_id,
            )
        excerpt = _range_at(data, excerpt_start, excerpt_end)
    except SourceError:
        await _raise_if_revision_moved(client, project_id, revision)
        raise

    await _raise_if_revision_moved(client, project_id, revision)

    logger.info(
        "source_excerpt",
        node_id=node_id,
        project=project_id,
        relative_path=relative_path,
        revision=revision,
    )
    return SourceExcerptResponse(
        project=project_id,
        node_id=node_id,
        revision=revision,
        relative_path=relative_path,
        language="python",
        content_hash=digest,
        definition=stored,
        excerpt=excerpt,
        text=text,
        selection_start=start_byte - excerpt_start,
        selection_end=end_byte - excerpt_start,
    )


def _refuse(status_code: int, code: str, message: str, **extra: Any) -> NoReturn:
    node_id = extra.get("node_id")
    logger.info("source_refused", node_id=node_id, code=code)
    raise SourceError(status_code, code, message, **extra)


def _stored_range(node: dict[str, Any]) -> SourceRangeModel | None:
    values: dict[str, int] = {}
    for name in _RANGE_FIELDS:
        parsed = _as_int(node.get(name))
        if parsed is None:
            return None
        values[name] = parsed
    return SourceRangeModel(**values)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


async def _project_for(client: Neo4jClient, node_id: str) -> dict[str, Any] | None:
    rows = await client.execute_query(
        """
        MATCH (proj:Project)
        WHERE $node_id STARTS WITH proj.id + '::'
          AND coalesce(proj.published, true) = true
        RETURN proj.id AS id,
               proj.root_path AS root_path,
               coalesce(proj.revision, 0) AS revision
        ORDER BY size(proj.id) DESC
        LIMIT 1
        """,
        {"node_id": node_id},
    )
    return rows[0] if rows else None


async def _read_indexed_file(root_raw: str, relative_path: str, node_id: str) -> bytes:
    relative = Path(relative_path)
    if relative.is_absolute() or ".." in relative.parts:
        _refuse(422, "unsupported", "This symbol has no source range", node_id=node_id)

    root = Path(root_raw).expanduser().resolve()
    if not _under_allowed(root):
        _refuse(403, "outside_root", "Indexed file is outside the project", node_id=node_id)
    if not root.is_dir():
        _refuse(404, "unavailable", "Indexed file is not available", node_id=node_id)

    candidate = root / relative
    try:
        resolved = candidate.resolve()
    except OSError:
        _refuse(404, "unavailable", "Indexed file is not available", node_id=node_id)
    if not resolved.exists():
        _refuse(404, "unavailable", "Indexed file is not available", node_id=node_id)
    if not _contained(resolved, root) or not _under_allowed(resolved):
        _refuse(403, "outside_root", "Indexed file is outside the project", node_id=node_id)
    if not resolved.is_file():
        _refuse(404, "unavailable", "Indexed file is not available", node_id=node_id)

    kind, data = await asyncio.to_thread(_read_bounded, resolved, MAX_FILE_BYTES)
    if kind == "permission":
        _refuse(403, "permission_denied", "Indexed file is not readable", node_id=node_id)
    if kind == "missing":
        _refuse(404, "unavailable", "Indexed file is not available", node_id=node_id)
    if kind == "too_large":
        _refuse(413, "too_large", "Source file exceeds the read limit", node_id=node_id)
    if kind != "ok":
        _refuse(404, "unavailable", "Indexed file is not available", node_id=node_id)
    return data


def _read_bounded(path: Path, limit: int) -> tuple[str, bytes]:
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except PermissionError:
        return "permission", b""
    except FileNotFoundError:
        return "missing", b""
    except OSError:
        return "os", b""
    if len(data) > limit:
        return "too_large", b""
    return "ok", data


def _under_allowed(path: Path) -> bool:
    allowed_raw = get_settings().api.allowed_parse_paths
    if not allowed_raw:
        return False
    for raw in allowed_raw:
        base = Path(raw).expanduser().resolve()
        if _contained(path, base):
            return True
    return False


def _contained(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _fit_excerpt(
    data: bytes,
    start_byte: int,
    end_byte: int,
    context_lines: int,
    node_id: str,
) -> tuple[int, int]:
    lines = max(0, min(context_lines, MAX_CONTEXT_LINES))
    for count in range(lines, -1, -1):
        excerpt_start, excerpt_end = _expand(data, start_byte, end_byte, count)
        if excerpt_end - excerpt_start <= MAX_EXCERPT_BYTES:
            return excerpt_start, excerpt_end
    _refuse(413, "too_large", "Source excerpt exceeds the response limit", node_id=node_id)


def _expand(data: bytes, start_byte: int, end_byte: int, context_lines: int) -> tuple[int, int]:
    if context_lines <= 0:
        return start_byte, end_byte
    starts = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            starts.append(index + 1)

    def line_index(offset: int) -> int:
        probe = offset if offset < len(data) else max(len(data) - 1, 0)
        found = 0
        for index, line_start in enumerate(starts):
            if line_start <= probe:
                found = index
            else:
                break
        return found

    first = line_index(start_byte)
    last = line_index(end_byte - 1 if end_byte > start_byte else start_byte)
    new_first = max(0, first - context_lines)
    new_last = min(len(starts) - 1, last + context_lines)
    excerpt_start = starts[new_first]
    if new_last + 1 < len(starts):
        excerpt_end = starts[new_last + 1]
    else:
        excerpt_end = len(data)
    return excerpt_start, excerpt_end


def _range_at(data: bytes, start: int, end: int) -> SourceRangeModel:
    start_line, start_column = _position(data, start)
    end_line, end_column = _position(data, end)
    return SourceRangeModel(
        start_line=start_line,
        start_column=start_column,
        end_line=end_line,
        end_column=end_column,
        start_byte=start,
        end_byte=end,
    )


def _position(data: bytes, offset: int) -> tuple[int, int]:
    """1-indexed line and 0-indexed UTF-8 byte column. CR does not advance."""
    line = 1
    column = 0
    for byte in data[:offset]:
        if byte == 0x0A:
            line += 1
            column = 0
        elif byte != 0x0D:
            column += 1
    return line, column
