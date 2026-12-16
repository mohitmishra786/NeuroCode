"""Resolve an editor UTF-16 cursor position to the innermost indexed symbol."""

from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, Field

from graph_db.neo4j_client import Neo4jClient, StaleReadError
from graph_db.source_service import (
    MAX_CONSISTENCY_ATTEMPTS,
    SourceError,
    SourceRangeModel,
    _as_int,
    _raise_if_revision_moved,
    _read_indexed_file,
    _refuse,
    _RevisionMovedError,
    _stored_range,
)
from utils.logger import get_logger

logger = get_logger("graph_db.position")

SymbolKind = Literal["module", "class", "function", "method", "variable"]

_KIND_PRIORITY: dict[SymbolKind, int] = {
    "variable": 0,
    "method": 1,
    "function": 1,
    "class": 2,
    "module": 3,
}


class Utf16PositionModel(BaseModel):
    """0-based line and UTF-16 code-unit offset matching VS Code Position."""

    line: int
    character: int


class Utf16RangeModel(BaseModel):
    """Exclusive range measured in 0-based lines and UTF-16 code units."""

    units: Literal["utf16_code_units"] = "utf16_code_units"
    line_base: Literal[0] = 0
    start: Utf16PositionModel
    end: Utf16PositionModel


class SymbolAtPositionResponse(BaseModel):
    """Metadata for the innermost indexed symbol containing a cursor position."""

    project: str
    node_id: str
    kind: SymbolKind
    name: str
    qualified_name: str | None = None
    relative_path: str
    revision: int
    content_hash: str
    position_units: Literal["utf16_code_units"] = "utf16_code_units"
    selection_range: Utf16RangeModel = Field(...)
    byte_range: SourceRangeModel
    matched_by: Literal["definition", "module"]


def _normalize_relative_path(raw: str) -> str:
    """Validate and normalize a project-relative POSIX path without root escape."""
    if not raw or "\x00" in raw or "\\" in raw:
        _refuse(403, "outside_root", "Path must be a normalized project-relative POSIX path")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or ".." in pure.parts:
        _refuse(403, "outside_root", "Relative path cannot escape the project root")
    normalized = str(pure)
    if normalized in ("", "."):
        _refuse(403, "outside_root", "Relative path must reference a file inside the project")
    return normalized


def _line_spans(data: bytes) -> list[tuple[int, int]]:
    """Return ``(line_start_byte, line_content_end_byte)`` for each 0-based line.

    Trailing ``\\r`` before ``\\n`` (or at EOF) is excluded from the editable line
    content length to match VS Code's line text model. A trailing ``\\n`` creates a
    final empty line at ``len(data)``.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    n = len(data)
    i = 0
    while i < n:
        if data[i] == 0x0A:
            end = i - 1 if i > start and data[i - 1] == 0x0D else i
            spans.append((start, end))
            start = i + 1
        i += 1
    end = n - 1 if n > start and data[n - 1] == 0x0D else n
    spans.append((start, end))
    return spans


def utf16_to_byte_offset(data: bytes, line: int, character: int, *, node_id: str) -> int:
    """Convert 0-based UTF-16 ``(line, character)`` in UTF-8 bytes to a byte offset."""
    if line < 0 or character < 0:
        _refuse(
            422,
            "invalid_position",
            "Position coordinates must be non-negative",
            node_id=node_id,
        )
    spans = _line_spans(data)
    if line >= len(spans):
        _refuse(
            422,
            "invalid_position",
            f"Line {line} is out of range (file has {len(spans)} line(s))",
            node_id=node_id,
        )
    line_start, line_end = spans[line]
    try:
        line_text = data[line_start:line_end].decode("utf-8")
    except UnicodeDecodeError:
        _refuse(422, "unsupported", "Source encoding is not supported", node_id=node_id)

    u16_bytes = line_text.encode("utf-16-le")
    u16_len = len(u16_bytes) // 2
    if character > u16_len:
        _refuse(
            422,
            "invalid_position",
            f"Character offset {character} exceeds line {line} UTF-16 length ({u16_len})",
            node_id=node_id,
        )
    prefix_u16 = u16_bytes[: character * 2]
    try:
        prefix_text = prefix_u16.decode("utf-16-le")
    except UnicodeDecodeError:
        _refuse(
            422,
            "invalid_position",
            "Character offset falls inside a UTF-16 surrogate pair",
            node_id=node_id,
        )
    return line_start + len(prefix_text.encode("utf-8"))


def byte_offset_to_utf16(
    data: bytes, spans: list[tuple[int, int]], byte_offset: int
) -> Utf16PositionModel:
    """Convert a UTF-8 byte offset within ``data`` to 0-based UTF-16 ``(line, character)``."""
    clamped = max(0, min(byte_offset, len(data)))
    # Locate the last line whose start <= clamped (line_start <= clamped).
    line_idx = 0
    for idx, (lstart, _lend) in enumerate(spans):
        if lstart <= clamped:
            line_idx = idx
        else:
            break
    line_start, line_end = spans[line_idx]
    col_bytes = min(clamped, line_end)
    prefix = data[line_start:col_bytes].decode("utf-8")
    char_units = len(prefix.encode("utf-16-le")) // 2
    return Utf16PositionModel(line=line_idx, character=char_units)


def byte_range_to_utf16(data: bytes, byte_range: SourceRangeModel) -> Utf16RangeModel:
    """Convert an exclusive UTF-8 byte range into a 0-based UTF-16 range."""
    spans = _line_spans(data)
    return Utf16RangeModel(
        start=byte_offset_to_utf16(data, spans, byte_range.start_byte),
        end=byte_offset_to_utf16(data, spans, byte_range.end_byte),
    )


def _symbol_kind(labels: list[str], is_method: Any) -> SymbolKind | None:
    label_set = set(labels)
    if "Variable" in label_set:
        return "variable"
    if "Function" in label_set:
        return "method" if is_method is True else "function"
    if "Class" in label_set:
        return "class"
    if "Module" in label_set:
        return "module"
    return None


async def resolve_symbol_at_position(
    client: Neo4jClient,
    *,
    project: str,
    relative_path: str,
    line: int,
    character: int,
    expected_revision: int | None = None,
) -> SymbolAtPositionResponse:
    """Resolve an editor cursor position to the innermost indexed symbol."""
    normalized_rel = _normalize_relative_path(relative_path)
    last_revision = 0
    for _attempt in range(MAX_CONSISTENCY_ATTEMPTS):
        try:
            return await _resolve_once(
                client,
                project=project,
                relative_path=normalized_rel,
                line=line,
                character=character,
                expected_revision=expected_revision,
            )
        except (_RevisionMovedError, StaleReadError) as exc:
            last_revision = getattr(exc, "current_revision", last_revision)
            if expected_revision is not None:
                _refuse(
                    409,
                    "revision_conflict",
                    "Project revision does not match the request",
                    project=project,
                    relative_path=normalized_rel,
                    revision=last_revision,
                    retryable=True,
                )
            continue

    _refuse(
        409,
        "revision_conflict",
        (
            f"Project '{project}' changed during each of "
            f"{MAX_CONSISTENCY_ATTEMPTS} lookups; retry the request"
        ),
        project=project,
        relative_path=normalized_rel,
        revision=last_revision,
        retryable=True,
    )


async def _resolve_once(
    client: Neo4jClient,
    *,
    project: str,
    relative_path: str,
    line: int,
    character: int,
    expected_revision: int | None,
) -> SymbolAtPositionResponse:
    module_id = f"{project}::{relative_path}"
    async with client.graph_read_checked(project) as revision:
        if expected_revision is not None and expected_revision != revision:
            _refuse(
                409,
                "revision_conflict",
                "Project revision does not match the request",
                project=project,
                relative_path=relative_path,
                revision=revision,
                retryable=True,
            )
        file_data = await client.get_file_symbol_spans(project, relative_path)
        if file_data is None:
            _refuse(
                404,
                "project_not_found",
                f"Project '{project}' is not indexed",
                project=project,
            )

        symbol_rows = file_data.get("symbols") or []
        if not symbol_rows:
            _refuse(
                404,
                "not_found",
                f"File '{relative_path}' is not in the index for project '{project}'",
                project=project,
                relative_path=relative_path,
                revision=revision,
            )

        indexed_path = symbol_rows[0].get("relative_path")
        if not isinstance(indexed_path, str) or indexed_path != relative_path:
            _refuse(404, "unavailable", "Indexed file is not available", node_id=module_id)

        root_raw = str(file_data.get("root_path") or "")
        if not root_raw:
            _refuse(404, "unavailable", "Indexed file is not available", node_id=module_id)

        content_hash = str(symbol_rows[0].get("content_hash") or "")
        if not content_hash:
            _refuse(
                409,
                "stale_source",
                "File changed since it was indexed",
                node_id=module_id,
                project=project,
                relative_path=relative_path,
                revision=revision,
                retryable=True,
            )

    try:
        raw_bytes = await _read_indexed_file(root_raw, indexed_path, module_id)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest != content_hash:
            _refuse(
                409,
                "stale_source",
                "File changed since it was indexed",
                node_id=module_id,
                project=project,
                relative_path=relative_path,
                revision=revision,
                retryable=True,
            )
        try:
            raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            _refuse(
                422,
                "unsupported",
                "Source encoding is not supported",
                node_id=module_id,
            )

        module_candidate: tuple[SymbolKind, dict[str, Any], SourceRangeModel] | None = None
        definition_candidates: list[tuple[SymbolKind, dict[str, Any], SourceRangeModel]] = []
        for row in symbol_rows:
            sid = row.get("id")
            if not isinstance(sid, str):
                continue
            kind = _symbol_kind(list(row.get("labels") or []), row.get("is_method"))
            if kind is None:
                continue
            stored = _stored_range(row)
            if stored is None:
                if kind == "module":
                    _refuse(
                        422,
                        "unsupported",
                        "Indexed module is missing source byte ranges; reindex to refresh",
                        node_id=sid,
                        project=project,
                        relative_path=relative_path,
                        retryable=True,
                    )
                continue
            if kind == "module":
                module_candidate = (kind, row, stored)
            else:
                definition_candidates.append((kind, row, stored))

        if module_candidate is None:
            _refuse(
                422,
                "unsupported",
                "Indexed module is missing source byte ranges; reindex to refresh",
                node_id=module_id,
                project=project,
                relative_path=relative_path,
                retryable=True,
            )

        cursor_byte = utf16_to_byte_offset(
            raw_bytes, line, character, node_id=module_id
        )

        # Exclusive end check (`start_byte <= cursor_byte < end_byte`) for definitions.
        matching_defs: list[tuple[SymbolKind, dict[str, Any], SourceRangeModel]] = [
            item
            for item in definition_candidates
            if _as_int(item[2].start_byte) is not None
            and item[2].start_byte <= cursor_byte < item[2].end_byte
        ]

        if matching_defs:
            matching_defs.sort(
                key=lambda item: (
                    item[2].end_byte - item[2].start_byte,
                    -item[2].start_byte,
                    _KIND_PRIORITY[item[0]],
                    str(item[1]["id"]),
                )
            )
            chosen_kind, chosen_row, chosen_range = matching_defs[0]
            matched_by: Literal["definition", "module"] = "definition"
        else:
            chosen_kind, chosen_row, chosen_range = module_candidate
            matched_by = "module"

        if not 0 <= chosen_range.start_byte <= chosen_range.end_byte <= len(raw_bytes):
            _refuse(
                422,
                "unsupported",
                "Stored source range does not match the file",
                node_id=str(chosen_row["id"]),
            )
        selection_range = byte_range_to_utf16(raw_bytes, chosen_range)
    except SourceError:
        await _raise_if_revision_moved(client, project, revision)
        raise

    await _raise_if_revision_moved(client, project, revision)

    # Confirm chosen location falls cleanly inside valid path bounds (already checked by _read_indexed_file).
    logger.info(
        "symbol_at_position",
        project=project,
        relative_path=relative_path,
        node_id=chosen_row["id"],
        revision=revision,
        matched_by=matched_by,
    )
    return SymbolAtPositionResponse(
        project=project,
        node_id=str(chosen_row["id"]),
        kind=chosen_kind,
        name=str(chosen_row.get("name") or Path(relative_path).name),
        qualified_name=chosen_row.get("qualified_name"),
        relative_path=relative_path,
        revision=revision,
        content_hash=digest,
        selection_range=selection_range,
        byte_range=chosen_range,
        matched_by=matched_by,
    )
