"""
Bounded, project-scoped change impact analysis service.

Runs deterministic breadth-first reachability over confirmed dependency
edges (``CALLS``, ``IMPORTS``, ``INHERITS``). Each attempt reads the
project revision before any graph lookup and again after the last lookup.
A mismatch discards the attempt. A bounded number of fresh transactions
is tried; sustained writes produce an explicit retryable error instead of
a result labeled with a revision it did not fully observe.

All results represent static reachability over confirmed graph edges --
never definite runtime breakage. Unresolved dynamic calls, reflection,
and runtime-only dispatch are excluded.

Requires Python 3.11+.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field

from graph_db.neo4j_client import Neo4jClient, StaleReadError

ALLOWED_RELATIONSHIPS: frozenset[str] = frozenset({"CALLS", "IMPORTS", "INHERITS"})
DEFAULT_RELATIONSHIPS: tuple[str, ...] = ("CALLS", "IMPORTS", "INHERITS")

DEFAULT_IMPACT_DEPTH = 3
DEFAULT_CALL_DEPTH = 1
DEFAULT_PATH_DEPTH = 10
MAX_DEPTH = 10

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
MAX_TRAVERSAL_NODES = 2000
MAX_STEP_EDGES = 5000
MAX_OWNERSHIP_DEPTH = 6
MAX_CONSISTENCY_ATTEMPTS = 5

_ResultT = TypeVar("_ResultT")

IMPACT_DISCLAIMER = (
    "Static reachability over confirmed CALLS, IMPORTS, and INHERITS edges; "
    "indicates code that could be affected and never predicts definite runtime "
    "breakage."
)

ANALYSIS_LIMITATIONS: list[str] = [
    "Unresolved dynamic calls (getattr, reflection, monkey-patching, dynamic dispatch) are not included.",
    "Inherited self.method() calls resolve only against the defining class, not the MRO.",
    "Affected-test identification is a naming heuristic over test file paths and symbol names.",
    "Wildcard imports emit module-level IMPORTS edges only.",
]

TEST_HEURISTIC_RULE = (
    "Matches Python test modules (test_*.py, *_test.py), Test* classes, and "
    "test_* functions/methods located in test files or tests/ directories."
)


class ImpactNotFoundError(Exception):
    """Raised when a requested start or target node does not exist."""


class ImpactValidationError(Exception):
    """Raised when query parameters or project membership checks fail."""


class ImpactRetryableError(Exception):
    """Every attempt saw a newer project commit before the read finished."""

    def __init__(self, project_key: str, attempts: int) -> None:
        self.project_key = project_key
        self.attempts = attempts
        super().__init__(
            f"Project '{project_key}' changed during each of {attempts} "
            "impact reads; retry the request"
        )


class ImpactEdge(BaseModel):
    """Stored Neo4j edge and the direction a returned path walks it.

    ``source_id`` and ``target_id`` always match the relationship stored in
    the graph. ``traversal`` is ``forward`` when the path walks source to
    target and ``reverse`` when it walks target to source. Ownership edges
    stay stored as container to symbol; a caller path walks them in reverse
    so the owned symbol appears once and the container is still visible.
    """

    source_id: str
    target_id: str
    relationship_type: str
    traversal: Literal["forward", "reverse"] = "forward"


class ImpactTargetNode(BaseModel):
    """Metadata for a node participating in an impact query."""

    id: str
    name: str
    type: str
    qualified_name: str | None = None
    file_path: str | None = None
    line_number: int | None = None


class ImpactNodeItem(BaseModel):
    """One statically reachable node with minimum depth and edge evidence."""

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


class ImpactModuleSummary(BaseModel):
    """Module impacted directly or through one of its contained symbols."""

    id: str
    name: str
    file_path: str
    min_depth: int
    impacted_count: int
    relationship_types: list[str]
    reason: str


class ImpactSummary(BaseModel):
    """Aggregate counts for an impact analysis response."""

    direct_incoming: int = 0
    indirect_incoming: int = 0
    outgoing: int = 0
    affected_modules: int = 0
    affected_tests: int = 0


@dataclass(slots=True)
class FullImpactResult:
    """Unpaged bounded traversal result before presentation slicing."""

    node: ImpactTargetNode
    project: str
    revision: int
    max_depth: int
    relationships: list[str]
    incoming: list[ImpactNodeItem]
    outgoing: list[ImpactNodeItem]
    affected_modules: list[ImpactModuleSummary]
    affected_tests: list[ImpactNodeItem]
    truncated: bool
    summary: ImpactSummary


class ImpactAnalysisResponse(BaseModel):
    """Response model for GET /graph/impact/{node_id}."""

    node: ImpactTargetNode
    project: str
    revision: int
    max_depth: int
    relationships: list[str]
    semantics: str = "static_reachability"
    disclaimer: str = IMPACT_DISCLAIMER
    incoming: list[ImpactNodeItem] = Field(default_factory=list)
    outgoing: list[ImpactNodeItem] = Field(default_factory=list)
    affected_modules: list[ImpactModuleSummary] = Field(default_factory=list)
    affected_tests: list[ImpactNodeItem] = Field(default_factory=list)
    total_incoming: int = 0
    total_outgoing: int = 0
    has_more_incoming: bool = False
    has_more_outgoing: bool = False
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    truncated: bool = False
    summary: ImpactSummary = Field(default_factory=ImpactSummary)
    limitations: list[str] = Field(default_factory=lambda: list(ANALYSIS_LIMITATIONS))


class CallersResponse(BaseModel):
    """Response model for GET /graph/callers/{node_id}."""

    node: ImpactTargetNode
    project: str
    revision: int
    max_depth: int
    relationships: list[str] = Field(default_factory=lambda: ["CALLS"])
    semantics: str = "static_reachability"
    disclaimer: str = IMPACT_DISCLAIMER
    callers: list[ImpactNodeItem] = Field(default_factory=list)
    total: int = 0
    has_more: bool = False
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    truncated: bool = False


class CalleesResponse(BaseModel):
    """Response model for GET /graph/callees/{node_id}."""

    node: ImpactTargetNode
    project: str
    revision: int
    max_depth: int
    relationships: list[str] = Field(default_factory=lambda: ["CALLS"])
    semantics: str = "static_reachability"
    disclaimer: str = IMPACT_DISCLAIMER
    callees: list[ImpactNodeItem] = Field(default_factory=list)
    total: int = 0
    has_more: bool = False
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    truncated: bool = False


class DependencyPathResponse(BaseModel):
    """Response model for GET /graph/dependency-path."""

    from_node: ImpactTargetNode
    to_node: ImpactTargetNode
    project: str
    revision: int
    max_depth: int
    relationships: list[str]
    semantics: str = "static_reachability"
    disclaimer: str = IMPACT_DISCLAIMER
    found: bool
    depth: int | None = None
    path: list[ImpactEdge] = Field(default_factory=list)
    nodes: list[ImpactTargetNode] = Field(default_factory=list)
    truncated: bool = False


class AffectedTestsResponse(BaseModel):
    """Response model for GET /graph/affected-tests/{node_id}."""

    node: ImpactTargetNode
    project: str
    revision: int
    max_depth: int
    relationships: list[str]
    semantics: str = "static_reachability"
    detection_method: str = "naming_heuristic"
    heuristic_rule: str = TEST_HEURISTIC_RULE
    disclaimer: str = IMPACT_DISCLAIMER
    tests: list[ImpactNodeItem] = Field(default_factory=list)
    total: int = 0
    has_more: bool = False
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    truncated: bool = False


def parse_relationship_filter(raw: str | None) -> list[str]:
    """Validate and normalize a comma-separated relationship filter."""
    if raw is None:
        return list(DEFAULT_RELATIONSHIPS)
    stripped = raw.strip()
    if not stripped:
        raise ImpactValidationError(
            "Relationship filter must not be empty; allowed values: CALLS, IMPORTS, INHERITS"
        )
    tokens = [part.strip().upper() for part in stripped.split(",")]
    if any(not token for token in tokens):
        raise ImpactValidationError(
            "Malformed relationship filter; expected comma-separated CALLS, IMPORTS, INHERITS"
        )
    invalid = sorted({token for token in tokens if token not in ALLOWED_RELATIONSHIPS})
    if invalid:
        raise ImpactValidationError(
            f"Unsupported relationship type(s): {', '.join(invalid)}. "
            "Allowed values: CALLS, IMPORTS, INHERITS"
        )
    return sorted(set(tokens))


def extract_project_key(node_id: str) -> str:
    """Extract the canonical project key prefix from a node ID."""
    if "::" not in node_id:
        raise ImpactValidationError(
            f"Node '{node_id}' is not a project-scoped code element"
        )
    return node_id.split("::", 1)[0]


def _labels_to_type(labels: list[str] | None) -> str:
    label_set = set(labels or [])
    for candidate in ("Project", "Package", "Module", "Class", "Function", "Variable"):
        if candidate in label_set:
            return candidate.lower()
    return "unknown"


def _file_path_from_id(node_id: str, node_type: str) -> str | None:
    if node_type == "project":
        return None
    parts = node_id.split("::", 2)
    if len(parts) < 2 or not parts[1]:
        return None
    return parts[1]


def _record_to_target(record: dict[str, Any]) -> ImpactTargetNode:
    node_id = str(record["id"])
    node_type = _labels_to_type(record.get("labels"))
    line_num = record.get("line_number")
    return ImpactTargetNode(
        id=node_id,
        name=str(record.get("name") or ""),
        type=node_type,
        qualified_name=record.get("qualified_name"),
        file_path=_file_path_from_id(node_id, node_type),
        line_number=int(line_num) if isinstance(line_num, int) else None,
    )


def is_potential_test_node(
    node_id: str,
    name: str,
    node_type: str,
    file_path: str | None = None,
) -> bool:
    """Heuristic check for Python test modules, classes, and functions."""
    rel = file_path or _file_path_from_id(node_id, node_type) or ""
    parts = PurePosixPath(rel).parts if rel else ()
    filename = parts[-1] if parts else ""
    in_tests_dir = any(part in ("tests", "test") for part in parts[:-1])
    is_test_file = filename.startswith("test_") or filename.endswith("_test.py")

    if node_type == "module":
        return is_test_file
    if node_type == "function":
        return name.startswith("test_") and (is_test_file or in_tests_dir)
    if node_type == "class":
        return name.startswith("Test") and (is_test_file or in_tests_dir)
    return False


@dataclass(slots=True)
class _FrontierState:
    dep_edges: tuple[ImpactEdge, ...]
    ownership_edges: tuple[ImpactEdge, ...]
    via_owned_symbol: str | None


@dataclass(slots=True)
class _Candidate:
    record: dict[str, Any]
    dep_edges: tuple[ImpactEdge, ...]
    ownership_edges: tuple[ImpactEdge, ...]
    via_owned_symbol: str | None
    tie_key: tuple[Any, ...]


def _edge_tuple(edges: tuple[ImpactEdge, ...]) -> tuple[tuple[str, str, str], ...]:
    return tuple((e.source_id, e.target_id, e.relationship_type) for e in edges)


def _ownership_walk(edges: tuple[ImpactEdge, ...], *, reverse: bool) -> list[ImpactEdge]:
    """Return ownership edges in walk order without swapping their endpoints."""
    if not reverse:
        return list(edges)
    return [edge.model_copy(update={"traversal": "reverse"}) for edge in reversed(edges)]


def _format_reason(
    direction: str,
    target_name: str,
    rel_types: list[str],
    depth: int,
    via_owned_symbol: str | None,
) -> str:
    verbs = {
        ("incoming", "CALLS"): "Calls",
        ("incoming", "IMPORTS"): "Imports",
        ("incoming", "INHERITS"): "Inherits from",
        ("outgoing", "CALLS"): "Called by",
        ("outgoing", "IMPORTS"): "Imported by",
        ("outgoing", "INHERITS"): "Inherited by",
    }
    if depth == 1 and len(rel_types) == 1:
        verb = verbs.get((direction, rel_types[0]), "Depends on")
        anchor = (
            f"owned symbol {via_owned_symbol.split('::', 1)[1]}"
            if via_owned_symbol and "::" in via_owned_symbol
            else target_name
        )
        return f"{verb} {anchor} (depth 1)"
    chain = " -> ".join(rel_types)
    if via_owned_symbol and "::" in via_owned_symbol:
        owned_label = via_owned_symbol.split("::", 1)[1]
        return (
            f"Transitively linked via {chain} through owned symbol "
            f"{owned_label} (depth {depth})"
        )
    if direction == "incoming":
        return f"Transitively depends on {target_name} via {chain} (depth {depth})"
    return f"Transitive dependency of {target_name} via {chain} (depth {depth})"


class ImpactAnalysisService:
    """Reusable bounded, project-scoped traversal engine."""

    def __init__(
        self,
        max_traversal_nodes: int = MAX_TRAVERSAL_NODES,
        max_step_edges: int = MAX_STEP_EDGES,
    ) -> None:
        self._max_traversal_nodes = max_traversal_nodes
        self._max_step_edges = max_step_edges

    @asynccontextmanager
    async def _read_snapshot(self, client: Neo4jClient) -> AsyncIterator[None]:
        graph_read = getattr(client, "graph_read", None)
        if graph_read is not None:
            async with graph_read():
                yield
        else:
            yield

    async def _read_consistently(
        self,
        client: Neo4jClient,
        project_key: str,
        build: Callable[[int], Awaitable[_ResultT]],
    ) -> _ResultT:
        """Return one result whose graph reads all saw ``revision``.

        ``build`` must perform every graph lookup, including early returns
        and follow-up metadata reads, before it returns. The revision it
        stamps is the value observed before that work. A newer commit
        discards the whole object; it is never relabeled with the later
        revision.
        """
        for _attempt in range(MAX_CONSISTENCY_ATTEMPTS):
            try:
                async with client.graph_read_checked(project_key) as revision:
                    return await build(revision)
            except StaleReadError:
                continue
        raise ImpactRetryableError(project_key, MAX_CONSISTENCY_ATTEMPTS)

    def _validate_bounds(
        self,
        max_depth: int,
        limit: int | None = None,
        offset: int | None = None,
    ) -> None:
        if max_depth < 1 or max_depth > MAX_DEPTH:
            raise ImpactValidationError(
                f"max_depth must be between 1 and {MAX_DEPTH} (got {max_depth})"
            )
        if limit is not None and (limit < 1 or limit > MAX_LIMIT):
            raise ImpactValidationError(
                f"limit must be between 1 and {MAX_LIMIT} (got {limit})"
            )
        if offset is not None and offset < 0:
            raise ImpactValidationError(f"offset must be >= 0 (got {offset})")

    async def _resolve_start(
        self,
        client: Neo4jClient,
        node_id: str,
        project: str | None,
    ) -> tuple[ImpactTargetNode, str]:
        record = await client.get_impact_node(node_id)
        if record is None:
            raise ImpactNotFoundError(f"Node not found: {node_id}")
        node = _record_to_target(record)
        if node.type == "project":
            raise ImpactValidationError(
                "Impact analysis applies to package, module, class, function, "
                "or variable nodes, not project nodes"
            )
        node_project = extract_project_key(node.id)
        if project is not None and node_project != project:
            raise ImpactValidationError(
                f"Node '{node.id}' belongs to project '{node_project}', "
                f"not '{project}'"
            )
        return node, node_project

    async def _expand_ownership_seeds(
        self,
        client: Neo4jClient,
        start: ImpactTargetNode,
        project_key: str,
    ) -> tuple[dict[str, tuple[ImpactEdge, ...]], bool]:
        """For Module/Class selections, seed traversal with owned symbols."""
        seeds: dict[str, tuple[ImpactEdge, ...]] = {start.id: ()}
        if start.type not in ("module", "class"):
            return seeds, False

        truncated = False
        frontier = [start.id]
        for _ in range(MAX_OWNERSHIP_DEPTH):
            if not frontier:
                break
            rows = await client.get_structural_children_frontier(
                frontier, project_key, limit=self._max_traversal_nodes
            )
            if len(rows) >= self._max_traversal_nodes:
                truncated = True
            next_frontier: list[str] = []
            for row in rows:
                child_id = str(row["target_id"])
                if child_id in seeds:
                    continue
                if len(seeds) >= self._max_traversal_nodes:
                    truncated = True
                    break
                parent_id = str(row["source_id"])
                edge = ImpactEdge(
                    source_id=parent_id,
                    target_id=child_id,
                    relationship_type=str(row["rel_type"]),
                )
                seeds[child_id] = seeds[parent_id] + (edge,)
                next_frontier.append(child_id)
            frontier = sorted(next_frontier)
            if truncated:
                break
        # The depth loop stops even when the last frontier still owns children.
        # Probe one more hop and report those descendants as omitted. Do not
        # seed them. A child already in the seed set is a cycle, not a gap.
        if frontier and not truncated:
            probe = await client.get_structural_children_frontier(
                frontier, project_key, limit=self._max_traversal_nodes
            )
            if len(probe) >= self._max_traversal_nodes or any(
                str(row["target_id"]) not in seeds for row in probe
            ):
                truncated = True
        return seeds, truncated

    async def _traverse(
        self,
        client: Neo4jClient,
        start: ImpactTargetNode,
        project_key: str,
        seeds: dict[str, tuple[ImpactEdge, ...]],
        rel_types: list[str],
        direction: str,
        max_depth: int,
        stop_target_id: str | None = None,
    ) -> tuple[list[ImpactNodeItem], bool]:
        visited: set[str] = set(seeds.keys())
        frontier_states: dict[str, _FrontierState] = {
            sid: _FrontierState(
                dep_edges=(),
                ownership_edges=ownership,
                via_owned_symbol=sid if sid != start.id else None,
            )
            for sid, ownership in seeds.items()
        }

        discovered: list[ImpactNodeItem] = []
        truncated = False

        for depth in range(1, max_depth + 1):
            if not frontier_states:
                break
            frontier_ids = sorted(frontier_states.keys())
            rows = await client.get_dependency_frontier(
                frontier_ids=frontier_ids,
                visited_ids=sorted(visited),
                project_key=project_key,
                rel_types=rel_types,
                direction=direction,
                limit=self._max_step_edges,
            )
            if len(rows) >= self._max_step_edges:
                truncated = True

            best_at_depth: dict[str, _Candidate] = {}
            for row in rows:
                neighbor_id = str(row["node_id"])
                if neighbor_id in visited:
                    continue
                via_id = str(row["via_id"])
                parent = frontier_states.get(via_id)
                if parent is None:
                    continue

                edge = ImpactEdge(
                    source_id=str(row["source_id"]),
                    target_id=str(row["target_id"]),
                    relationship_type=str(row["rel_type"]),
                )
                if direction == "incoming":
                    dep_edges = (edge,) + parent.dep_edges
                else:
                    dep_edges = parent.dep_edges + (edge,)

                tie_key = (
                    len(parent.ownership_edges),
                    _edge_tuple(dep_edges),
                    _edge_tuple(parent.ownership_edges),
                )
                existing = best_at_depth.get(neighbor_id)
                if existing is None or tie_key < existing.tie_key:
                    best_at_depth[neighbor_id] = _Candidate(
                        record=row,
                        dep_edges=dep_edges,
                        ownership_edges=parent.ownership_edges,
                        via_owned_symbol=parent.via_owned_symbol,
                        tie_key=tie_key,
                    )

            next_frontier: dict[str, _FrontierState] = {}
            found_stop_target = False
            for neighbor_id in sorted(best_at_depth.keys()):
                if len(visited) >= self._max_traversal_nodes:
                    truncated = True
                    break
                cand = best_at_depth[neighbor_id]
                visited.add(neighbor_id)

                if direction == "incoming":
                    # Dependency edges already end on the owned symbol.
                    # Walk containment from that symbol back to the container.
                    full_path = list(cand.dep_edges) + _ownership_walk(
                        cand.ownership_edges, reverse=True
                    )
                else:
                    full_path = _ownership_walk(cand.ownership_edges, reverse=False) + list(
                        cand.dep_edges
                    )

                dep_rel_types = [e.relationship_type for e in cand.dep_edges]
                node_type = _labels_to_type(cand.record.get("labels"))
                line_num = cand.record.get("line_number")
                target_label = start.qualified_name or start.name
                item = ImpactNodeItem(
                    id=neighbor_id,
                    name=str(cand.record.get("name") or ""),
                    type=node_type,
                    qualified_name=cand.record.get("qualified_name"),
                    file_path=_file_path_from_id(neighbor_id, node_type),
                    line_number=int(line_num) if isinstance(line_num, int) else None,
                    depth=depth,
                    relationship_types=sorted(set(dep_rel_types)),
                    path=full_path,
                    via_owned_symbol=cand.via_owned_symbol,
                    reason=_format_reason(
                        direction,
                        target_label,
                        dep_rel_types,
                        depth,
                        cand.via_owned_symbol,
                    ),
                )
                discovered.append(item)
                if stop_target_id is not None and neighbor_id == stop_target_id:
                    found_stop_target = True

                next_frontier[neighbor_id] = _FrontierState(
                    dep_edges=cand.dep_edges,
                    ownership_edges=cand.ownership_edges,
                    via_owned_symbol=cand.via_owned_symbol,
                )

            if found_stop_target or truncated:
                break
            frontier_states = next_frontier

        discovered.sort(key=lambda item: (item.depth, item.id))
        return discovered, truncated

    def _build_affected_modules(
        self,
        incoming: list[ImpactNodeItem],
        project_key: str,
    ) -> list[ImpactModuleSummary]:
        by_module: dict[str, dict[str, Any]] = {}
        for item in incoming:
            if item.type == "module":
                module_id = item.id
                rel_path = item.file_path or item.name
            elif item.file_path and item.type != "package":
                module_id = f"{project_key}::{item.file_path}"
                rel_path = item.file_path
            else:
                continue

            entry = by_module.get(module_id)
            if entry is None:
                by_module[module_id] = {
                    "id": module_id,
                    "name": PurePosixPath(rel_path).stem,
                    "file_path": rel_path,
                    "min_depth": item.depth,
                    "impacted_ids": {item.id},
                    "rel_types": set(item.relationship_types),
                }
            else:
                entry["min_depth"] = min(entry["min_depth"], item.depth)
                entry["impacted_ids"].add(item.id)
                entry["rel_types"].update(item.relationship_types)

        summaries = [
            ImpactModuleSummary(
                id=e["id"],
                name=e["name"],
                file_path=e["file_path"],
                min_depth=e["min_depth"],
                impacted_count=len(e["impacted_ids"]),
                relationship_types=sorted(e["rel_types"]),
                reason=(
                    f"Contains or represents {len(e['impacted_ids'])} reachable "
                    f"dependent(s) (min depth {e['min_depth']})"
                ),
            )
            for e in by_module.values()
        ]
        summaries.sort(key=lambda m: (m.min_depth, m.id))
        return summaries

    async def analyze_impact_full(
        self,
        client: Neo4jClient,
        node_id: str,
        *,
        max_depth: int = DEFAULT_IMPACT_DEPTH,
        relationships: str | None = None,
        project: str | None = None,
    ) -> FullImpactResult:
        """Run bounded impact traversal without presentation pagination slicing."""
        self._validate_bounds(max_depth)
        rel_types = parse_relationship_filter(relationships)
        if "::" not in node_id:
            async with self._read_snapshot(client):
                await self._resolve_start(client, node_id, project)
            raise ImpactNotFoundError(f"Node not found: {node_id}")

        async def build(revision: int) -> FullImpactResult:
            start, project_key = await self._resolve_start(client, node_id, project)
            seeds, own_truncated = await self._expand_ownership_seeds(
                client, start, project_key
            )
            all_incoming, in_truncated = await self._traverse(
                client, start, project_key, seeds, rel_types, "incoming", max_depth
            )
            all_outgoing, out_truncated = await self._traverse(
                client, start, project_key, seeds, rel_types, "outgoing", max_depth
            )
            affected_modules = self._build_affected_modules(all_incoming, project_key)
            affected_tests = [
                item
                for item in all_incoming
                if is_potential_test_node(item.id, item.name, item.type, item.file_path)
            ]
            summary = ImpactSummary(
                direct_incoming=sum(1 for item in all_incoming if item.depth == 1),
                indirect_incoming=sum(1 for item in all_incoming if item.depth > 1),
                outgoing=len(all_outgoing),
                affected_modules=len(affected_modules),
                affected_tests=len(affected_tests),
            )
            return FullImpactResult(
                node=start,
                project=project_key,
                revision=revision,
                max_depth=max_depth,
                relationships=rel_types,
                incoming=all_incoming,
                outgoing=all_outgoing,
                affected_modules=affected_modules,
                affected_tests=affected_tests,
                truncated=own_truncated or in_truncated or out_truncated,
                summary=summary,
            )

        return await self._read_consistently(
            client, extract_project_key(node_id), build
        )

    async def analyze_impact(
        self,
        client: Neo4jClient,
        node_id: str,
        *,
        max_depth: int = DEFAULT_IMPACT_DEPTH,
        relationships: str | None = None,
        project: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> ImpactAnalysisResponse:
        """Analyze incoming dependents and outgoing dependencies for a node."""
        self._validate_bounds(max_depth, limit=limit, offset=offset)
        full = await self.analyze_impact_full(
            client,
            node_id,
            max_depth=max_depth,
            relationships=relationships,
            project=project,
        )
        paged_incoming = full.incoming[offset : offset + limit]
        paged_outgoing = full.outgoing[offset : offset + limit]
        return ImpactAnalysisResponse(
            node=full.node,
            project=full.project,
            revision=full.revision,
            max_depth=full.max_depth,
            relationships=full.relationships,
            incoming=paged_incoming,
            outgoing=paged_outgoing,
            affected_modules=full.affected_modules[:limit],
            affected_tests=full.affected_tests[:limit],
            total_incoming=len(full.incoming),
            total_outgoing=len(full.outgoing),
            has_more_incoming=(offset + limit) < len(full.incoming),
            has_more_outgoing=(offset + limit) < len(full.outgoing),
            limit=limit,
            offset=offset,
            truncated=full.truncated,
            summary=full.summary,
        )

    async def get_callers(
        self,
        client: Neo4jClient,
        node_id: str,
        *,
        max_depth: int = DEFAULT_CALL_DEPTH,
        project: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> CallersResponse:
        """Get incoming CALLS paths for a node (direct by default)."""
        self._validate_bounds(max_depth, limit=limit, offset=offset)
        if "::" not in node_id:
            async with self._read_snapshot(client):
                await self._resolve_start(client, node_id, project)
            raise ImpactNotFoundError(f"Node not found: {node_id}")

        async def build(revision: int) -> CallersResponse:
            start, project_key = await self._resolve_start(client, node_id, project)
            seeds, own_truncated = await self._expand_ownership_seeds(
                client, start, project_key
            )
            all_callers, call_truncated = await self._traverse(
                client, start, project_key, seeds, ["CALLS"], "incoming", max_depth
            )
            return CallersResponse(
                node=start,
                project=project_key,
                revision=revision,
                max_depth=max_depth,
                callers=all_callers[offset : offset + limit],
                total=len(all_callers),
                has_more=(offset + limit) < len(all_callers),
                limit=limit,
                offset=offset,
                truncated=own_truncated or call_truncated,
            )

        return await self._read_consistently(
            client, extract_project_key(node_id), build
        )

    async def get_callees(
        self,
        client: Neo4jClient,
        node_id: str,
        *,
        max_depth: int = DEFAULT_CALL_DEPTH,
        project: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> CalleesResponse:
        """Get outgoing CALLS paths for a node (direct by default)."""
        self._validate_bounds(max_depth, limit=limit, offset=offset)
        if "::" not in node_id:
            async with self._read_snapshot(client):
                await self._resolve_start(client, node_id, project)
            raise ImpactNotFoundError(f"Node not found: {node_id}")

        async def build(revision: int) -> CalleesResponse:
            start, project_key = await self._resolve_start(client, node_id, project)
            seeds, own_truncated = await self._expand_ownership_seeds(
                client, start, project_key
            )
            all_callees, call_truncated = await self._traverse(
                client, start, project_key, seeds, ["CALLS"], "outgoing", max_depth
            )
            return CalleesResponse(
                node=start,
                project=project_key,
                revision=revision,
                max_depth=max_depth,
                callees=all_callees[offset : offset + limit],
                total=len(all_callees),
                has_more=(offset + limit) < len(all_callees),
                limit=limit,
                offset=offset,
                truncated=own_truncated or call_truncated,
            )

        return await self._read_consistently(
            client, extract_project_key(node_id), build
        )

    async def get_dependency_path(
        self,
        client: Neo4jClient,
        from_id: str,
        to_id: str,
        *,
        max_depth: int = DEFAULT_PATH_DEPTH,
        relationships: str | None = None,
        project: str | None = None,
    ) -> DependencyPathResponse:
        """Find the shortest deterministic directed path between two nodes."""
        self._validate_bounds(max_depth)
        rel_types = parse_relationship_filter(relationships)

        async def build(revision: int) -> DependencyPathResponse:
            from_rec = await client.get_impact_node(from_id)
            if from_rec is None:
                raise ImpactNotFoundError(f"Source node not found: {from_id}")
            to_rec = await client.get_impact_node(to_id)
            if to_rec is None:
                raise ImpactNotFoundError(f"Target node not found: {to_id}")

            from_node = _record_to_target(from_rec)
            to_node = _record_to_target(to_rec)
            if from_node.type == "project" or to_node.type == "project":
                raise ImpactValidationError(
                    "Dependency paths are supported between code elements, not project nodes"
                )
            from_project = extract_project_key(from_node.id)
            to_project = extract_project_key(to_node.id)
            if from_project != to_project:
                raise ImpactValidationError(
                    f"Nodes belong to different projects ('{from_project}' vs '{to_project}')"
                )
            if project is not None and from_project != project:
                raise ImpactValidationError(
                    f"Nodes belong to project '{from_project}', not '{project}'"
                )

            if from_node.id == to_node.id:
                return DependencyPathResponse(
                    from_node=from_node,
                    to_node=to_node,
                    project=from_project,
                    revision=revision,
                    max_depth=max_depth,
                    relationships=rel_types,
                    found=True,
                    depth=0,
                    path=[],
                    nodes=[from_node],
                )

            items, truncated = await self._traverse(
                client,
                from_node,
                from_project,
                {from_node.id: ()},
                rel_types,
                "outgoing",
                max_depth,
                stop_target_id=to_node.id,
            )
            match = next((item for item in items if item.id == to_node.id), None)
            if match is None:
                return DependencyPathResponse(
                    from_node=from_node,
                    to_node=to_node,
                    project=from_project,
                    revision=revision,
                    max_depth=max_depth,
                    relationships=rel_types,
                    found=False,
                    depth=None,
                    path=[],
                    nodes=[],
                    truncated=truncated,
                )

            node_ids = [match.path[0].source_id] + [
                edge.target_id for edge in match.path
            ]
            nodes: list[ImpactTargetNode] = []
            for nid in node_ids:
                if nid == from_node.id:
                    nodes.append(from_node)
                elif nid == to_node.id:
                    nodes.append(to_node)
                else:
                    rec = await client.get_impact_node(nid)
                    if rec is not None:
                        nodes.append(_record_to_target(rec))

            return DependencyPathResponse(
                from_node=from_node,
                to_node=to_node,
                project=from_project,
                revision=revision,
                max_depth=max_depth,
                relationships=rel_types,
                found=True,
                depth=match.depth,
                path=match.path,
                nodes=nodes,
                truncated=truncated,
            )

        if "::" not in from_id:
            async with self._read_snapshot(client):
                return await build(0)
        return await self._read_consistently(
            client, extract_project_key(from_id), build
        )

    async def get_affected_tests(
        self,
        client: Neo4jClient,
        node_id: str,
        *,
        max_depth: int = DEFAULT_IMPACT_DEPTH,
        relationships: str | None = None,
        project: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> AffectedTestsResponse:
        """Identify potentially affected tests using the documented naming heuristic."""
        self._validate_bounds(max_depth, limit=limit, offset=offset)
        rel_types = parse_relationship_filter(relationships)
        if "::" not in node_id:
            async with self._read_snapshot(client):
                await self._resolve_start(client, node_id, project)
            raise ImpactNotFoundError(f"Node not found: {node_id}")

        async def build(revision: int) -> AffectedTestsResponse:
            start, project_key = await self._resolve_start(client, node_id, project)
            seeds, own_truncated = await self._expand_ownership_seeds(
                client, start, project_key
            )
            all_incoming, in_truncated = await self._traverse(
                client, start, project_key, seeds, rel_types, "incoming", max_depth
            )
            matching_tests = [
                item
                for item in all_incoming
                if is_potential_test_node(item.id, item.name, item.type, item.file_path)
            ]
            return AffectedTestsResponse(
                node=start,
                project=project_key,
                revision=revision,
                max_depth=max_depth,
                relationships=rel_types,
                tests=matching_tests[offset : offset + limit],
                total=len(matching_tests),
                has_more=(offset + limit) < len(matching_tests),
                limit=limit,
                offset=offset,
                truncated=own_truncated or in_truncated,
            )

        return await self._read_consistently(
            client, extract_project_key(node_id), build
        )


impact_service = ImpactAnalysisService()
