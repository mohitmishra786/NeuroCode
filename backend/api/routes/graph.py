"""
NeuroCode Graph API Routes.

REST endpoints for graph operations.
Requires Python 3.11+.
"""

import asyncio
import hashlib
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

from api.dependencies import require_neo4j_client
from api.path_security import validate_parse_directory
from graph_db.git_service import (
    GitCompareRequest,
    GitCompareResponse,
    GitRefsResponse,
    GitSourceExcerptResponse,
    GitSourceRequest,
    get_git_comparison_service,
)
from graph_db.git_snapshot import GitCompareError
from graph_db.impact_service import (
    DEFAULT_CALL_DEPTH,
    DEFAULT_IMPACT_DEPTH,
    DEFAULT_LIMIT,
    DEFAULT_PATH_DEPTH,
    MAX_DEPTH,
    MAX_LIMIT,
    AffectedTestsResponse,
    CalleesResponse,
    CallersResponse,
    DependencyPathResponse,
    ImpactAnalysisResponse,
    ImpactNotFoundError,
    ImpactRetryableError,
    ImpactValidationError,
    impact_service,
)
from graph_db.ingest import IncompleteIngestionError, is_package_dir, store_project_index
from graph_db.neo4j_client import Neo4jClient
from graph_db.position_service import (
    SymbolAtPositionResponse,
    resolve_symbol_at_position,
)
from graph_db.source_service import (
    MAX_CONTEXT_LINES,
    SourceError,
    SourceExcerptResponse,
    read_source,
)
from merkle.change_detector import ChangeDetector, ChangeSet
from merkle.hash_calculator import HashCalculator
from parser.models import ModuleInfo, Relationship
from parser.project_parser import ProjectParser
from utils.config import get_settings
from utils.logger import get_logger

router = APIRouter()
logger = get_logger("api.graph")
security = HTTPBearer(auto_error=False)

# Shared state for the change detector (lazy-ish module init).
# Incremental updates use the database-persisted baseline (module content
# hashes and symbol hashes stored on the nodes), so the change detector is
# only used for in-session classification helpers.
_change_detector = ChangeDetector()
_mutation_lock = asyncio.Lock()


class NodeResponse(BaseModel):
    """Response model for a graph node."""

    id: str
    name: str
    type: str
    qualified_name: str | None = None
    line_number: int | None = None
    docstring: str | None = None
    child_count: int = 0
    is_async: bool | None = None
    is_method: bool | None = None
    is_abstract: bool | None = None
    complexity: int | None = None
    return_type: str | None = None
    type_hint: str | None = None


class RootNodesResponse(BaseModel):
    """Response model for root nodes."""

    nodes: list[NodeResponse]
    total: int


class ChildrenResponse(BaseModel):
    """Response model for node children."""

    parent_id: str
    children: list[NodeResponse]
    total: int


class PaginatedChildrenResponse(BaseModel):
    """Response model for paginated node children."""

    parent_id: str
    children: list[NodeResponse]
    total: int
    has_more: bool
    offset: int
    limit: int


class AncestorsResponse(BaseModel):
    """Response model for node ancestors."""

    node_id: str
    ancestors: list[NodeResponse]


class ReferenceNode(BaseModel):
    """Node with relationship information."""

    id: str
    name: str
    type: str
    qualified_name: str | None = None
    relationship_type: str
    direction: str
    line_number: int | None = None


class ReferencesResponse(BaseModel):
    """Response model for node references."""

    node_id: str
    references: list[ReferenceNode]
    total: int


class ParseRequest(BaseModel):
    """Request model for parsing a codebase."""

    path: str = Field(..., description="Path to the Python codebase to parse")

    @field_validator("path")
    @classmethod
    def validate_path(cls, v: str) -> str:
        """Validate path against allowlist and block directory traversal."""
        return validate_parse_directory(v)

    recursive: bool = Field(default=True, description="Parse subdirectories recursively")

    project: str | None = Field(
        default=None,
        description=(
            "Explicit project key for ID scoping. Defaults to the normalized "
            "git origin remote, or the root directory name."
        ),
    )


class ParseResponse(BaseModel):
    """Response model for parse operation."""

    status: str
    modules_parsed: int = 0
    relationships_created: int = 0
    errors: list[str] = []
    revision: int = 0  # Committed graph revision after this ingestion


class UpdateRequest(BaseModel):
    """Request model for updating changed files."""

    paths: list[str] = Field(..., description="List of changed file paths")

    @field_validator("paths")
    @classmethod
    def validate_paths(cls, paths: list[str]) -> list[str]:
        unique: dict[str, None] = {}
        for raw in paths:
            path = Path(raw).expanduser()
            if ".." in path.parts or path.suffix != ".py":
                raise ValueError("Expected a Python file under an allowed parse directory")
            resolved = path.resolve()
            # Deleted files can have missing parent directories.
            parent = next((p for p in resolved.parents if p.exists()), resolved.parent)
            validate_parse_directory(str(parent))
            if resolved.exists() and not resolved.is_file():
                raise ValueError("Expected a Python file")
            unique[str(resolved)] = None
        return list(unique)


class UpdateResponse(BaseModel):
    """Response model for update operation."""

    status: str
    files_updated: int = 0
    nodes_added: int = 0
    nodes_modified: int = 0
    nodes_removed: int = 0
    revision: int = 0  # Monotonic graph revision published after commit
    errors: list[str] = Field(default_factory=list)



# Use require_neo4j_client directly as dependency
get_client = require_neo4j_client



class ProjectResponse(BaseModel):
    """Response model for an indexed project."""

    id: str
    name: str
    root_path: str
    remote_url: str | None = None
    index_version: int | None = None
    last_indexed: str | None = None
    revision: int = 0
    root_count: int = 0


class ProjectsResponse(BaseModel):
    """Response model for the project list."""

    projects: list[ProjectResponse]
    total: int


@router.get("/projects", response_model=ProjectsResponse)
async def list_projects(
    client: Neo4jClient = Depends(get_client),
) -> ProjectsResponse:
    """List all indexed projects (repositories) in the database."""
    try:
        results = await client.list_projects()
        projects = [
            ProjectResponse(
                id=r["id"],
                name=r["name"],
                root_path=r.get("root_path", ""),
                remote_url=r.get("remote_url"),
                index_version=r.get("index_version"),
                last_indexed=r.get("last_indexed"),
                revision=int(r.get("revision") or 0),
                root_count=r.get("root_count", 0),
            )
            for r in results
        ]
        return ProjectsResponse(projects=projects, total=len(projects))
    except Exception as e:
        logger.error("list_projects_failed", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/root", response_model=RootNodesResponse)
async def get_root_nodes(
    project: str | None = Query(
        default=None, description="Restrict roots to one indexed project key"
    ),
    client: Neo4jClient = Depends(get_client),
) -> RootNodesResponse:
    """
    Get root-level packages and modules for tree visualization.

    Returns all top-level nodes that have no parent container,
    used as entry points for the code navigation tree. With ``project``,
    only that project's roots are returned.

    Returns:
        RootNodesResponse containing root nodes and total count

    Raises:
        HTTPException: If database connection is unavailable
    """
    logger.debug("fetching_root_nodes", project=project)

    try:
        results = await client.get_root_nodes(project_id=project)
        nodes = [
            NodeResponse(
                id=r["id"],
                name=r["name"],
                type=r["type"],
                qualified_name=r.get("qualified_name"),
                docstring=r.get("docstring"),
                child_count=r.get("child_count", 0),
            )
            for r in results
        ]
        return RootNodesResponse(nodes=nodes, total=len(nodes))

    except Exception as e:
        logger.error("get_root_nodes_failed", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


class EntryPointResponse(BaseModel):
    """Response for entry point detection."""
    
    entry_point: NodeResponse | None = None
    imports: list[NodeResponse] = []
    all_modules: list[NodeResponse] = []


@router.get("/entry-point", response_model=EntryPointResponse)
async def get_entry_point(
    client: Neo4jClient = Depends(get_client),
) -> EntryPointResponse:
    """
    Detect and return the main entry point module for the codebase.

    Looks for common entry points: app.py, main.py, __main__.py, run.py.
    Falls back to the module with the most children if no entry point is found.

    Returns:
        EntryPointResponse containing the entry point, its imports, and all modules

    Raises:
        HTTPException: If database operation fails
    """
    logger.debug("detecting_entry_point")
    
    # Priority order for entry points
    entry_point_names = ["app", "main", "__main__", "run", "server", "wsgi", "asgi"]
    
    try:
        all_modules = await client.get_root_nodes()
        
        # Convert to NodeResponse
        module_responses = [
            NodeResponse(
                id=r["id"],
                name=r["name"],
                type=r["type"],
                qualified_name=r.get("qualified_name"),
                docstring=r.get("docstring"),
                child_count=r.get("child_count", 0),
            )
            for r in all_modules
        ]
        
        # Find entry point by priority
        entry_point = None
        for name in entry_point_names:
            for module in module_responses:
                if module.name == name:
                    entry_point = module
                    break
            if entry_point:
                break
        
        # If no common entry point, use the one with most connections or children
        if not entry_point and module_responses:
            # Sort by child count (most complex first) as a heuristic
            sorted_modules = sorted(module_responses, key=lambda m: m.child_count, reverse=True)
            entry_point = sorted_modules[0]
        
        # Get imports/connections for the entry point
        imports = []
        if entry_point:
            try:
                refs = await client.get_node_references(entry_point.id)
                for ref in refs:
                    if ref.get("rel_type") in ("IMPORTS", "CALLS"):
                        imports.append(NodeResponse(
                            id=ref["id"],
                            name=ref["name"],
                            type=ref["type"],
                            qualified_name=ref.get("qualified_name"),
                        ))
            except Exception:
                pass  # No references, that's fine
        
        return EntryPointResponse(
            entry_point=entry_point,
            imports=imports,
            all_modules=module_responses,
        )
        
    except Exception as e:
        logger.error("get_entry_point_failed", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


class ConnectionNode(BaseModel):
    """Node connected via CALLS/IMPORTS/INHERITS."""
    
    id: str
    name: str
    type: str
    qualified_name: str | None = None
    edge_type: str
    line_number: int | None = None


class ExpandResponse(BaseModel):
    """Response for node expansion (incremental loading)."""
    
    node: NodeResponse | None = None
    children: list[NodeResponse] = []
    outgoing: list[ConnectionNode] = []


@router.get("/expand/{node_id:path}", response_model=ExpandResponse)
async def expand_node(
    node_id: str,
    client: Neo4jClient = Depends(get_client),
) -> ExpandResponse:
    """
    Expand a node to get its children and outgoing connections.
    
    Used for incremental graph loading - returns only direct connections.
    Target latency: <50ms
    """
    logger.debug("expanding_node", node_id=node_id)
    
    try:
        result = await client.expand_node(node_id)
        
        if not result["node"]:
            raise HTTPException(status_code=404, detail="Node not found")
        
        node_data = result["node"]
        labels = node_data.get("labels", [])
        node_type = "project" if "Project" in labels else \
                    "package" if "Package" in labels else \
                    "module" if "Module" in labels else \
                    "class" if "Class" in labels else \
                    "function" if "Function" in labels else \
                    "variable" if "Variable" in labels else "unknown"
        
        node = NodeResponse(
            id=node_data.get("id", ""),
            name=node_data.get("name", ""),
            type=node_type,
            qualified_name=node_data.get("qualified_name"),
            line_number=node_data.get("line_number"),
            docstring=node_data.get("docstring"),
            child_count=len(result["children"]),
            is_async=node_data.get("is_async"),
            complexity=node_data.get("complexity"),
        )
        
        children = [
            NodeResponse(
                id=c["id"],
                name=c["name"],
                type=c["type"].lower() if c["type"] else "unknown",
                qualified_name=c.get("qualified_name"),
                line_number=c.get("line_number"),
                docstring=c.get("docstring"),
                child_count=c.get("child_count", 0),
                is_async=c.get("is_async"),
                complexity=c.get("complexity"),
            )
            for c in result["children"]
        ]
        
        outgoing = [
            ConnectionNode(
                id=o["target_id"],
                name=o["target_name"],
                type=o["target_type"].lower() if o["target_type"] else "unknown",
                edge_type=o["edge_type"],
            )
            for o in result["outgoing"]
        ]
        
        return ExpandResponse(node=node, children=children, outgoing=outgoing)
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("expand_node_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/node/{node_id:path}/children/paginated", response_model=PaginatedChildrenResponse)
async def get_node_children_paginated(
    node_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    type_filter: str | None = Query(default=None, description="Filter by type: package, module, class, function, variable"),
    client: Neo4jClient = Depends(get_client),
) -> PaginatedChildrenResponse:
    """
    Get paginated children of a node.

    Supports filtering by node type and pagination for large hierarchies.
    Target latency: <50ms
    """
    logger.debug("fetching_paginated_children", node_id=node_id, limit=limit, offset=offset)

    try:
        result = await client.get_children_paginated(node_id, limit=limit, offset=offset, type_filter=type_filter)
        children = [
            NodeResponse(
                id=r["id"],
                name=r["name"],
                type=r["type"],
                qualified_name=r.get("qualified_name"),
                line_number=r.get("line_number"),
                docstring=r.get("docstring"),
                child_count=r.get("child_count", 0),
                is_async=r.get("is_async"),
                is_method=r.get("is_method"),
                is_abstract=r.get("is_abstract"),
                complexity=r.get("complexity"),
            )
            for r in result["children"]
        ]
        return PaginatedChildrenResponse(
            parent_id=node_id,
            children=children,
            total=result["total"],
            has_more=result["has_more"],
            offset=offset,
            limit=limit,
        )

    except Exception as e:
        logger.error("get_paginated_children_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/node/{node_id:path}/ancestors", response_model=AncestorsResponse)
async def get_node_ancestors(
    node_id: str,
    client: Neo4jClient = Depends(get_client),
) -> AncestorsResponse:
    """
    Get path from root to node (for breadcrumbs).

    Returns ordered list of ancestors from root to parent.
    Target latency: <30ms
    """
    logger.debug("fetching_ancestors", node_id=node_id)

    try:
        results = await client.get_node_ancestors(node_id)
        ancestors = [
            NodeResponse(
                id=r["id"],
                name=r["name"],
                type=r["type"],
                qualified_name=r.get("qualified_name"),
            )
            for r in results
        ]
        return AncestorsResponse(node_id=node_id, ancestors=ancestors)

    except Exception as e:
        logger.error("get_ancestors_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/node/{node_id:path}/references", response_model=ReferencesResponse)
async def get_node_references(
    node_id: str,
    client: Neo4jClient = Depends(get_client),
) -> ReferencesResponse:
    """
    Get all nodes that reference or are referenced by this node.

    Excludes CONTAINS relationships (use /children for those).
    Target latency: <100ms
    """
    logger.debug("fetching_references", node_id=node_id)

    try:
        results = await client.get_node_references(node_id)
        references = [
            ReferenceNode(
                id=r["id"],
                name=r["name"],
                type=r["type"],
                qualified_name=r.get("qualified_name"),
                relationship_type=r["rel_type"],
                direction=r["direction"],
                line_number=r.get("line_number"),
            )
            for r in results
        ]
        return ReferencesResponse(
            node_id=node_id,
            references=references,
            total=len(references),
        )

    except Exception as e:
        logger.error("get_references_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/node/{node_id:path}/children", response_model=ChildrenResponse)
async def get_node_children(
    node_id: str,
    limit: int = Query(default=1000, ge=1, le=5000),
    client: Neo4jClient = Depends(get_client),
) -> ChildrenResponse:
    """
    Get immediate children of a node.

    Returns children ordered by type (classes first, then functions, then variables)
    and by line number within each type.
    Target latency: <50ms
    """
    logger.debug("fetching_children", node_id=node_id, limit=limit)

    try:
        results = await client.get_node_children(node_id)
        children = [
            NodeResponse(
                id=r["id"],
                name=r["name"],
                type=r["type"],
                qualified_name=r.get("qualified_name"),
                line_number=r.get("line_number"),
                docstring=r.get("docstring"),
                child_count=r.get("child_count", 0),
                is_async=r.get("is_async"),
                is_method=r.get("is_method"),
                is_abstract=r.get("is_abstract"),
                complexity=r.get("complexity"),
            )
            for r in results[:limit]
        ]
        return ChildrenResponse(
            parent_id=node_id,
            children=children,
            total=len(children),
        )

    except Exception as e:
        logger.error("get_children_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))





@router.get("/node/{node_id:path}", response_model=NodeResponse)
async def get_node(
    node_id: str,
    client: Neo4jClient = Depends(get_client),
) -> NodeResponse:
    """
    Get a single node by ID.

    Returns full node details.
    Target latency: <50ms
    """
    logger.debug("fetching_node", node_id=node_id)

    try:
        result = await client.get_node_by_id(node_id)
        if not result:
            raise HTTPException(status_code=404, detail="Node not found")

        labels = result.get("labels", [])
        node_type = "unknown"
        if "Project" in labels:
            node_type = "project"
        elif "Package" in labels:
            node_type = "package"
        elif "Module" in labels:
            node_type = "module"
        elif "Class" in labels:
            node_type = "class"
        elif "Function" in labels:
            node_type = "function"
        elif "Variable" in labels:
            node_type = "variable"

        return NodeResponse(
            id=result["id"],
            name=result.get("name", ""),
            type=node_type,
            qualified_name=result.get("qualified_name"),
            line_number=result.get("line_number"),
            docstring=result.get("docstring"),
            child_count=result.get("child_count", 0),
            is_async=result.get("is_async"),
            is_method=result.get("is_method"),
            is_abstract=result.get("is_abstract"),
            complexity=result.get("complexity"),
            return_type=result.get("return_type"),
            type_hint=result.get("type_hint"),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("get_node_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


def _retryable_detail(exc: ImpactRetryableError) -> dict[str, object]:
    """Body for a read that stayed inconsistent for every bounded attempt."""
    return {
        "retryable": True,
        "message": str(exc),
        "project": exc.project_key,
    }


def _resolve_relationship_param(
    relationships: str | None, relationship: str | None
) -> str | None:
    if relationships is not None and relationship is not None:
        return f"{relationships},{relationship}"
    return relationships if relationships is not None else relationship


@router.get("/impact/{node_id:path}", response_model=ImpactAnalysisResponse)
async def get_node_impact(
    node_id: str,
    max_depth: int = Query(default=DEFAULT_IMPACT_DEPTH, ge=1, le=MAX_DEPTH),
    relationships: str | None = Query(
        default=None,
        description="Comma-separated relationship filter: CALLS,IMPORTS,INHERITS",
    ),
    relationship: str | None = Query(
        default=None,
        description="Optional alias for relationships filter",
    ),
    project: str | None = Query(
        default=None,
        description="Expected project key; rejects mismatched nodes",
    ),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    client: Neo4jClient = Depends(get_client),
) -> ImpactAnalysisResponse:
    """Analyze bounded static reachability (incoming dependents & outgoing deps)."""
    rel_filter = _resolve_relationship_param(relationships, relationship)
    try:
        return await impact_service.analyze_impact(
            client,
            node_id,
            max_depth=max_depth,
            relationships=rel_filter,
            project=project,
            limit=limit,
            offset=offset,
        )
    except ImpactNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ImpactValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ImpactRetryableError as e:
        raise HTTPException(status_code=409, detail=_retryable_detail(e))
    except Exception as e:
        logger.error("impact_analysis_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/callers/{node_id:path}", response_model=CallersResponse)
async def get_node_callers(
    node_id: str,
    max_depth: int = Query(default=DEFAULT_CALL_DEPTH, ge=1, le=MAX_DEPTH),
    project: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    client: Neo4jClient = Depends(get_client),
) -> CallersResponse:
    """Get incoming CALLS paths for a node (direct callers by default)."""
    try:
        return await impact_service.get_callers(
            client,
            node_id,
            max_depth=max_depth,
            project=project,
            limit=limit,
            offset=offset,
        )
    except ImpactNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ImpactValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ImpactRetryableError as e:
        raise HTTPException(status_code=409, detail=_retryable_detail(e))
    except Exception as e:
        logger.error("get_callers_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/callees/{node_id:path}", response_model=CalleesResponse)
async def get_node_callees(
    node_id: str,
    max_depth: int = Query(default=DEFAULT_CALL_DEPTH, ge=1, le=MAX_DEPTH),
    project: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    client: Neo4jClient = Depends(get_client),
) -> CalleesResponse:
    """Get outgoing CALLS paths for a node (direct callees by default)."""
    try:
        return await impact_service.get_callees(
            client,
            node_id,
            max_depth=max_depth,
            project=project,
            limit=limit,
            offset=offset,
        )
    except ImpactNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ImpactValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ImpactRetryableError as e:
        raise HTTPException(status_code=409, detail=_retryable_detail(e))
    except Exception as e:
        logger.error("get_callees_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/dependency-path", response_model=DependencyPathResponse)
async def get_dependency_path(
    from_id: str = Query(..., alias="from", description="Start canonical node ID"),
    to_id: str = Query(..., alias="to", description="Target canonical node ID"),
    max_depth: int = Query(default=DEFAULT_PATH_DEPTH, ge=1, le=MAX_DEPTH),
    relationships: str | None = Query(default=None),
    relationship: str | None = Query(default=None),
    project: str | None = Query(default=None),
    client: Neo4jClient = Depends(get_client),
) -> DependencyPathResponse:
    """Find shortest deterministic directed dependency path between two nodes."""
    rel_filter = _resolve_relationship_param(relationships, relationship)
    try:
        return await impact_service.get_dependency_path(
            client,
            from_id,
            to_id,
            max_depth=max_depth,
            relationships=rel_filter,
            project=project,
        )
    except ImpactNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ImpactValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ImpactRetryableError as e:
        raise HTTPException(status_code=409, detail=_retryable_detail(e))
    except Exception as e:
        logger.error(
            "dependency_path_failed",
            from_id=from_id,
            to_id=to_id,
            error=str(e),
        )
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/affected-tests/{node_id:path}", response_model=AffectedTestsResponse)
async def get_affected_tests(
    node_id: str,
    max_depth: int = Query(default=DEFAULT_IMPACT_DEPTH, ge=1, le=MAX_DEPTH),
    relationships: str | None = Query(default=None),
    relationship: str | None = Query(default=None),
    project: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    client: Neo4jClient = Depends(get_client),
) -> AffectedTestsResponse:
    """Get reachable test nodes identified by Python test naming heuristics."""
    rel_filter = _resolve_relationship_param(relationships, relationship)
    try:
        return await impact_service.get_affected_tests(
            client,
            node_id,
            max_depth=max_depth,
            relationships=rel_filter,
            project=project,
            limit=limit,
            offset=offset,
        )
    except ImpactNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ImpactValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ImpactRetryableError as e:
        raise HTTPException(status_code=409, detail=_retryable_detail(e))
    except Exception as e:
        logger.error("affected_tests_failed", node_id=node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/git/refs", response_model=GitRefsResponse)
async def get_git_refs(
    response: Response,
    project: str = Query(..., min_length=1),
    client: Neo4jClient = Depends(get_client),
) -> GitRefsResponse:
    """List local branches and HEAD state for an indexed project."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await get_git_comparison_service().get_refs(client, project)
    except GitCompareError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from None


@router.post("/git/compare", response_model=GitCompareResponse)
async def compare_git_snapshots(
    request: GitCompareRequest,
    response: Response,
    client: Neo4jClient = Depends(get_client),
) -> GitCompareResponse:
    """Compare two Git snapshots or working tree for an indexed project."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await get_git_comparison_service().compare(client, request)
    except GitCompareError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from None


@router.post("/git/source", response_model=GitSourceExcerptResponse)
async def read_git_comparison_source(
    request: GitSourceRequest,
    response: Response,
    client: Neo4jClient = Depends(get_client),
) -> GitSourceExcerptResponse:
    """Read a bounded source excerpt bound to one side of a Git comparison."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await get_git_comparison_service().read_bound_source(client, request)
    except GitCompareError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from None


@router.post("/parse", response_model=ParseResponse)
async def parse_codebase(
    request: ParseRequest,
    background_tasks: BackgroundTasks,
    client: Neo4jClient = Depends(get_client),
) -> ParseResponse:
    """
    Parse a Python codebase and populate the graph.

    Uses the canonical ProjectParser pipeline (the same engine as the CLI
    and the deep parser), producing project-relative node IDs, package
    nodes and import-resolved relationships.

    The response is returned after storage completes.
    Large codebases may take several seconds to parse.
    """
    logger.info("parse_requested", path=request.path)

    codebase_path = Path(request.path)
    if not codebase_path.exists():
        raise HTTPException(status_code=404, detail=f"Path not found: {request.path}")

    if not codebase_path.is_dir():
        raise HTTPException(status_code=400, detail="Path must be a directory")

    # Canonical pipeline: discovery, parsing, registration, linking.
    project_parser = ProjectParser(codebase_path, project_key=request.project)
    packages, modules, relationships = await asyncio.to_thread(
        project_parser.parse_project
    )

    if not modules and not packages:
        # Empty repository (or entirely unreadable sources): reconcile the
        # stored graph down to reality instead of returning early, so
        # deleting the last file and reindexing clears the project.
        # Unreadable sources are reported via the incomplete status below.
        try:
            stats = await store_project_index(
                client,
                project_parser.project,
                [],
                [],
                [],
                root_dir=codebase_path,
                parse_errors=project_parser.errors or None,
            )
        except IncompleteIngestionError as e:
            return ParseResponse(
                status="incomplete",
                modules_parsed=0,
                errors=e.failed_paths,
            )
        errors = ["No Python files found"]
        return ParseResponse(
            status="completed",
            modules_parsed=0,
            relationships_created=stats.relationships_created,
            revision=stats.revision,
            errors=errors,
        )

    # Store in Neo4j (reconciled, atomic). Unreadable sources make the
    # parse incomplete: reconciliation must not run against partial
    # observations, so nothing is written and the caller can retry.
    try:
        async with _mutation_lock:
            stats = await store_project_index(
                client,
                project_parser.project,
                packages,
                modules,
                relationships,
                root_dir=project_parser.root,
                parse_errors=project_parser.errors or None,
            )

            # Watch the indexed project for live changes (no-op when the
            # watcher is disabled via settings).
            from watcher.service import get_watch_service

            await get_watch_service().sync_project_watcher(
                project_parser.root,
                client,
                old_root=stats.previous_root if stats.relocated else None,
                project_key=project_parser.project_key,
            )

    except IncompleteIngestionError as e:
        logger.warning(
            "parse_incomplete",
            project=project_parser.project_key,
            failed=len(e.failed_paths),
        )
        return ParseResponse(
            status="incomplete",
            modules_parsed=0,
            errors=e.failed_paths,
        )

    except Exception as e:
        logger.error("parse_storage_failed", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))

    logger.info(
        "parse_completed",
        modules=len(modules),
        packages=len(packages),
        nodes=stats.nodes_created,
        relationships=stats.relationships_created,
        deleted_modules=stats.modules_deleted,
        deleted_symbols=stats.symbols_deleted,
        changed=stats.changed,
        project=project_parser.project_key,
    )

    return ParseResponse(
        status="completed",
        modules_parsed=len(modules),
        relationships_created=stats.relationships_created,
        revision=stats.revision,
        errors=project_parser.errors,
    )


@router.post("/update", response_model=UpdateResponse)
async def update_changed_files(
    request: UpdateRequest,
    client: Neo4jClient = Depends(get_client),
) -> UpdateResponse:
    """
    Update the graph for changed files.

    Each path is routed to the indexed project that owns it (resolved
    from the database, deepest root wins, so several projects can be
    updated independently and in any order). Batches spanning multiple
    projects are split and applied per project.
    """
    logger.info("update_requested", file_count=len(request.paths))

    try:
        # apply_file_changes holds the mutation lock internally.
        results = await apply_file_changes(
            [Path(p) for p in request.paths], client
        )
    except IncompleteIngestionError as e:
        logger.warning(
            "update_incomplete",
            failed=len(e.failed_paths),
            committed_projects=len(e.committed_results),
        )
        aggregated = UpdateResponse(
            status="incomplete",
            errors=list(e.failed_paths),
        )
        for _project_key, response, _affected in e.committed_results:
            aggregated.files_updated += response.files_updated
            aggregated.nodes_added += response.nodes_added
            aggregated.nodes_modified += response.nodes_modified
            aggregated.nodes_removed += response.nodes_removed
            aggregated.revision = response.revision
        return aggregated
    except HTTPException:
        raise
    except Exception as e:
        logger.error("update_failed", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))

    if not results:
        return UpdateResponse(status="no_changes", files_updated=0)

    # Aggregate the per-project batches. The normal request touches one
    # project, in which case every field is exact.
    aggregated = UpdateResponse(status="completed")
    for _project_key, response, _affected in results:
        aggregated.files_updated += response.files_updated
        aggregated.nodes_added += response.nodes_added
        aggregated.nodes_modified += response.nodes_modified
        aggregated.nodes_removed += response.nodes_removed
        aggregated.revision = response.revision
    if aggregated.files_updated == 0:
        return UpdateResponse(status="no_changes", files_updated=0)
    return aggregated


async def apply_file_changes(
    paths: list[Path], client: Neo4jClient
) -> list[tuple[str, UpdateResponse, list[str]]]:
    """
    Apply file changes through the incremental pipeline.

    Every path is grouped under its owning indexed project (from the
    database), and each project's batch is applied independently with its
    own revision. Watchers and the REST route share this entry point.

    Returns:
        List of (project_key, update response, affected canonical module
        IDs) tuples — one per owning project; empty when nothing changed.
    """
    batches = await _split_by_project(paths, client)
    results: list[tuple[str, UpdateResponse, list[str]]] = []
    failed_paths: list[str] = []
    failed_projects: dict[str, list[str]] = {}
    failed_batches: dict[str, list[Path]] = {}
    async with _mutation_lock:
        for (root, project_key), batch_paths in sorted(batches.items()):
            ordered_batch = sorted(batch_paths)
            try:
                response, affected = await _apply_updates(
                    root, project_key, ordered_batch, client
                )
            except IncompleteIngestionError as exc:
                failed_paths.extend(exc.failed_paths)
                failed_projects[project_key] = list(exc.failed_paths)
                failed_batches[project_key] = ordered_batch
                continue
            if response.status != "no_changes":
                results.append((project_key, response, affected))
    if failed_projects:
        raise IncompleteIngestionError(
            sorted(set(failed_paths)),
            committed_results=results,
            failed_projects=failed_projects,
            failed_batches=failed_batches,
        )
    return results


async def _split_by_project(
    paths: list[Path], client: Neo4jClient
) -> dict[tuple[Path, str], list[Path]]:
    """Group paths by their owning indexed project (deepest root wins)."""
    batches: dict[tuple[Path, str], list[Path]] = {}
    unresolved: list[str] = []
    for path in sorted(set(paths)):
        state = await client.find_project_for_path(str(path.resolve()))
        if state is None:
            unresolved.append(str(path))
            continue
        key = (Path(state["root_path"]), state["id"])
        batches.setdefault(key, []).append(path)
    if unresolved:
        raise HTTPException(
            status_code=400,
            detail=(
                "No indexed project contains these paths; "
                f"POST /graph/parse first: {unresolved[:3]}"
            ),
        )
    return batches


async def _apply_updates(
    root: Path,
    project_key: str,
    paths: list[Path],
    client: Neo4jClient,
) -> tuple[UpdateResponse, list[str]]:
    """Incremental graph update backed by the persisted indexing baseline.

    Applies one project's batch. Returns:
        Tuple of (update response, affected canonical module IDs)
    """
    resolved_paths: list[Path] = []
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            raise HTTPException(
                status_code=400, detail=f"Path cannot be resolved: {path}"
            )
        try:
            resolved.relative_to(root)
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"Path outside the indexed project: {path}"
            )
        resolved_paths.append(resolved)
    unique_paths = sorted(set(resolved_paths))
    project_parser = ProjectParser(root, project_key=project_key)

    # 1. Load only baselines for the requested files (O(|batch|) seek vs full scan).
    candidate_ids = [
        f"{project_key}::{p.relative_to(root).as_posix()}" for p in unique_paths
    ]
    scoped_loader = getattr(client, "get_module_baselines_by_ids", None)
    if callable(scoped_loader):
        baselines = await scoped_loader(project_key, candidate_ids)
    else:
        baselines = await client.get_module_baselines(project_key)
    base_by_rel = {
        entry["id"].removeprefix(f"{project_key}::"): entry for entry in baselines
    }

    hasher = HashCalculator()
    changes = ChangeSet()
    replacements: list[ModuleInfo] = []
    deleted: list[Path] = []
    changed_rels: set[str] = set()
    failed_paths: list[str] = []

    # 2. Classify each path against the baseline (parses only changed files).
    for path in unique_paths:
        rel = path.relative_to(root).as_posix()
        base = base_by_rel.get(rel)

        try:
            exists = path.exists()
        except OSError as e:
            logger.warning("update_stat_failed", path=str(path), error=str(e))
            failed_paths.append(str(path))
            continue

        if not exists:
            if base is None:
                continue  # never indexed; nothing to remove
            deleted.append(path)
            changed_rels.add(rel)
            changes.removed_nodes |= set(base["symbol_hashes"])
            changes.affected_modules.add(str(path))
            continue

        try:
            content = path.read_bytes()
        except OSError as e:
            # Files can be temporarily unreadable during editor saves; abort
            # the batch before writing so the baseline stays retry-safe.
            logger.warning("update_read_failed", path=str(path), error=str(e))
            failed_paths.append(str(path))
            continue

        if base is not None and base["content_hash"] == hashlib.sha256(content).hexdigest():
            continue  # byte-identical: no-op

        try:
            module = await asyncio.to_thread(project_parser.parse_source, path)
        except Exception as e:
            logger.warning("update_parse_failed", path=str(path), error=str(e))
            failed_paths.append(str(path))
            continue

        new_hashes = hasher.hash_tree(module)
        old_hashes = dict(base["symbol_hashes"]) if base else {}
        added, removed, modified = hasher.compare_hashes(old_hashes, new_hashes)
        changes = changes.merge(
            ChangeSet(
                added_nodes=added,
                removed_nodes=removed,
                modified_nodes=modified,
                affected_modules={str(path)},
            )
        )
        replacements.append(module)
        changed_rels.add(rel)

    if failed_paths:
        raise IncompleteIngestionError(sorted(set(failed_paths)))

    if not changed_rels:
        return UpdateResponse(status="no_changes", files_updated=0), []

    # 3. Dependency closure: the changed files, the modules that import
    #    them (incoming), and the modules those import (outgoing, from
    #    both stored edges and the freshly parsed import statements) so
    #    the linker resolves references exactly as a full link would.
    changed_module_ids = {f"{project_key}::{rel}" for rel in changed_rels}
    changed_package_ids = _package_chain_ids(root, project_key, changed_rels)
    importer_ids = await client.get_importers(
        project_key, sorted(changed_module_ids), sorted(changed_package_ids)
    )
    importer_ids = [i for i in importer_ids if i not in changed_module_ids]

    # Importer discovery through persisted import declarations: a module
    # that previously imported a missing dependency has no IMPORTS edge,
    # so edge-based discovery cannot find it. The changed modules'
    # qualified names (and their symbol namespaces) reveal such importers.
    changed_targets = sorted({m.qualified_name for m in replacements})
    declaring_ids = await client.get_declaring_importers(
        project_key, changed_targets
    )
    declaring_ids = [i for i in declaring_ids if i not in changed_module_ids]

    importer_ids = sorted(set(importer_ids) | set(declaring_ids))

    async def _parse_closure(
        rel_ids: list[str], skip: set[str], closure_failed: list[str]
    ) -> list[ModuleInfo]:
        """Parse unchanged closure modules from disk (bounded set)."""
        parsed: list[ModuleInfo] = []
        for module_id in sorted(set(rel_ids) - skip):
            rel = module_id.removeprefix(f"{project_key}::")
            closure_path = root / rel
            try:
                exists = closure_path.exists()
            except OSError as e:
                logger.warning("closure_stat_failed", rel=rel, error=str(e))
                closure_failed.append(str(closure_path))
                continue
            if not exists:
                continue
            try:
                parsed.append(
                    await asyncio.to_thread(project_parser.parse_source, closure_path)
                )
            except Exception as e:
                logger.warning("closure_parse_failed", rel=rel, error=str(e))
                closure_failed.append(str(closure_path))
        return parsed

    closure_failed: list[str] = []
    importer_modules = await _parse_closure(
        importer_ids, changed_module_ids, closure_failed
    )

    # Outgoing dependencies: stored IMPORTS edges of changed modules and
    # importers, plus every import path the freshly parsed modules declare
    # (covers imports added in this very edit).
    edge_target_ids, edge_package_names = await client.get_import_targets(
        project_key,
        sorted(changed_module_ids | set(importer_ids)),
    )
    parsed_import_names: set[str] = set()
    for module in [*replacements, *importer_modules]:
        for imp in module.imports:
            name = imp.resolved_module or imp.module_name
            if name:
                parsed_import_names.add(name)
    qualified_names = sorted(parsed_import_names | edge_package_names)
    dep_ids = await client.find_modules_by_qualified_prefix(
        project_key, qualified_names
    )
    known_ids = changed_module_ids | set(importer_ids)
    dependency_modules = await _parse_closure(
        sorted(edge_target_ids) + dep_ids, known_ids, closure_failed
    )
    if closure_failed:
        raise IncompleteIngestionError(sorted(set(closure_failed)))

    # 4. Canonical link over the closure and keep edges touching changes.
    closure = [
        *replacements,
        *importer_modules,
        *dependency_modules,
    ]
    _, _, relationships = await asyncio.to_thread(
        project_parser.ingest, sorted(closure, key=lambda m: str(m.path))
    )

    def touches_changed(edge: Relationship) -> bool:
        for node_id in (edge.source_id, edge.target_id):
            if node_id in changed_module_ids or any(
                node_id.startswith(mid + "::") for mid in changed_module_ids
            ):
                return True
        return False

    edges = [rel for rel in relationships if touches_changed(rel)]

    # 5. Commit atomically; the revision only advances on success.
    #    Bounded package reconciliation: ancestor directories of the
    #    changed files may have been renamed, removed, or lost/gained
    #    their __init__.py; prune stored package nodes that are no longer
    #    packages (a directory is a package only while it contains
    #    __init__.py).
    stale_package_ids: list[str] = []
    if changed_rels:
        candidate_dirs: set[Path] = set()
        for rel in changed_rels:
            current = root / rel
            for parent in current.parents:
                if parent == root:
                    break
                candidate_dirs.add(parent)
        if candidate_dirs:
            stored_package_ids = await client.list_package_ids(project_key)
            for package_id in stored_package_ids:
                package_dir = root / package_id.removeprefix(f"{project_key}::")
                if package_dir in candidate_dirs and not is_package_dir(package_dir):
                    stale_package_ids.append(package_id)

    async with client.graph_update():
        await client.create_project(project_parser.project)
        await client.bulk_create_packages(project_parser.packages)
        # Link newly discovered root packages to the project (after the
        # packages exist); MERGE keeps this idempotent.
        root_package_ids = [
            p.id for p in project_parser.packages if not p.parent_id
        ]
        await client.link_project_roots(project_key, root_package_ids)
        # Adopt existing direct modules of every package discovered in
        # this update: a module that pre-dated the package (the directory
        # only recently gained __init__.py) attaches to its owner here.
        for package in project_parser.packages:
            await client.link_package_children(package.id)
        for path in deleted:
            # Canonical project-scoped IDs: overlapping indexed roots can
            # share physical paths, so mutations must never match by path.
            deleted_id = f"{project_key}::{path.relative_to(root).as_posix()}"
            await client.delete_module_by_id(deleted_id)
        if stale_package_ids:
            await client.delete_packages_by_ids(stale_package_ids)
        for module in replacements:
            await client.clear_module_contents_by_id(module.id)
        if replacements:
            await client.bulk_create_nodes(replacements)
        if edges:
            await client.bulk_create_relationships(edges)
        revision = await client.bump_revision(project_key)

    logger.info(
        "incremental_update_committed",
        project=project_key,
        revision=revision,
        changed=len(changed_rels),
        deleted=len(deleted),
        importers=len(importer_ids),
        edges=len(edges),
    )

    return (
        UpdateResponse(
            status="completed",
            files_updated=len(changed_rels),
            nodes_added=len(changes.added_nodes),
            nodes_modified=len(changes.modified_nodes),
            nodes_removed=len(changes.removed_nodes),
            revision=revision,
        ),
        sorted(changed_module_ids),
    )


def _package_chain_ids(
    root: Path, project_key: str, changed_rels: set[str]
) -> set[str]:
    """IDs of packages on the path of each changed module (import pkg case)."""
    package_ids: set[str] = set()
    for rel in changed_rels:
        current = root / rel
        for parent in current.parents:
            if parent == root:
                break
            if (parent / "__init__.py").exists():
                package_ids.add(
                    f"{project_key}::{parent.relative_to(root).as_posix()}"
                )
    return package_ids


@router.get("/symbol-at-position", response_model=SymbolAtPositionResponse)
async def get_symbol_at_position(
    response: Response,
    project: str = Query(..., min_length=1, description="Exact indexed project key"),
    relative_path: str = Query(..., min_length=1, description="Project-relative POSIX path"),
    line: int = Query(..., ge=0, description="Zero-based editor line index"),
    character: int = Query(
        ..., ge=0, description="Zero-based UTF-16 code-unit offset on line"
    ),
    expected_revision: int | None = Query(default=None, ge=0),
    client: Neo4jClient = Depends(get_client),
) -> SymbolAtPositionResponse:
    """Resolve an editor cursor position to the innermost indexed symbol."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await resolve_symbol_at_position(
            client,
            project=project,
            relative_path=relative_path,
            line=line,
            character=character,
            expected_revision=expected_revision,
        )
    except SourceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from None


@router.get("/source/{node_id:path}", response_model=SourceExcerptResponse)
async def get_node_source(
    node_id: str,
    response: Response,
    context_lines: int = Query(default=0, ge=0, le=MAX_CONTEXT_LINES),
    expected_revision: int | None = Query(default=None, ge=0),
    client: Neo4jClient = Depends(get_client),
) -> SourceExcerptResponse:
    """Return a bounded local excerpt for one indexed symbol."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await read_source(
            client,
            node_id,
            context_lines=context_lines,
            expected_revision=expected_revision,
        )
    except SourceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from None


@router.delete("/clear")
async def clear_graph(
    credentials: HTTPAuthorizationCredentials | None = Security(security),
    client: Neo4jClient = Depends(get_client),
) -> dict[str, str]:
    """
    Clear all nodes and relationships from the graph.

    WARNING: This is destructive and cannot be undone.
    Requires API key authentication.
    """
    settings = get_settings()
    
    # Validate API key if configured
    if settings.api.api_key:
        if credentials is None or credentials.credentials != settings.api.api_key:
            logger.warning("unauthorized_clear_attempt")
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
    
    logger.warning("clear_graph_requested")

    try:
        async with _mutation_lock:
            await client.clear_database()
            await _change_detector.clear_cache()
        return {"status": "cleared"}

    except Exception as e:
        logger.error("clear_failed", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tree")
async def get_project_tree(
    path: str = Query(..., description="Path to the codebase"),
    recursive: bool = Query(True, description="Parse recursively"),
) -> dict[str, Any]:
    """
    Get the full hierarchical tree of the codebase.
    
    Parses the codebase in-memory and returns the nested structure
    suitable for React Flow visualization.
    """
    logger.info("tree_requested", path=path)
    
    codebase_path = Path(path)
    if not codebase_path.exists():
        raise HTTPException(status_code=404, detail="Path not found")
        
    try:
        # Canonical in-memory parse: IDs match the persisted graph.
        project_parser = ProjectParser(codebase_path)
        packages, modules, _relationships = await asyncio.to_thread(
            project_parser.parse_project
        )

        if not modules and not packages:
            return {"id": "root", "type": "root", "children": []}

        from parser.models import ParseResult
        from parser.tree_builder import TreeBuilder

        result = ParseResult(modules=modules, relationships=[])
        builder = TreeBuilder(result, str(codebase_path), packages=packages)
        tree = builder.build()

        return tree

    except Exception as e:
        logger.error("tree_generation_failed", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))
