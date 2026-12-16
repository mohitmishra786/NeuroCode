"""Canonical graph diffing and side-labeled impact analysis for Git snapshots.

Parses two isolated ``SnapshotData`` trees using ``ProjectParser`` in temporary
directories outside watched roots, computes position-independent AST structural
fingerprints, performs conservative one-to-one rename matching, diffs confirmed
``CALLS``/``IMPORTS``/``INHERITS`` relationships separately from unresolved
references, and evaluates reverse impact on the base and target graphs using
Phase 5's ``ImpactAnalysisService``.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field
from tree_sitter import Node, Parser

from graph_db.git_snapshot import (
    ComparisonMode,
    EndpointSnapshotInfo,
    GitCompareError,
    SnapshotData,
)
from graph_db.impact_service import (
    ANALYSIS_LIMITATIONS,
    DEFAULT_IMPACT_DEPTH,
    IMPACT_DISCLAIMER,
    MAX_DEPTH,
    TEST_HEURISTIC_RULE,
    FullImpactResult,
    ImpactAnalysisService,
    ImpactEdge,
    ImpactNodeItem,
)
from parser.models import (
    ClassInfo,
    FunctionInfo,
    ModuleInfo,
    PackageInfo,
    Relationship,
    SourceLocation,
    VariableInfo,
)
from parser.project_parser import ProjectParser
from utils.logger import get_logger

logger = get_logger("graph_db.git_compare")

SymbolChangeType = Literal[
    "added",
    "removed",
    "modified",
    "moved",
    "renamed",
    "location_changed",
]
SymbolKind = Literal["module", "class", "function", "method", "variable"]
EdgeChangeType = Literal["added", "removed", "modified"]
SideLabel = Literal["base", "target"]

_THREAD_LOCAL = threading.local()


def _get_py_parser() -> Parser:
    parser: Parser | None = getattr(_THREAD_LOCAL, "py_parser", None)
    if parser is None:
        parser = Parser(ProjectParser.PYTHON_LANG)
        _THREAD_LOCAL.py_parser = parser
    return parser


class LocationSpan(BaseModel):
    """Normalized 1-indexed line and 0-indexed byte span (no filesystem paths)."""

    start_line: int
    start_column: int = 0
    end_line: int
    end_column: int = 0
    start_byte: int
    end_byte: int


@dataclass(frozen=True, slots=True)
class SnapshotSymbolLocation:
    """Symbol relative path and exact byte span inside one snapshot side."""

    relative_path: str
    location: LocationSpan | None


class SymbolChangeItem(BaseModel):
    """One structural, rename, move, or location change between snapshots."""

    change_type: SymbolChangeType
    kind: SymbolKind
    id: str
    before_id: str | None = None
    after_id: str | None = None
    name: str
    before_name: str | None = None
    after_name: str | None = None
    qualified_name: str | None = None
    before_path: str | None = None
    after_path: str | None = None
    before_location: LocationSpan | None = None
    after_location: LocationSpan | None = None
    content_changed: bool = False
    path_changed: bool = False
    match_evidence: str | None = None
    side_availability: Literal["base", "target", "both"]


class RelationshipChangeItem(BaseModel):
    """One added, removed, or property-modified confirmed dependency edge."""

    change_type: EdgeChangeType
    relationship_type: Literal["CALLS", "IMPORTS", "INHERITS"]
    source_id: str
    target_id: str
    before_source_id: str | None = None
    before_target_id: str | None = None
    after_source_id: str | None = None
    after_target_id: str | None = None
    before_properties: dict[str, Any] | None = None
    after_properties: dict[str, Any] | None = None
    before_location: LocationSpan | None = None
    after_location: LocationSpan | None = None
    unchanged_caller_resolution_changed: bool = False
    side_availability: Literal["base", "target", "both"]


UnresolvedChangeType = Literal[
    "became_unresolved",
    "newly_resolved",
    "added_unresolved",
    "removed_unresolved",
]


class UnresolvedReferenceChangeItem(BaseModel):
    """Reference whose static resolution or presence in unresolved sets changed."""

    change_type: UnresolvedChangeType
    ref_type: Literal["call", "import"]
    source_id: str
    before_source_id: str | None = None
    after_source_id: str | None = None
    reference_name: str
    relative_path: str
    before_path: str | None = None
    after_path: str | None = None
    line_number: int | None = None
    before_line_number: int | None = None
    after_line_number: int | None = None
    side_availability: Literal["base", "target", "both"] = "both"


class SideImpactPathItem(BaseModel):
    """Reachability item labeled explicitly with the graph side it came from."""

    side: SideLabel
    id: str
    name: str
    type: str
    qualified_name: str | None = None
    file_path: str | None = None
    line_number: int | None = None
    depth: int
    relationship_types: list[str]
    path: list[ImpactEdge]
    via_owned_symbol: str | None = None
    reason: str
    confidence: str = "confirmed"


class SymbolImpactSideEvaluation(BaseModel):
    """Side-scoped reverse impact for one changed symbol or endpoint."""

    subject_id: str
    change_type: str
    side: SideLabel
    total_incoming: int = 0
    total_outgoing: int = 0
    total_affected_tests: int = 0
    has_more_incoming: bool = False
    has_more_outgoing: bool = False
    has_more_affected_tests: bool = False
    truncated: bool = False
    partial: bool = False
    incoming: list[SideImpactPathItem] = Field(default_factory=list)
    outgoing: list[SideImpactPathItem] = Field(default_factory=list)
    affected_tests: list[SideImpactPathItem] = Field(default_factory=list)


class ComparisonSummary(BaseModel):
    """Exact aggregate counts across the entire comparison (independent of pagination)."""

    symbols_added: int = 0
    symbols_removed: int = 0
    symbols_modified: int = 0
    symbols_moved: int = 0
    symbols_renamed: int = 0
    symbols_location_changed: int = 0
    edges_added: int = 0
    edges_removed: int = 0
    edges_modified: int = 0
    unresolved_became_unresolved: int = 0
    unresolved_newly_resolved: int = 0
    unresolved_added_unresolved: int = 0
    unresolved_removed_unresolved: int = 0
    rename_ambiguous_count: int = 0
    impacted_base_count: int = 0
    impacted_target_count: int = 0
    affected_tests_base_count: int = 0
    affected_tests_target_count: int = 0
    impact_partial_base: bool = False
    impact_partial_target: bool = False
    partial: bool = False


class ComparisonGraphResult(BaseModel):
    """Complete canonical diff and side-labeled impact result for two snapshots."""

    project: str
    mode: ComparisonMode
    live_revision: int
    base: EndpointSnapshotInfo
    target: EndpointSnapshotInfo
    max_depth: int
    relationships: list[str]
    semantics: str = "static_reachability"
    detection_method: str = "naming_heuristic"
    heuristic_rule: str = TEST_HEURISTIC_RULE
    disclaimer: str = IMPACT_DISCLAIMER
    limitations: list[str] = Field(default_factory=lambda: list(ANALYSIS_LIMITATIONS))
    parent_change_policy: str = (
        "Container structural fingerprints (modules and classes) include child edits."
    )
    summary: ComparisonSummary
    symbol_changes: list[SymbolChangeItem] = Field(default_factory=list)
    relationship_changes: list[RelationshipChangeItem] = Field(default_factory=list)
    unresolved_changes: list[UnresolvedReferenceChangeItem] = Field(default_factory=list)
    impact_results: list[SymbolImpactSideEvaluation] = Field(default_factory=list)
    truncated: bool = False
    partial: bool = False


@dataclass(slots=True)
class _ParsedSymbolRecord:
    id: str
    kind: SymbolKind
    name: str
    qualified_name: str
    module_id: str
    relative_path: str
    container_scope: tuple[str, ...]
    scope_path: tuple[str, ...]
    structural_fingerprint: str
    rename_fingerprint: str
    signature_key: str
    location: LocationSpan | None


@dataclass(frozen=True, slots=True)
class _SnapshotReferenceRecord:
    ref_type: Literal["call", "import"]
    source_id: str
    module_id: str
    reference_name: str
    relative_path: str
    line_number: int | None
    resolved_target_id: str
    explicit_binding: str | None


@dataclass(slots=True)
class _ParsedSnapshotGraph:
    project_key: str
    packages: list[PackageInfo]
    modules: list[ModuleInfo]
    relationships: list[Relationship]
    symbols: dict[str, _ParsedSymbolRecord]
    references: list[_SnapshotReferenceRecord]
    call_locations: dict[tuple[str, str], LocationSpan]
    import_locations: dict[tuple[str, str], LocationSpan]
    inherit_locations: dict[tuple[str, str], LocationSpan]
    node_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    structural_edges: list[tuple[str, str, str]] = field(default_factory=list)
    dependency_edges: list[tuple[str, str, str]] = field(default_factory=list)
    structural_children_by_src: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict)
    incoming_by_dst: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    outgoing_by_src: dict[tuple[str, str], list[str]] = field(default_factory=dict)


class _SnapshotGraphClient:
    """In-memory read-only client adapter allowing ImpactAnalysisService over a snapshot."""

    def __init__(self, graph: _ParsedSnapshotGraph) -> None:
        self._graph = graph

    @asynccontextmanager
    async def graph_read_checked(self, project_key: str) -> AsyncIterator[int]:
        yield 0

    async def get_impact_node(self, node_id: str) -> dict[str, Any] | None:
        return self._graph.node_records.get(node_id)

    async def get_structural_children_frontier(
        self,
        frontier_ids: list[str],
        project_key: str,
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        if not frontier_ids:
            return []
        prefix = f"{project_key}::"
        by_src = self._graph.structural_children_by_src
        node_records = self._graph.node_records
        rows: list[dict[str, Any]] = []
        for src in frontier_ids:
            for _, dst, rel_type in by_src.get(src, ()):
                if not dst.startswith(prefix):
                    continue
                child = node_records.get(dst)
                rows.append(
                    {
                        "source_id": src,
                        "target_id": dst,
                        "rel_type": rel_type,
                        "labels": child["labels"] if child else [],
                    }
                )
        rows.sort(key=lambda r: (r["source_id"], r["target_id"], r["rel_type"]))
        return rows[:limit]

    async def get_dependency_frontier(
        self,
        frontier_ids: list[str],
        visited_ids: list[str],
        project_key: str,
        rel_types: list[str],
        direction: str,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        if not frontier_ids or not rel_types:
            return []
        vset = set(visited_ids)
        prefix = f"{project_key}::"
        node_records = self._graph.node_records
        rows: list[dict[str, Any]] = []
        if direction == "incoming":
            adj = self._graph.incoming_by_dst
            for dst in frontier_ids:
                for rel_type in rel_types:
                    for src in adj.get((dst, rel_type), ()):
                        if not src.startswith(prefix) or src in vset:
                            continue
                        neighbor = node_records.get(src)
                        if neighbor is None:
                            continue
                        rows.append(
                            {
                                "node_id": src,
                                "name": neighbor["name"],
                                "labels": neighbor["labels"],
                                "qualified_name": neighbor["qualified_name"],
                                "path": neighbor["path"],
                                "line_number": neighbor["line_number"],
                                "source_id": src,
                                "target_id": dst,
                                "rel_type": rel_type,
                                "via_id": dst,
                            }
                        )
        elif direction == "outgoing":
            adj = self._graph.outgoing_by_src
            for src in frontier_ids:
                for rel_type in rel_types:
                    for dst in adj.get((src, rel_type), ()):
                        if not dst.startswith(prefix) or dst in vset:
                            continue
                        neighbor = node_records.get(dst)
                        if neighbor is None:
                            continue
                        rows.append(
                            {
                                "node_id": dst,
                                "name": neighbor["name"],
                                "labels": neighbor["labels"],
                                "qualified_name": neighbor["qualified_name"],
                                "path": neighbor["path"],
                                "line_number": neighbor["line_number"],
                                "source_id": src,
                                "target_id": dst,
                                "rel_type": rel_type,
                                "via_id": src,
                            }
                        )
        rows.sort(key=lambda r: (r["node_id"], r["rel_type"], r["via_id"]))
        return rows[:limit]


def _loc_span(loc: SourceLocation | None) -> LocationSpan | None:
    if loc is None:
        return None
    return LocationSpan(
        start_line=loc.line,
        start_column=loc.column,
        end_line=loc.end_line,
        end_column=loc.end_column,
        start_byte=loc.start_byte,
        end_byte=loc.end_byte,
    )


def _cst_digest(
    node: Node,
    content: bytes,
    *,
    mask_node_id: int | None = None,
) -> str:
    """Compute a position- and comment-independent SHA-256 over a Tree-sitter CST."""
    hasher = hashlib.sha256()

    def walk(cur: Node) -> None:
        if cur.type == "comment":
            return
        if mask_node_id is not None and cur.id == mask_node_id:
            hasher.update(b"MASK:__SELF__\x00")
            return
        if cur.child_count == 0:
            hasher.update(cur.type.encode("utf-8"))
            hasher.update(b":")
            hasher.update(content[cur.start_byte : cur.end_byte])
            hasher.update(b"\x00")
            return
        hasher.update(b"(")
        hasher.update(cur.type.encode("utf-8"))
        hasher.update(b"\x00")
        for child in cur.children:
            walk(child)
        hasher.update(b")\x00")

    walk(node)
    return hasher.hexdigest()


def _collect_ast_fingerprints(
    content: bytes,
    *,
    parser: Parser | None = None,
) -> tuple[str, dict[tuple[str, tuple[str, ...]], tuple[str, str]]]:
    """Return (module_fp, {(kind, scope_path): (structural_fp, rename_fp)})."""
    active_parser = parser or _get_py_parser()
    tree = active_parser.parse(content)
    root = tree.root_node
    module_fp = _cst_digest(root, content)
    results: dict[tuple[str, tuple[str, ...]], tuple[str, str]] = {}

    def walk_block(block: Node, scope: tuple[str, ...], *, in_func: bool, in_class: bool) -> None:
        for child in block.children:
            ctype = child.type
            if ctype == "decorated_definition":
                target = child.child_by_field_name("definition")
                if target is not None:
                    handle_def(target, child, scope, in_func=in_func, in_class=in_class)
            elif ctype in ("function_definition", "class_definition"):
                handle_def(child, child, scope, in_func=in_func, in_class=in_class)
            elif ctype == "expression_statement" and not in_func:
                for sub in child.children:
                    if sub.type == "assignment":
                        left = sub.child_by_field_name("left")
                        if left is not None and left.type == "identifier":
                            vname = content[left.start_byte : left.end_byte].decode(
                                "utf-8", errors="replace"
                            )
                            s_fp = _cst_digest(sub, content)
                            r_fp = _cst_digest(sub, content, mask_node_id=left.id)
                            results[("variable", (*scope, vname))] = (s_fp, r_fp)

    def handle_def(
        def_node: Node,
        outer_node: Node,
        scope: tuple[str, ...],
        *,
        in_func: bool,
        in_class: bool,
    ) -> None:
        name_node = def_node.child_by_field_name("name")
        if name_node is None:
            return
        name = content[name_node.start_byte : name_node.end_byte].decode(
            "utf-8", errors="replace"
        )
        new_scope = (*scope, name)
        s_fp = _cst_digest(outer_node, content)
        r_fp = _cst_digest(outer_node, content, mask_node_id=name_node.id)
        if def_node.type == "function_definition":
            kind = "method" if (in_class and not in_func) else "function"
            results[(kind, new_scope)] = (s_fp, r_fp)
            body = def_node.child_by_field_name("body")
            if body is not None:
                walk_block(body, new_scope, in_func=True, in_class=in_class)
        elif def_node.type == "class_definition":
            results[("class", new_scope)] = (s_fp, r_fp)
            body = def_node.child_by_field_name("body")
            if body is not None:
                walk_block(body, new_scope, in_func=in_func, in_class=True)

    walk_block(root, (), in_func=False, in_class=False)
    return module_fp, results


def _register_module_symbols(
    mod: ModuleInfo,
    module_fp: str,
    ast_fps: dict[tuple[str, tuple[str, ...]], tuple[str, str]],
    *,
    symbols: dict[str, _ParsedSymbolRecord],
    node_records: dict[str, dict[str, Any]],
    call_locations: dict[tuple[str, str], LocationSpan],
    import_locations: dict[tuple[str, str], LocationSpan],
    inherit_locations: dict[tuple[str, str], LocationSpan],
) -> None:
    symbols[mod.id] = _ParsedSymbolRecord(
        id=mod.id,
        kind="module",
        name=mod.name,
        qualified_name=mod.qualified_name,
        module_id=mod.id,
        relative_path=mod.relative_path,
        container_scope=(),
        scope_path=(),
        structural_fingerprint=module_fp,
        rename_fingerprint=module_fp,
        signature_key=f"module:{len(mod.classes)}:{len(mod.functions)}",
        location=_loc_span(mod.location),
    )
    node_records[mod.id] = {
        "id": mod.id,
        "name": mod.name,
        "labels": ["Module"],
        "qualified_name": mod.qualified_name,
        "path": mod.relative_path,
        "line_number": None,
    }

    for imp in mod.imports:
        if imp.location is not None:
            target_mod = imp.resolved_module or imp.module_name
            import_locations.setdefault(
                (mod.id, target_mod),
                LocationSpan(
                    start_line=imp.location.line,
                    end_line=imp.location.end_line,
                    start_byte=imp.location.start_byte,
                    end_byte=imp.location.end_byte,
                ),
            )

    def register_var(var: VariableInfo, scope: tuple[str, ...]) -> None:
        v_scope = (*scope, var.name)
        s_fp, r_fp = ast_fps.get(
            ("variable", v_scope),
            (
                hashlib.sha256(f"var:{var.name}:{var.type_hint}:{var.initial_value}".encode()).hexdigest(),
                hashlib.sha256(f"var:{var.type_hint}:{var.initial_value}".encode()).hexdigest(),
            ),
        )
        symbols[var.id] = _ParsedSymbolRecord(
            id=var.id,
            kind="variable",
            name=var.name,
            qualified_name=f"{mod.qualified_name}.{'.'.join(v_scope)}",
            module_id=mod.id,
            relative_path=mod.relative_path,
            container_scope=scope,
            scope_path=v_scope,
            structural_fingerprint=s_fp,
            rename_fingerprint=r_fp,
            signature_key=f"var:{var.type_hint or ''}",
            location=_loc_span(var.span or var.location),
        )
        node_records[var.id] = {
            "id": var.id,
            "name": var.name,
            "labels": ["Variable"],
            "qualified_name": symbols[var.id].qualified_name,
            "path": mod.relative_path,
            "line_number": var.location.line if var.location else None,
        }

    def register_func(func: FunctionInfo, scope: tuple[str, ...], kind: SymbolKind) -> None:
        f_scope = (*scope, func.name)
        s_fp, r_fp = ast_fps.get(
            (kind, f_scope),
            (
                hashlib.sha256(f"{func.signature}:{func.body_hash}".encode()).hexdigest(),
                hashlib.sha256(f"anon:{func.body_hash}".encode()).hexdigest(),
            ),
        )
        symbols[func.id] = _ParsedSymbolRecord(
            id=func.id,
            kind=kind,
            name=func.name,
            qualified_name=func.qualified_name,
            module_id=mod.id,
            relative_path=mod.relative_path,
            container_scope=scope,
            scope_path=f_scope,
            structural_fingerprint=s_fp,
            rename_fingerprint=r_fp,
            signature_key=func.signature,
            location=_loc_span(func.span or func.location),
        )
        node_records[func.id] = {
            "id": func.id,
            "name": func.name,
            "labels": ["Function"],
            "qualified_name": func.qualified_name,
            "path": mod.relative_path,
            "line_number": func.location.line if func.location else None,
        }
        for ref in func.references:
            if ref.resolved_id and ref.location is not None:
                call_locations.setdefault(
                    (func.id, ref.resolved_id),
                    LocationSpan(
                        start_line=ref.location.line,
                        end_line=ref.location.end_line,
                        start_byte=ref.location.start_byte,
                        end_byte=ref.location.end_byte,
                    ),
                )
        for nested in func.nested_functions:
            register_func(nested, f_scope, "function")

    def register_class(cls: ClassInfo, scope: tuple[str, ...]) -> None:
        c_scope = (*scope, cls.name)
        s_fp, r_fp = ast_fps.get(
            ("class", c_scope),
            (
                hashlib.sha256(f"class:{cls.name}:{cls.bases}".encode()).hexdigest(),
                hashlib.sha256(f"class:{cls.bases}".encode()).hexdigest(),
            ),
        )
        symbols[cls.id] = _ParsedSymbolRecord(
            id=cls.id,
            kind="class",
            name=cls.name,
            qualified_name=cls.qualified_name,
            module_id=mod.id,
            relative_path=mod.relative_path,
            container_scope=scope,
            scope_path=c_scope,
            structural_fingerprint=s_fp,
            rename_fingerprint=r_fp,
            signature_key=f"class({','.join(cls.bases)})",
            location=_loc_span(cls.span or cls.location),
        )
        node_records[cls.id] = {
            "id": cls.id,
            "name": cls.name,
            "labels": ["Class"],
            "qualified_name": cls.qualified_name,
            "path": mod.relative_path,
            "line_number": cls.location.line if cls.location else None,
        }
        if cls.location is not None:
            for base_id in cls.resolved_bases:
                inherit_locations.setdefault(
                    (cls.id, base_id),
                    LocationSpan(
                        start_line=cls.location.line,
                        end_line=cls.location.end_line,
                        start_byte=cls.location.start_byte,
                        end_byte=cls.location.end_byte,
                    ),
                )
        for method in cls.methods:
            register_func(method, c_scope, "method")
        for var in cls.class_variables:
            register_var(var, c_scope)
        for nested in cls.nested_classes:
            register_class(nested, c_scope)

    for var in mod.variables:
        register_var(var, ())
    for func in mod.functions:
        register_func(func, (), "function")
    for cls in mod.classes:
        register_class(cls, ())


def _parse_snapshot_sync(
    snapshot: SnapshotData,
    *,
    skip_fingerprint_paths: frozenset[str] = frozenset(),
) -> _ParsedSnapshotGraph:
    """Materialize ``snapshot`` outside watched roots and parse canonically."""
    with snapshot.materialized_directory() as temp_dir:
        pp = ProjectParser(temp_dir, project_key=snapshot.project_key)
        packages, modules, relationships = pp.parse_project()
        if pp.errors:
            raise GitCompareError(
                422,
                "incomplete_snapshot",
                f"Failed to parse {len(pp.errors)} Python file(s) in '{snapshot.endpoint.requested}'",
            )

    symbols: dict[str, _ParsedSymbolRecord] = {}
    node_records: dict[str, dict[str, Any]] = {}
    call_locations: dict[tuple[str, str], LocationSpan] = {}
    import_locations: dict[tuple[str, str], LocationSpan] = {}
    inherit_locations: dict[tuple[str, str], LocationSpan] = {}
    references: list[_SnapshotReferenceRecord] = []

    for pkg in packages:
        node_records[pkg.id] = {
            "id": pkg.id,
            "name": pkg.name,
            "labels": ["Package"],
            "qualified_name": pkg.qualified_name,
            "path": pkg.id.split("::", 1)[1] if "::" in pkg.id else pkg.name,
            "line_number": None,
        }

    def iter_module_funcs(mod: ModuleInfo) -> list[tuple[FunctionInfo, ClassInfo | None]]:
        collected: list[tuple[FunctionInfo, ClassInfo | None]] = []

        def walk_fn(fn: FunctionInfo, cls: ClassInfo | None) -> None:
            collected.append((fn, cls))
            for nested in fn.nested_functions:
                walk_fn(nested, cls)

        def walk_cls(cls: ClassInfo) -> None:
            for method in cls.methods:
                walk_fn(method, cls)
            for nested in cls.nested_classes:
                walk_cls(nested)

        for cls in mod.classes:
            walk_cls(cls)
        for fn in mod.functions:
            walk_fn(fn, None)
        return collected

    py_parser = _get_py_parser()
    for mod in modules:
        snap_file = snapshot.files.get(mod.relative_path)
        raw_bytes = snap_file.content if snap_file is not None else b""
        if mod.relative_path in skip_fingerprint_paths and snap_file is not None:
            # Byte-identical files at matching paths share canonical IDs and ASTs;
            # skip the extra Tree-sitter CST pass and fall back to body hashes.
            module_fp = f"unchanged:{snap_file.content_hash}"
            ast_fps: dict[tuple[str, tuple[str, ...]], tuple[str, str]] = {}
        else:
            module_fp, ast_fps = _collect_ast_fingerprints(raw_bytes, parser=py_parser)
        _register_module_symbols(
            mod,
            module_fp,
            ast_fps,
            symbols=symbols,
            node_records=node_records,
            call_locations=call_locations,
            import_locations=import_locations,
            inherit_locations=inherit_locations,
        )

        alias_map: dict[str, str] = {}
        for imp in mod.imports:
            target_mod = imp.resolved_module or imp.module_name
            if imp.imported_names:
                for name in imp.imported_names:
                    if name == "*":
                        continue
                    alias = imp.aliases.get(name, name)
                    alias_map[alias] = f"{target_mod}.{name}"
            elif imp.module_name:
                bound = imp.aliases.get(imp.module_name) or imp.module_name.split(".")[0]
                alias_map[bound] = imp.module_name

            references.append(
                _SnapshotReferenceRecord(
                    ref_type="import",
                    source_id=mod.id,
                    module_id=mod.id,
                    reference_name=target_mod,
                    relative_path=mod.relative_path,
                    line_number=imp.location.line if imp.location else None,
                    resolved_target_id=pp.qualified_to_id.get(target_mod, ""),
                    explicit_binding=f"import:{target_mod}" if target_mod else None,
                )
            )

        for fn, parent_cls in iter_module_funcs(mod):
            for ref in fn.references:
                if ref.ref_type != "call":
                    continue
                head, sep, tail = ref.name.partition(".")
                if head in alias_map:
                    bound = alias_map[head]
                    explicit_binding = f"import:{bound}.{tail}" if sep else f"import:{bound}"
                elif head == "self" and parent_cls is not None and tail:
                    explicit_binding = f"self:{parent_cls.qualified_name}.{tail}"
                else:
                    explicit_binding = None
                references.append(
                    _SnapshotReferenceRecord(
                        ref_type="call",
                        source_id=fn.id,
                        module_id=mod.id,
                        reference_name=ref.name,
                        relative_path=mod.relative_path,
                        line_number=ref.location.line if ref.location else None,
                        resolved_target_id=ref.resolved_id or "",
                        explicit_binding=explicit_binding,
                    )
                )

    structural_edges: set[tuple[str, str, str]] = set()
    dependency_edges: set[tuple[str, str, str]] = set()
    for rel in relationships:
        rtype = rel.relationship_type.value.upper()
        if rtype in ("CONTAINS", "DEFINES"):
            structural_edges.add((rel.source_id, rel.target_id, rtype))
        elif rtype in ("CALLS", "IMPORTS", "INHERITS"):
            dependency_edges.add((rel.source_id, rel.target_id, rtype))

    sorted_structural = sorted(structural_edges)
    sorted_deps = sorted(dependency_edges)
    structural_children_by_src: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for edge in sorted_structural:
        structural_children_by_src[edge[0]].append(edge)
    incoming_by_dst: dict[tuple[str, str], list[str]] = defaultdict(list)
    outgoing_by_src: dict[tuple[str, str], list[str]] = defaultdict(list)
    for src, dst, rtype in sorted_deps:
        outgoing_by_src[(src, rtype)].append(dst)
        incoming_by_dst[(dst, rtype)].append(src)

    return _ParsedSnapshotGraph(
        project_key=snapshot.project_key,
        packages=packages,
        modules=modules,
        relationships=relationships,
        symbols=symbols,
        references=references,
        call_locations=call_locations,
        import_locations=import_locations,
        inherit_locations=inherit_locations,
        node_records=node_records,
        structural_edges=sorted_structural,
        dependency_edges=sorted_deps,
        structural_children_by_src=dict(structural_children_by_src),
        incoming_by_dst=dict(incoming_by_dst),
        outgoing_by_src=dict(outgoing_by_src),
    )


def _match_module_moves(
    base_mods: dict[str, _ParsedSymbolRecord],
    target_mods: dict[str, _ParsedSymbolRecord],
    base_graph: _ParsedSnapshotGraph,
    target_graph: _ParsedSnapshotGraph,
) -> tuple[dict[str, str], int]:
    """Conservative one-to-one file move matcher.

    Matches identical non-empty module fingerprints uniquely first, then
    matches evolved moved modules via mutual-unique shared symbol fingerprints.
    Ambiguous duplicates remain unmatched (removed + added).
    """
    matched: dict[str, str] = {}
    ambiguous = 0

    def _index_non_trivial(graph: _ParsedSnapshotGraph) -> dict[str, set[str]]:
        by_mod: dict[str, set[str]] = defaultdict(set)
        for sym in graph.symbols.values():
            if sym.kind != "module":
                by_mod[sym.module_id].add(sym.structural_fingerprint)
        return by_mod

    base_fps_by_mod = _index_non_trivial(base_graph)
    target_fps_by_mod = _index_non_trivial(target_graph)

    # Pass 1: exact unique structural fingerprint match (for non-empty modules)
    base_by_fp: dict[str, list[str]] = defaultdict(list)
    target_by_fp: dict[str, list[str]] = defaultdict(list)
    for mod_id, mod in base_mods.items():
        if base_fps_by_mod.get(mod_id):
            base_by_fp[mod.structural_fingerprint].append(mod_id)
    for mod_id, mod in target_mods.items():
        if target_fps_by_mod.get(mod_id):
            target_by_fp[mod.structural_fingerprint].append(mod_id)

    for fp, b_ids in base_by_fp.items():
        t_ids = target_by_fp.get(fp, [])
        if len(b_ids) == 1 and len(t_ids) == 1:
            matched[b_ids[0]] = t_ids[0]
        elif b_ids and t_ids:
            ambiguous += max(len(b_ids), len(t_ids))

    rem_base = {mid: m for mid, m in base_mods.items() if mid not in matched}
    rem_target = {mid: m for mid, m in target_mods.items() if mid not in set(matched.values())}

    # Pass 2: mutual-unique shared symbol fingerprint overlap
    base_sym_fps = {mid: base_fps_by_mod.get(mid, set()) for mid in rem_base}
    target_sym_fps = {mid: target_fps_by_mod.get(mid, set()) for mid in rem_target}

    def best_unique_partner(
        source_id: str,
        source_fps: set[str],
        candidates: dict[str, set[str]],
    ) -> str | None:
        if not source_fps:
            return None
        scored: list[tuple[int, str]] = []
        for cand_id, cand_fps in candidates.items():
            overlap = len(source_fps & cand_fps)
            if overlap > 0:
                scored.append((overlap, cand_id))
        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], item[1]))
        top_score = scored[0][0]
        top_matches = [cid for score, cid in scored if score == top_score]
        if len(top_matches) != 1:
            return None
        return top_matches[0]

    for b_id, b_fps in base_sym_fps.items():
        t_cand = best_unique_partner(b_id, b_fps, target_sym_fps)
        if t_cand is None:
            continue
        reverse = best_unique_partner(t_cand, target_sym_fps[t_cand], base_sym_fps)
        if reverse == b_id:
            matched[b_id] = t_cand

    return matched, ambiguous


def _edge_location(
    graph: _ParsedSnapshotGraph,
    src_id: str,
    dst_id: str,
    rel_type: str,
) -> LocationSpan | None:
    if rel_type == "CALLS":
        return graph.call_locations.get((src_id, dst_id))
    if rel_type == "INHERITS":
        return graph.inherit_locations.get((src_id, dst_id))
    if rel_type == "IMPORTS":
        sym = graph.symbols.get(dst_id)
        if sym is not None:
            mod_qname = (
                sym.qualified_name
                if sym.kind == "module"
                else graph.symbols[sym.module_id].qualified_name
            )
            return graph.import_locations.get((src_id, mod_qname))
    return None


def _to_side_items(
    items: list[ImpactNodeItem], side: SideLabel
) -> list[SideImpactPathItem]:
    return [
        SideImpactPathItem(
            side=side,
            id=item.id,
            name=item.name,
            type=item.type,
            qualified_name=item.qualified_name,
            file_path=item.file_path,
            line_number=item.line_number,
            depth=item.depth,
            relationship_types=list(item.relationship_types),
            path=[e.model_copy() for e in item.path],
            via_owned_symbol=item.via_owned_symbol,
            reason=item.reason,
            confidence=item.confidence,
        )
        for item in items
    ]


def _diff_unresolved_references(
    base_graph: _ParsedSnapshotGraph,
    target_graph: _ParsedSnapshotGraph,
    move_map: dict[str, str],
) -> list[UnresolvedReferenceChangeItem]:
    """Compare unresolved/resolved references with opposite-snapshot evidence."""
    base_syms = base_graph.symbols
    target_syms = target_graph.symbols
    mod_qname_move_map: dict[str, str] = {}
    for b_id, t_id in move_map.items():
        b_sym = base_syms.get(b_id)
        t_sym = target_syms.get(t_id)
        if b_sym is not None and t_sym is not None and b_sym.kind == "module":
            mod_qname_move_map[b_sym.qualified_name] = t_sym.qualified_name

    def norm_binding(binding: str | None, *, from_base: bool) -> str | None:
        if binding is None or not from_base:
            return binding
        if binding.startswith("import:"):
            qname = binding[7:]
            for b_mod_q, t_mod_q in mod_qname_move_map.items():
                if qname == b_mod_q:
                    return f"import:{t_mod_q}"
                if qname.startswith(f"{b_mod_q}."):
                    return f"import:{t_mod_q}{qname[len(b_mod_q):]}"
        elif binding.startswith("self:"):
            qname = binding[5:]
            for b_mod_q, t_mod_q in mod_qname_move_map.items():
                if qname.startswith(f"{b_mod_q}."):
                    return f"self:{t_mod_q}{qname[len(b_mod_q):]}"
        return binding

    def target_matches_import_binding(
        resolved_id: str,
        import_qname: str,
        syms: dict[str, _ParsedSymbolRecord],
        *,
        from_base: bool,
    ) -> bool:
        sym = syms.get(resolved_id)
        if sym is None:
            return False
        sym_qname = sym.qualified_name
        mod_sym = syms.get(sym.module_id)
        mod_qname = mod_sym.qualified_name if mod_sym is not None else ""
        if from_base:
            mapped_id = move_map.get(resolved_id, resolved_id)
            if mapped_id in target_syms:
                sym_qname = target_syms[mapped_id].qualified_name
            else:
                for b_mod_q, t_mod_q in mod_qname_move_map.items():
                    if sym_qname == b_mod_q or sym_qname.startswith(f"{b_mod_q}."):
                        sym_qname = f"{t_mod_q}{sym_qname[len(b_mod_q):]}"
                        break
            mod_qname = mod_qname_move_map.get(mod_qname, mod_qname)
        return (
            sym_qname == import_qname
            or mod_qname == import_qname
            or import_qname.startswith(f"{mod_qname}.")
        )

    def refs_compatible(
        b_ref: _SnapshotReferenceRecord, t_ref: _SnapshotReferenceRecord
    ) -> bool:
        if b_ref.ref_type != t_ref.ref_type or b_ref.reference_name != t_ref.reference_name:
            return False
        b_bind = norm_binding(b_ref.explicit_binding, from_base=True)
        t_bind = norm_binding(t_ref.explicit_binding, from_base=False)
        if b_bind is not None and t_bind is not None:
            return b_bind == t_bind
        if b_bind is not None and b_bind.startswith("import:") and t_ref.resolved_target_id:
            return target_matches_import_binding(
                t_ref.resolved_target_id, b_bind[7:], target_syms, from_base=False
            )
        if t_bind is not None and t_bind.startswith("import:") and b_ref.resolved_target_id:
            return target_matches_import_binding(
                b_ref.resolved_target_id, t_bind[7:], base_syms, from_base=True
            )
        return True

    def pair_compatible(
        b_indices: list[int],
        t_indices: list[int],
        b_list: list[_SnapshotReferenceRecord],
        t_list: list[_SnapshotReferenceRecord],
        b_used: set[int],
        t_used: set[int],
    ) -> list[tuple[int, int]]:
        pairs: list[tuple[int, int]] = []
        for bi in b_indices:
            if bi in b_used:
                continue
            b_line = b_list[bi].line_number
            if b_line is None:
                continue
            for ti in t_indices:
                if ti in t_used:
                    continue
                if t_list[ti].line_number == b_line and refs_compatible(b_list[bi], t_list[ti]):
                    b_used.add(bi)
                    t_used.add(ti)
                    pairs.append((bi, ti))
                    break
        for bi in b_indices:
            if bi in b_used:
                continue
            for ti in t_indices:
                if ti in t_used:
                    continue
                if refs_compatible(b_list[bi], t_list[ti]):
                    b_used.add(bi)
                    t_used.add(ti)
                    pairs.append((bi, ti))
                    break
        return pairs

    def make_removed(b_ref: _SnapshotReferenceRecord) -> UnresolvedReferenceChangeItem:
        return UnresolvedReferenceChangeItem(
            change_type="removed_unresolved",
            ref_type=b_ref.ref_type,
            source_id=b_ref.source_id,
            before_source_id=b_ref.source_id,
            after_source_id=None,
            reference_name=b_ref.reference_name,
            relative_path=b_ref.relative_path,
            before_path=b_ref.relative_path,
            after_path=None,
            line_number=b_ref.line_number,
            before_line_number=b_ref.line_number,
            after_line_number=None,
            side_availability="base",
        )

    def make_added(t_ref: _SnapshotReferenceRecord) -> UnresolvedReferenceChangeItem:
        return UnresolvedReferenceChangeItem(
            change_type="added_unresolved",
            ref_type=t_ref.ref_type,
            source_id=t_ref.source_id,
            before_source_id=None,
            after_source_id=t_ref.source_id,
            reference_name=t_ref.reference_name,
            relative_path=t_ref.relative_path,
            before_path=None,
            after_path=t_ref.relative_path,
            line_number=t_ref.line_number,
            before_line_number=None,
            after_line_number=t_ref.line_number,
            side_availability="target",
        )

    def make_transition(
        change_type: Literal["newly_resolved", "became_unresolved"],
        b_ref: _SnapshotReferenceRecord,
        t_ref: _SnapshotReferenceRecord,
    ) -> UnresolvedReferenceChangeItem:
        return UnresolvedReferenceChangeItem(
            change_type=change_type,
            ref_type=t_ref.ref_type,
            source_id=t_ref.source_id,
            before_source_id=b_ref.source_id,
            after_source_id=t_ref.source_id,
            reference_name=t_ref.reference_name,
            relative_path=t_ref.relative_path,
            before_path=b_ref.relative_path,
            after_path=t_ref.relative_path,
            line_number=t_ref.line_number,
            before_line_number=b_ref.line_number,
            after_line_number=t_ref.line_number,
            side_availability="both",
        )

    base_refs_by_group: dict[tuple[str, str, str], list[_SnapshotReferenceRecord]] = defaultdict(list)
    target_refs_by_group: dict[tuple[str, str, str], list[_SnapshotReferenceRecord]] = defaultdict(list)
    unresolved_changes: list[UnresolvedReferenceChangeItem] = []
    mapped_target_scopes = set(move_map.values())

    for b_ref in base_graph.references:
        norm_src = move_map.get(b_ref.source_id, b_ref.source_id)
        if norm_src not in target_syms:
            if not b_ref.resolved_target_id:
                unresolved_changes.append(make_removed(b_ref))
            continue
        base_refs_by_group[(b_ref.ref_type, norm_src, b_ref.reference_name)].append(b_ref)

    for t_ref in target_graph.references:
        if t_ref.source_id not in base_syms and t_ref.source_id not in mapped_target_scopes:
            if not t_ref.resolved_target_id:
                unresolved_changes.append(make_added(t_ref))
            continue
        target_refs_by_group[(t_ref.ref_type, t_ref.source_id, t_ref.reference_name)].append(t_ref)

    for group_key in sorted(set(base_refs_by_group) | set(target_refs_by_group)):
        b_list = sorted(
            base_refs_by_group.get(group_key, []),
            key=lambda r: (r.line_number or 0, r.explicit_binding or ""),
        )
        t_list = sorted(
            target_refs_by_group.get(group_key, []),
            key=lambda r: (r.line_number or 0, r.explicit_binding or ""),
        )
        b_unres_idx = [i for i, r in enumerate(b_list) if not r.resolved_target_id]
        b_res_idx = [i for i, r in enumerate(b_list) if r.resolved_target_id]
        t_unres_idx = [i for i, r in enumerate(t_list) if not r.resolved_target_id]
        t_res_idx = [i for i, r in enumerate(t_list) if r.resolved_target_id]

        b_used: set[int] = set()
        t_used: set[int] = set()

        pair_compatible(b_unres_idx, t_unres_idx, b_list, t_list, b_used, t_used)
        pair_compatible(b_res_idx, t_res_idx, b_list, t_list, b_used, t_used)

        for bi, ti in pair_compatible(b_unres_idx, t_res_idx, b_list, t_list, b_used, t_used):
            unresolved_changes.append(make_transition("newly_resolved", b_list[bi], t_list[ti]))
        for bi, ti in pair_compatible(b_res_idx, t_unres_idx, b_list, t_list, b_used, t_used):
            unresolved_changes.append(make_transition("became_unresolved", b_list[bi], t_list[ti]))

        for bi in b_unres_idx:
            if bi not in b_used:
                unresolved_changes.append(make_removed(b_list[bi]))
        for ti in t_unres_idx:
            if ti not in t_used:
                unresolved_changes.append(make_added(t_list[ti]))

    unresolved_changes.sort(
        key=lambda u: (
            u.change_type,
            u.ref_type,
            u.source_id,
            u.reference_name,
            u.line_number or 0,
            u.before_line_number or 0,
        )
    )
    return unresolved_changes


async def compare_snapshots(
    base_snapshot: SnapshotData,
    target_snapshot: SnapshotData,
    *,
    mode: ComparisonMode,
    live_revision: int,
    max_depth: int = DEFAULT_IMPACT_DEPTH,
    relationships: str | None = None,
) -> ComparisonGraphResult:
    """Compare two immutable snapshots canonically and evaluate side-labeled impact."""
    result, _base_locs, _target_locs = await compare_snapshots_with_locations(
        base_snapshot,
        target_snapshot,
        mode=mode,
        live_revision=live_revision,
        max_depth=max_depth,
        relationships=relationships,
    )
    return result


async def compare_snapshots_with_locations(
    base_snapshot: SnapshotData,
    target_snapshot: SnapshotData,
    *,
    mode: ComparisonMode,
    live_revision: int,
    max_depth: int = DEFAULT_IMPACT_DEPTH,
    relationships: str | None = None,
) -> tuple[
    ComparisonGraphResult,
    dict[str, SnapshotSymbolLocation],
    dict[str, SnapshotSymbolLocation],
]:
    """Compare two snapshots and also return per-side symbol locations for source reads."""
    if max_depth < 1 or max_depth > MAX_DEPTH:
        raise GitCompareError(
            422,
            "invalid_parameters",
            f"max_depth must be between 1 and {MAX_DEPTH}",
        )

    unchanged_paths = frozenset(
        rel
        for rel in base_snapshot.files.keys() & target_snapshot.files.keys()
        if base_snapshot.files[rel].content_hash == target_snapshot.files[rel].content_hash
    )
    base_graph, target_graph = await asyncio.gather(
        asyncio.to_thread(
            _parse_snapshot_sync,
            base_snapshot,
            skip_fingerprint_paths=unchanged_paths,
        ),
        asyncio.to_thread(
            _parse_snapshot_sync,
            target_snapshot,
            skip_fingerprint_paths=unchanged_paths,
        ),
    )
    return await asyncio.to_thread(
        _compare_parsed_graphs_sync,
        base_graph,
        target_graph,
        base_snapshot=base_snapshot,
        target_snapshot=target_snapshot,
        mode=mode,
        live_revision=live_revision,
        max_depth=max_depth,
        relationships=relationships,
    )


def _compare_parsed_graphs_sync(
    base_graph: _ParsedSnapshotGraph,
    target_graph: _ParsedSnapshotGraph,
    *,
    base_snapshot: SnapshotData,
    target_snapshot: SnapshotData,
    mode: ComparisonMode,
    live_revision: int,
    max_depth: int,
    relationships: str | None,
) -> tuple[
    ComparisonGraphResult,
    dict[str, SnapshotSymbolLocation],
    dict[str, SnapshotSymbolLocation],
]:
    """Compare two parsed snapshots and run bounded impact off the event loop."""

    base_syms = base_graph.symbols
    target_syms = target_graph.symbols
    common_ids = sorted(set(base_syms) & set(target_syms))

    symbol_changes: list[SymbolChangeItem] = []
    matched_base: set[str] = set(common_ids)
    matched_target: set[str] = set(common_ids)
    move_map: dict[str, str] = {}
    structurally_changed_ids: set[str] = set()

    # 1. Exact canonical ID matches
    for sid in common_ids:
        b = base_syms[sid]
        t = target_syms[sid]
        if b.structural_fingerprint != t.structural_fingerprint:
            structurally_changed_ids.add(sid)
            symbol_changes.append(
                SymbolChangeItem(
                    change_type="modified",
                    kind=t.kind,
                    id=t.id,
                    before_id=b.id,
                    after_id=t.id,
                    name=t.name,
                    before_name=b.name,
                    after_name=t.name,
                    qualified_name=t.qualified_name,
                    before_path=b.relative_path,
                    after_path=t.relative_path,
                    before_location=b.location,
                    after_location=t.location,
                    content_changed=True,
                    path_changed=False,
                    side_availability="both",
                )
            )
        elif b.location != t.location:
            symbol_changes.append(
                SymbolChangeItem(
                    change_type="location_changed",
                    kind=t.kind,
                    id=t.id,
                    before_id=b.id,
                    after_id=t.id,
                    name=t.name,
                    before_name=b.name,
                    after_name=t.name,
                    qualified_name=t.qualified_name,
                    before_path=b.relative_path,
                    after_path=t.relative_path,
                    before_location=b.location,
                    after_location=t.location,
                    content_changed=False,
                    path_changed=False,
                    match_evidence="Line shift only (structural fingerprint unchanged)",
                    side_availability="both",
                )
            )

    # 2. Conservative 1-to-1 file move matching on unmatched modules
    unmatched_base_mods = {
        sid: sym
        for sid, sym in base_syms.items()
        if sym.kind == "module" and sid not in matched_base
    }
    unmatched_target_mods = {
        sid: sym
        for sid, sym in target_syms.items()
        if sym.kind == "module" and sid not in matched_target
    }
    mod_moves, ambig_mods = _match_module_moves(
        unmatched_base_mods, unmatched_target_mods, base_graph, target_graph
    )

    for b_mod_id, t_mod_id in sorted(mod_moves.items()):
        b_mod = base_syms[b_mod_id]
        t_mod = target_syms[t_mod_id]
        matched_base.add(b_mod_id)
        matched_target.add(t_mod_id)
        move_map[b_mod_id] = t_mod_id
        mod_content_changed = b_mod.structural_fingerprint != t_mod.structural_fingerprint
        if mod_content_changed:
            structurally_changed_ids.add(t_mod_id)
        symbol_changes.append(
            SymbolChangeItem(
                change_type="modified" if mod_content_changed else "moved",
                kind="module",
                id=t_mod.id,
                before_id=b_mod.id,
                after_id=t_mod.id,
                name=t_mod.name,
                before_name=b_mod.name,
                after_name=t_mod.name,
                qualified_name=t_mod.qualified_name,
                before_path=b_mod.relative_path,
                after_path=t_mod.relative_path,
                before_location=b_mod.location,
                after_location=t_mod.location,
                content_changed=mod_content_changed,
                path_changed=True,
                match_evidence=f"File moved {b_mod.relative_path} -> {t_mod.relative_path}",
                side_availability="both",
            )
        )

        # Match contained symbols sharing the same relative scope_path inside moved modules
        b_children = {
            (sym.kind, sym.scope_path): sym
            for sym in base_syms.values()
            if sym.module_id == b_mod_id and sym.kind != "module"
        }
        t_children = {
            (sym.kind, sym.scope_path): sym
            for sym in target_syms.values()
            if sym.module_id == t_mod_id and sym.kind != "module"
        }
        for child_key in sorted(set(b_children) & set(t_children)):
            b_sym = b_children[child_key]
            t_sym = t_children[child_key]
            matched_base.add(b_sym.id)
            matched_target.add(t_sym.id)
            move_map[b_sym.id] = t_sym.id
            sym_changed = b_sym.structural_fingerprint != t_sym.structural_fingerprint
            if sym_changed:
                structurally_changed_ids.add(t_sym.id)
            symbol_changes.append(
                SymbolChangeItem(
                    change_type="modified" if sym_changed else "moved",
                    kind=t_sym.kind,
                    id=t_sym.id,
                    before_id=b_sym.id,
                    after_id=t_sym.id,
                    name=t_sym.name,
                    before_name=b_sym.name,
                    after_name=t_sym.name,
                    qualified_name=t_sym.qualified_name,
                    before_path=b_sym.relative_path,
                    after_path=t_sym.relative_path,
                    before_location=b_sym.location,
                    after_location=t_sym.location,
                    content_changed=sym_changed,
                    path_changed=True,
                    match_evidence=(
                        f"Moved with module {b_sym.relative_path} -> {t_sym.relative_path}"
                    ),
                    side_availability="both",
                )
            )

    # 3. Conservative within-scope symbol rename matching (same module/container & kind)
    ambig_syms = 0
    b_unmatched_by_scope: dict[tuple[str, SymbolKind, tuple[str, ...]], list[_ParsedSymbolRecord]] = defaultdict(list)
    t_unmatched_by_scope: dict[tuple[str, SymbolKind, tuple[str, ...]], list[_ParsedSymbolRecord]] = defaultdict(list)

    for sid, sym in base_syms.items():
        if sid in matched_base or sym.kind == "module":
            continue
        norm_mod = move_map.get(sym.module_id, sym.module_id)
        b_unmatched_by_scope[(norm_mod, sym.kind, sym.container_scope)].append(sym)

    for sid, sym in target_syms.items():
        if sid in matched_target or sym.kind == "module":
            continue
        t_unmatched_by_scope[(sym.module_id, sym.kind, sym.container_scope)].append(sym)

    for scope_key in sorted(set(b_unmatched_by_scope) & set(t_unmatched_by_scope)):
        b_list = b_unmatched_by_scope[scope_key]
        t_list = t_unmatched_by_scope[scope_key]
        b_by_rfp: dict[str, list[_ParsedSymbolRecord]] = defaultdict(list)
        t_by_rfp: dict[str, list[_ParsedSymbolRecord]] = defaultdict(list)
        for sym in b_list:
            b_by_rfp[sym.rename_fingerprint].append(sym)
        for sym in t_list:
            t_by_rfp[sym.rename_fingerprint].append(sym)
        for rfp, b_cands in b_by_rfp.items():
            t_cands = t_by_rfp.get(rfp, [])
            if len(b_cands) == 1 and len(t_cands) == 1:
                b_sym = b_cands[0]
                t_sym = t_cands[0]
                matched_base.add(b_sym.id)
                matched_target.add(t_sym.id)
                move_map[b_sym.id] = t_sym.id
                symbol_changes.append(
                    SymbolChangeItem(
                        change_type="renamed",
                        kind=t_sym.kind,
                        id=t_sym.id,
                        before_id=b_sym.id,
                        after_id=t_sym.id,
                        name=t_sym.name,
                        before_name=b_sym.name,
                        after_name=t_sym.name,
                        qualified_name=t_sym.qualified_name,
                        before_path=b_sym.relative_path,
                        after_path=t_sym.relative_path,
                        before_location=b_sym.location,
                        after_location=t_sym.location,
                        content_changed=False,
                        path_changed=(b_sym.relative_path != t_sym.relative_path),
                        match_evidence=(
                            f"Unique structural match in same scope: {b_sym.name} -> {t_sym.name}"
                        ),
                        side_availability="both",
                    )
                )
            elif b_cands and t_cands:
                ambig_syms += max(len(b_cands), len(t_cands))

    # 4. Remaining unmatched symbols -> removed / added
    for sid in sorted(set(base_syms) - matched_base):
        b = base_syms[sid]
        symbol_changes.append(
            SymbolChangeItem(
                change_type="removed",
                kind=b.kind,
                id=b.id,
                before_id=b.id,
                after_id=None,
                name=b.name,
                before_name=b.name,
                after_name=None,
                qualified_name=b.qualified_name,
                before_path=b.relative_path,
                after_path=None,
                before_location=b.location,
                after_location=None,
                content_changed=True,
                path_changed=False,
                side_availability="base",
            )
        )
    for sid in sorted(set(target_syms) - matched_target):
        t = target_syms[sid]
        symbol_changes.append(
            SymbolChangeItem(
                change_type="added",
                kind=t.kind,
                id=t.id,
                before_id=None,
                after_id=t.id,
                name=t.name,
                before_name=None,
                after_name=t.name,
                qualified_name=t.qualified_name,
                before_path=None,
                after_path=t.relative_path,
                before_location=None,
                after_location=t.location,
                content_changed=True,
                path_changed=False,
                side_availability="target",
            )
        )

    symbol_changes.sort(key=lambda item: (item.change_type, item.id))

    # 5. Diff directed CALLS, IMPORTS, INHERITS (normalizing confirmed moves)
    base_edges_norm: dict[tuple[str, str, str], tuple[Relationship, LocationSpan | None]] = {}
    for rel in base_graph.relationships:
        rtype = rel.relationship_type.value.upper()
        if rtype not in ("CALLS", "IMPORTS", "INHERITS"):
            continue
        norm_src = move_map.get(rel.source_id, rel.source_id)
        norm_dst = move_map.get(rel.target_id, rel.target_id)
        loc = _edge_location(base_graph, rel.source_id, rel.target_id, rtype)
        base_edges_norm[(norm_src, norm_dst, rtype)] = (rel, loc)

    target_edges: dict[tuple[str, str, str], tuple[Relationship, LocationSpan | None]] = {}
    for rel in target_graph.relationships:
        rtype = rel.relationship_type.value.upper()
        if rtype not in ("CALLS", "IMPORTS", "INHERITS"):
            continue
        loc = _edge_location(target_graph, rel.source_id, rel.target_id, rtype)
        target_edges[(rel.source_id, rel.target_id, rtype)] = (rel, loc)

    relationship_changes: list[RelationshipChangeItem] = []
    all_edge_keys = sorted(set(base_edges_norm) | set(target_edges))
    for edge_key in all_edge_keys:
        norm_src, norm_dst, rtype = edge_key
        b_entry = base_edges_norm.get(edge_key)
        t_entry = target_edges.get(edge_key)
        typed_rel: Literal["CALLS", "IMPORTS", "INHERITS"] = (
            "CALLS" if rtype == "CALLS" else "IMPORTS" if rtype == "IMPORTS" else "INHERITS"
        )
        if b_entry is not None and t_entry is None:
            b_rel, b_loc = b_entry
            src_unchanged = (
                norm_src in target_syms and norm_src not in structurally_changed_ids
            )
            relationship_changes.append(
                RelationshipChangeItem(
                    change_type="removed",
                    relationship_type=typed_rel,
                    source_id=norm_src,
                    target_id=norm_dst,
                    before_source_id=b_rel.source_id,
                    before_target_id=b_rel.target_id,
                    before_properties=dict(b_rel.properties),
                    before_location=b_loc,
                    unchanged_caller_resolution_changed=src_unchanged,
                    side_availability="base",
                )
            )
        elif b_entry is None and t_entry is not None:
            t_rel, t_loc = t_entry
            src_unchanged = (
                norm_src in base_syms and norm_src not in structurally_changed_ids
            )
            relationship_changes.append(
                RelationshipChangeItem(
                    change_type="added",
                    relationship_type=typed_rel,
                    source_id=t_rel.source_id,
                    target_id=t_rel.target_id,
                    after_source_id=t_rel.source_id,
                    after_target_id=t_rel.target_id,
                    after_properties=dict(t_rel.properties),
                    after_location=t_loc,
                    unchanged_caller_resolution_changed=src_unchanged,
                    side_availability="target",
                )
            )
        elif b_entry is not None and t_entry is not None:
            b_rel, b_loc = b_entry
            t_rel, t_loc = t_entry
            if b_rel.properties != t_rel.properties:
                relationship_changes.append(
                    RelationshipChangeItem(
                        change_type="modified",
                        relationship_type=typed_rel,
                        source_id=t_rel.source_id,
                        target_id=t_rel.target_id,
                        before_source_id=b_rel.source_id,
                        before_target_id=b_rel.target_id,
                        after_source_id=t_rel.source_id,
                        after_target_id=t_rel.target_id,
                        before_properties=dict(b_rel.properties),
                        after_properties=dict(t_rel.properties),
                        before_location=b_loc,
                        after_location=t_loc,
                        side_availability="both",
                    )
                )

    relationship_changes.sort(
        key=lambda e: (e.change_type, e.relationship_type, e.source_id, e.target_id)
    )

    # 6. Track unresolved reference transitions with opposite-snapshot evidence
    unresolved_changes = _diff_unresolved_references(base_graph, target_graph, move_map)

    # 7. Side-labeled reverse impact analysis using Phase 5 ImpactAnalysisService
    impact_svc = ImpactAnalysisService()
    base_client = _SnapshotGraphClient(base_graph)
    target_client = _SnapshotGraphClient(target_graph)

    impact_subjects: list[tuple[str, str, SideLabel]] = []
    seen_subjects: set[tuple[str, SideLabel]] = set()

    def queue_impact(node_id: str, reason_kind: str, side: SideLabel) -> None:
        if (node_id, side) in seen_subjects:
            return
        seen_subjects.add((node_id, side))
        impact_subjects.append((node_id, reason_kind, side))

    for sym_item in symbol_changes:
        if sym_item.kind == "module":
            continue
        if sym_item.change_type == "removed" and sym_item.before_id:
            queue_impact(sym_item.before_id, "removed", "base")
        elif sym_item.change_type == "added" and sym_item.after_id:
            queue_impact(sym_item.after_id, "added", "target")
        elif sym_item.change_type in ("modified", "renamed"):
            if sym_item.before_id:
                queue_impact(sym_item.before_id, sym_item.change_type, "base")
            if sym_item.after_id:
                queue_impact(sym_item.after_id, sym_item.change_type, "target")

    # Include relationship endpoints when a relationship changed without symbol body edit
    for rel_item in relationship_changes:
        if rel_item.change_type in ("removed", "modified") and rel_item.before_target_id:
            if rel_item.before_target_id in base_syms and base_syms[rel_item.before_target_id].kind != "module":
                queue_impact(rel_item.before_target_id, "edge_removed", "base")
            if rel_item.before_source_id and rel_item.before_source_id in base_syms and base_syms[rel_item.before_source_id].kind != "module":
                queue_impact(rel_item.before_source_id, "edge_removed", "base")
        if rel_item.change_type in ("added", "modified") and rel_item.after_target_id:
            if rel_item.after_target_id in target_syms and target_syms[rel_item.after_target_id].kind != "module":
                queue_impact(rel_item.after_target_id, "edge_added", "target")
            if rel_item.after_source_id and rel_item.after_source_id in target_syms and target_syms[rel_item.after_source_id].kind != "module":
                queue_impact(rel_item.after_source_id, "edge_added", "target")

    impact_results: list[SymbolImpactSideEvaluation] = []
    any_truncated = False
    base_partial = False
    target_partial = False
    base_impacted_ids: set[str] = set()
    target_impacted_ids: set[str] = set()
    base_test_ids: set[str] = set()
    target_test_ids: set[str] = set()
    effective_rels: list[str] = []

    async def _run_impact_evaluations() -> list[tuple[str, str, SideLabel, FullImpactResult]]:
        evaluations: list[tuple[str, str, SideLabel, FullImpactResult]] = []
        for subject_id, reason_kind, side in sorted(impact_subjects, key=lambda x: (x[2], x[0])):
            snap_client = base_client if side == "base" else target_client
            full_res = await impact_svc.analyze_impact_full(
                snap_client,  # type: ignore[arg-type]
                subject_id,
                max_depth=max_depth,
                relationships=relationships,
                project=base_snapshot.project_key,
            )
            evaluations.append((subject_id, reason_kind, side, full_res))
        return evaluations

    for subject_id, reason_kind, side, full_res in asyncio.run(_run_impact_evaluations()):
        effective_rels = list(full_res.relationships)
        if full_res.truncated:
            any_truncated = True
            if side == "base":
                base_partial = True
            else:
                target_partial = True
        inc = _to_side_items(full_res.incoming, side)
        out = _to_side_items(full_res.outgoing, side)
        tests = _to_side_items(full_res.affected_tests, side)
        if side == "base":
            base_impacted_ids.update(item.id for item in inc)
            base_test_ids.update(item.id for item in tests)
        else:
            target_impacted_ids.update(item.id for item in inc)
            target_test_ids.update(item.id for item in tests)

        impact_results.append(
            SymbolImpactSideEvaluation(
                subject_id=subject_id,
                change_type=reason_kind,
                side=side,
                total_incoming=len(inc),
                total_outgoing=len(out),
                total_affected_tests=len(tests),
                has_more_incoming=False,
                has_more_outgoing=False,
                has_more_affected_tests=False,
                truncated=full_res.truncated,
                partial=full_res.truncated,
                incoming=inc,
                outgoing=out,
                affected_tests=tests,
            )
        )

    if not effective_rels:
        from graph_db.impact_service import parse_relationship_filter

        effective_rels = parse_relationship_filter(relationships)

    summary = ComparisonSummary(
        symbols_added=sum(1 for c in symbol_changes if c.change_type == "added"),
        symbols_removed=sum(1 for c in symbol_changes if c.change_type == "removed"),
        symbols_modified=sum(1 for c in symbol_changes if c.change_type == "modified"),
        symbols_moved=sum(1 for c in symbol_changes if c.change_type == "moved"),
        symbols_renamed=sum(1 for c in symbol_changes if c.change_type == "renamed"),
        symbols_location_changed=sum(
            1 for c in symbol_changes if c.change_type == "location_changed"
        ),
        edges_added=sum(1 for r in relationship_changes if r.change_type == "added"),
        edges_removed=sum(1 for r in relationship_changes if r.change_type == "removed"),
        edges_modified=sum(1 for r in relationship_changes if r.change_type == "modified"),
        unresolved_became_unresolved=sum(
            1 for u in unresolved_changes if u.change_type == "became_unresolved"
        ),
        unresolved_newly_resolved=sum(
            1 for u in unresolved_changes if u.change_type == "newly_resolved"
        ),
        unresolved_added_unresolved=sum(
            1 for u in unresolved_changes if u.change_type == "added_unresolved"
        ),
        unresolved_removed_unresolved=sum(
            1 for u in unresolved_changes if u.change_type == "removed_unresolved"
        ),
        rename_ambiguous_count=ambig_mods + ambig_syms,
        impacted_base_count=len(base_impacted_ids),
        impacted_target_count=len(target_impacted_ids),
        affected_tests_base_count=len(base_test_ids),
        affected_tests_target_count=len(target_test_ids),
        impact_partial_base=base_partial,
        impact_partial_target=target_partial,
        partial=any_truncated,
    )

    result = ComparisonGraphResult(
        project=base_snapshot.project_key,
        mode=mode,
        live_revision=live_revision,
        base=base_snapshot.endpoint,
        target=target_snapshot.endpoint,
        max_depth=max_depth,
        relationships=effective_rels,
        summary=summary,
        symbol_changes=symbol_changes,
        relationship_changes=relationship_changes,
        unresolved_changes=unresolved_changes,
        impact_results=impact_results,
        truncated=any_truncated,
        partial=any_truncated,
    )
    base_locs = {
        sid: SnapshotSymbolLocation(relative_path=sym.relative_path, location=sym.location)
        for sid, sym in base_syms.items()
    }
    target_locs = {
        sid: SnapshotSymbolLocation(relative_path=sym.relative_path, location=sym.location)
        for sid, sym in target_syms.items()
    }
    return result, base_locs, target_locs
