"""Stateful bounded comparison cache and FastAPI service for Git comparisons.

Binds pagination and historical/working-tree source excerpt reads to immutable
comparison snapshots identified by ``comparison_id``.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from graph_db.git_compare import (
    ComparisonGraphResult,
    ComparisonSummary,
    RelationshipChangeItem,
    SideLabel,
    SnapshotSymbolLocation,
    SymbolChangeItem,
    SymbolImpactSideEvaluation,
    UnresolvedReferenceChangeItem,
    compare_snapshots_with_locations,
)
from graph_db.git_snapshot import (
    MAX_FILE_BYTES,
    MAX_SNAPSHOT_FILES,
    MAX_SNAPSHOT_TOTAL_BYTES,
    SNAPSHOT_TIMEOUT_SECONDS,
    ComparisonMode,
    EndpointSnapshotInfo,
    GitCompareError,
    SnapshotData,
    SnapshotFile,
    SnapshotLimits,
    _inspect_git_context_sync,
    list_project_git_refs,
    read_committed_blob_sync,
    read_two_snapshots,
    resolve_project_record,
    verify_working_tree_digest_sync,
)
from graph_db.impact_service import DEFAULT_IMPACT_DEPTH, MAX_DEPTH, extract_project_key
from graph_db.neo4j_client import Neo4jClient
from graph_db.source_service import (
    MAX_CONTEXT_LINES,
    SourceError,
    SourceExcerptResponse,
    SourceRangeModel,
    _fit_excerpt,
    _range_at,
    _read_indexed_file,
)
from utils.logger import get_logger

logger = get_logger("graph_db.git_service")

MAX_CACHED_COMPARISONS = 16
MAX_CACHE_BYTES = 64 * 1024 * 1024
MAX_CONCURRENT_COMPARES = 2
COMPARISON_TTL_SECONDS = 600.0
DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 2_000


class GitBranchRefModel(BaseModel):
    """One local branch exposed by GET /graph/git/refs."""

    name: str
    commit_sha: str
    is_current: bool = False


class GitRefsResponse(BaseModel):
    """Local branches and HEAD status for one indexed project."""

    project: str
    is_git_repo: bool
    live_revision: int
    head_commit_sha: str | None = None
    current_branch: str | None = None
    detached_head: bool = False
    branches: list[GitBranchRefModel] = Field(default_factory=list)


class GitLimitsInfo(BaseModel):
    """Operational bounds documented in the comparison contract."""

    max_files: int = MAX_SNAPSHOT_FILES
    max_file_bytes: int = MAX_FILE_BYTES
    max_total_bytes: int = MAX_SNAPSHOT_TOTAL_BYTES
    timeout_seconds: float = SNAPSHOT_TIMEOUT_SECONDS
    max_cached_comparisons: int = MAX_CACHED_COMPARISONS
    ttl_seconds: int = int(COMPARISON_TTL_SECONDS)
    page_limit_max: int = MAX_PAGE_LIMIT


class GitCompareRequest(BaseModel):
    """Request body for POST /graph/git/compare."""

    project: str
    mode: ComparisonMode
    base: str = "main"
    target: str = "HEAD"
    comparison_id: str | None = None
    max_depth: int = Field(default=DEFAULT_IMPACT_DEPTH, ge=1, le=MAX_DEPTH)
    relationships: str | None = None
    limit: int = Field(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT)
    offset: int = Field(default=0, ge=0)
    evidence_limit: int | None = Field(default=None, ge=1, le=MAX_PAGE_LIMIT)
    evidence_offset: int = Field(default=0, ge=0)


class GitCompareResponse(BaseModel):
    """Typed comparison response bound to an immutable comparison_id."""

    comparison_id: str
    expires_in_seconds: int
    project: str
    mode: ComparisonMode
    live_revision: int
    base: EndpointSnapshotInfo
    target: EndpointSnapshotInfo
    max_depth: int
    relationships: list[str]
    semantics: str
    detection_method: str
    heuristic_rule: str
    disclaimer: str
    limitations: list[str]
    parent_change_policy: str
    limits: GitLimitsInfo
    summary: ComparisonSummary
    symbol_changes: list[SymbolChangeItem] = Field(default_factory=list)
    relationship_changes: list[RelationshipChangeItem] = Field(default_factory=list)
    unresolved_changes: list[UnresolvedReferenceChangeItem] = Field(default_factory=list)
    impact_results: list[SymbolImpactSideEvaluation] = Field(default_factory=list)
    total_symbol_changes: int
    total_relationship_changes: int
    total_unresolved_changes: int
    total_impact_results: int
    has_more_symbols: bool
    has_more_relationships: bool
    has_more_unresolved: bool
    has_more_impact: bool
    has_more_impact_evidence: bool = False
    limit: int
    offset: int
    evidence_limit: int = DEFAULT_PAGE_LIMIT
    evidence_offset: int = 0
    truncated: bool = False
    partial: bool = False


class GitSourceRequest(BaseModel):
    """Request body for POST /graph/git/source."""

    comparison_id: str
    project: str
    node_id: str
    side: Literal["base", "target"]
    context_lines: int = Field(default=0, ge=0, le=MAX_CONTEXT_LINES)


class GitSourceExcerptResponse(BaseModel):
    """Bounded source excerpt bound to one comparison side."""

    comparison_id: str
    project: str
    side: SideLabel
    snapshot_id: str
    node_id: str
    relative_path: str
    language: str = "python"
    content_hash: str
    definition: SourceRangeModel
    excerpt: SourceRangeModel
    text: str
    selection_start: int
    selection_end: int


@dataclass(slots=True)
class _StoredComparison:
    comparison_id: str
    project: str
    mode: ComparisonMode
    created_at: float
    base_snapshot: SnapshotData
    target_snapshot: SnapshotData
    result: ComparisonGraphResult
    base_locs: dict[str, SnapshotSymbolLocation]
    target_locs: dict[str, SnapshotSymbolLocation]
    bound_ids_base: frozenset[str]
    bound_ids_target: frozenset[str]
    indexed_root: Path | None = None
    estimated_bytes: int = 0


def _strip_snapshot_contents(snapshot: SnapshotData) -> SnapshotData:
    """Retain file metadata needed for bound reads without pinning file source bytes."""
    return SnapshotData(
        project_key=snapshot.project_key,
        endpoint=snapshot.endpoint,
        files={
            rel: SnapshotFile(
                relative_path=f.relative_path,
                content=b"",
                content_hash=f.content_hash,
                blob_oid=f.blob_oid,
            )
            for rel, f in snapshot.files.items()
        },
        manifest_digest=snapshot.manifest_digest,
        repo_root=snapshot.repo_root,
        repo_relative_prefix=snapshot.repo_relative_prefix,
    )


def _estimate_entry_bytes(
    result: ComparisonGraphResult,
    base_snapshot: SnapshotData,
    target_snapshot: SnapshotData,
    bound_count: int,
) -> int:
    """Conservative in-memory footprint estimate for LRU byte-budget eviction."""
    file_meta_bytes = (len(base_snapshot.files) + len(target_snapshot.files)) * 256
    result_bytes = (
        len(result.symbol_changes) * 512
        + len(result.relationship_changes) * 384
        + len(result.unresolved_changes) * 384
        + sum(
            (len(imp.incoming) + len(imp.outgoing) + len(imp.affected_tests)) * 256
            for imp in result.impact_results
        )
    )
    return 4096 + file_meta_bytes + result_bytes + bound_count * 256


def _collect_bound_ids(result: ComparisonGraphResult) -> tuple[frozenset[str], frozenset[str]]:
    base_ids: set[str] = set()
    target_ids: set[str] = set()

    for sym in result.symbol_changes:
        if sym.before_id:
            base_ids.add(sym.before_id)
        if sym.after_id:
            target_ids.add(sym.after_id)

    for rel in result.relationship_changes:
        if rel.before_source_id:
            base_ids.add(rel.before_source_id)
        if rel.before_target_id:
            base_ids.add(rel.before_target_id)
        if rel.after_source_id:
            target_ids.add(rel.after_source_id)
        if rel.after_target_id:
            target_ids.add(rel.after_target_id)

    for unres in result.unresolved_changes:
        if unres.before_source_id:
            base_ids.add(unres.before_source_id)
        if unres.after_source_id:
            target_ids.add(unres.after_source_id)
        if unres.change_type == "removed_unresolved":
            base_ids.add(unres.source_id)
        elif unres.change_type == "added_unresolved":
            target_ids.add(unres.source_id)
        elif unres.change_type == "became_unresolved":
            target_ids.add(unres.source_id)
        else:
            base_ids.add(unres.source_id)

    for imp in result.impact_results:
        bucket = base_ids if imp.side == "base" else target_ids
        bucket.add(imp.subject_id)
        for item in (*imp.incoming, *imp.outgoing, *imp.affected_tests):
            bucket.add(item.id)
            for edge in item.path:
                bucket.add(edge.source_id)
                bucket.add(edge.target_id)

    return frozenset(base_ids), frozenset(target_ids)


class GitComparisonService:
    """Bounded LRU + TTL store for immutable Git comparisons and bound source reads."""

    def __init__(
        self,
        *,
        max_entries: int = MAX_CACHED_COMPARISONS,
        max_cache_bytes: int = MAX_CACHE_BYTES,
        max_concurrent_compares: int = MAX_CONCURRENT_COMPARES,
        ttl_seconds: float = COMPARISON_TTL_SECONDS,
        limits: SnapshotLimits | None = None,
    ) -> None:
        self._max_entries = max_entries
        self._max_cache_bytes = max_cache_bytes
        self._max_concurrent_compares = max(1, max_concurrent_compares)
        self._compare_semaphore = asyncio.Semaphore(self._max_concurrent_compares)
        self._ttl_seconds = ttl_seconds
        self._limits = limits or SnapshotLimits()
        self._entries: OrderedDict[str, _StoredComparison] = OrderedDict()
        self._cached_bytes = 0

    def cache_bytes(self) -> int:
        """Current estimated retained cache footprint in bytes."""
        return self._cached_bytes

    def clear(self) -> None:
        self._entries.clear()

    def invalidate_project(self, project: str) -> int:
        """Evict cached comparisons bound to ``project`` (e.g., after relocation)."""
        keys = [cid for cid, entry in self._entries.items() if entry.project == project]
        for cid in keys:
            self._entries.pop(cid, None)
        return len(keys)
        self._cached_bytes = 0

    def _evict_expired(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        expired_keys = [
            key
            for key, entry in self._entries.items()
            if (current - entry.created_at) >= self._ttl_seconds
        ]
        for key in expired_keys:
            evicted = self._entries.pop(key, None)
            if evicted is not None:
                self._cached_bytes = max(0, self._cached_bytes - evicted.estimated_bytes)

    def _store(self, entry: _StoredComparison) -> None:
        self._evict_expired(entry.created_at)
        old = self._entries.pop(entry.comparison_id, None)
        if old is not None:
            self._cached_bytes = max(0, self._cached_bytes - old.estimated_bytes)
        self._entries[entry.comparison_id] = entry
        self._entries.move_to_end(entry.comparison_id)
        self._cached_bytes += entry.estimated_bytes
        while len(self._entries) > self._max_entries or (
            self._cached_bytes > self._max_cache_bytes and len(self._entries) > 1
        ):
            _, evicted = self._entries.popitem(last=False)
            self._cached_bytes = max(0, self._cached_bytes - evicted.estimated_bytes)

    def _lookup(self, comparison_id: str, project: str) -> _StoredComparison:
        now = time.monotonic()
        self._evict_expired(now)
        entry = self._entries.get(comparison_id)
        if entry is None:
            raise GitCompareError(
                409,
                "comparison_expired",
                "This comparison snapshot has expired or was evicted; run the comparison again.",
                retryable=True,
            )
        if entry.project != project:
            raise GitCompareError(
                400,
                "wrong_project",
                f"Comparison belongs to project '{entry.project}', not '{project}'",
                project=project,
            )
        self._entries.move_to_end(comparison_id)
        return entry

    async def get_refs(
        self, client: Neo4jClient, project: str
    ) -> GitRefsResponse:
        info = await list_project_git_refs(
            client, project, timeout_seconds=self._limits.timeout_seconds
        )
        return GitRefsResponse(
            project=info.project,
            is_git_repo=info.is_git_repo,
            live_revision=info.live_revision,
            head_commit_sha=info.head_commit_sha,
            current_branch=info.current_branch,
            detached_head=info.detached_head,
            branches=[
                GitBranchRefModel(
                    name=b.name,
                    commit_sha=b.commit_sha,
                    is_current=b.is_current,
                )
                for b in info.branches
            ],
        )

    async def compare(
        self,
        client: Neo4jClient,
        request: GitCompareRequest,
    ) -> GitCompareResponse:
        if request.comparison_id:
            entry = self._lookup(request.comparison_id, request.project)
            if entry.mode == "working_tree":
                await self._verify_working_tree_still_matches(client, entry)
            remaining_ttl = max(
                1,
                int(self._ttl_seconds - (time.monotonic() - entry.created_at)),
            )
            return self._paginate(
                entry,
                remaining_ttl,
                limit=request.limit,
                offset=request.offset,
                evidence_limit=request.evidence_limit,
                evidence_offset=request.evidence_offset,
            )

        async with self._compare_semaphore:
            base_snap, target_snap = await read_two_snapshots(
                client,
                project_key=request.project,
                mode=request.mode,
                base_selector=request.base,
                target_selector=request.target,
                limits=self._limits,
            )
            record = await resolve_project_record(client, request.project)
            result, base_locs, target_locs = await compare_snapshots_with_locations(
                base_snap,
                target_snap,
                mode=request.mode,
                live_revision=record["revision"],
                max_depth=request.max_depth,
                relationships=request.relationships,
            )
        base_bound, target_bound = _collect_bound_ids(result)
        stripped_base = _strip_snapshot_contents(base_snap)
        stripped_target = _strip_snapshot_contents(target_snap)
        pruned_base_locs = {sid: base_locs[sid] for sid in base_bound if sid in base_locs}
        pruned_target_locs = {
            sid: target_locs[sid] for sid in target_bound if sid in target_locs
        }
        est_bytes = _estimate_entry_bytes(
            result,
            stripped_base,
            stripped_target,
            len(pruned_base_locs) + len(pruned_target_locs),
        )
        comparison_id = uuid.uuid4().hex
        entry = _StoredComparison(
            comparison_id=comparison_id,
            project=request.project,
            mode=request.mode,
            created_at=time.monotonic(),
            base_snapshot=stripped_base,
            target_snapshot=stripped_target,
            result=result,
            base_locs=pruned_base_locs,
            target_locs=pruned_target_locs,
            bound_ids_base=base_bound,
            bound_ids_target=target_bound,
            indexed_root=record["root_path"],
            estimated_bytes=est_bytes,
        )
        self._store(entry)
        logger.info(
            "git_comparison_created",
            project=request.project,
            mode=request.mode,
            comparison_id=comparison_id,
            symbols_changed=len(result.symbol_changes),
            edges_changed=len(result.relationship_changes),
        )
        return self._paginate(
            entry,
            int(self._ttl_seconds),
            limit=request.limit,
            offset=request.offset,
            evidence_limit=request.evidence_limit,
            evidence_offset=request.evidence_offset,
        )

    async def _verify_working_tree_still_matches(
        self, client: Neo4jClient, entry: _StoredComparison
    ) -> None:
        record = await resolve_project_record(client, entry.project)
        root_path: Path = record["root_path"]
        live_revision: int = record["revision"]
        expected_digest = entry.target_snapshot.manifest_digest

        def _check() -> None:
            deadline = time.monotonic() + self._limits.timeout_seconds
            ctx = _inspect_git_context_sync(
                entry.project, root_path, live_revision, deadline=deadline
            )
            verify_working_tree_digest_sync(
                ctx,
                expected_digest,
                limits=self._limits,
                deadline=deadline,
            )

        await asyncio.to_thread(_check)

    def _paginate(
        self,
        entry: _StoredComparison,
        expires_in_seconds: int,
        *,
        limit: int,
        offset: int,
        evidence_limit: int | None = None,
        evidence_offset: int = 0,
    ) -> GitCompareResponse:
        res = entry.result
        end = offset + limit
        eff_ev_limit = evidence_limit if evidence_limit is not None else limit
        ev_end = evidence_offset + eff_ev_limit
        syms = res.symbol_changes[offset:end]
        rels = res.relationship_changes[offset:end]
        unres = res.unresolved_changes[offset:end]
        paged_impacts: list[SymbolImpactSideEvaluation] = []
        for imp in res.impact_results[offset:end]:
            paged_incoming = imp.incoming[evidence_offset:ev_end]
            paged_outgoing = imp.outgoing[evidence_offset:ev_end]
            paged_tests = imp.affected_tests[evidence_offset:ev_end]
            paged_impacts.append(
                imp.model_copy(
                    update={
                        "incoming": paged_incoming,
                        "outgoing": paged_outgoing,
                        "affected_tests": paged_tests,
                        "total_incoming": imp.total_incoming,
                        "total_outgoing": imp.total_outgoing,
                        "total_affected_tests": imp.total_affected_tests,
                        "has_more_incoming": ev_end < imp.total_incoming,
                        "has_more_outgoing": ev_end < imp.total_outgoing,
                        "has_more_affected_tests": ev_end < imp.total_affected_tests,
                        "partial": imp.partial,
                    }
                )
            )
        has_more_evidence = any(
            imp.has_more_incoming or imp.has_more_outgoing or imp.has_more_affected_tests
            for imp in paged_impacts
        )

        return GitCompareResponse(
            comparison_id=entry.comparison_id,
            expires_in_seconds=expires_in_seconds,
            project=res.project,
            mode=res.mode,
            live_revision=res.live_revision,
            base=res.base,
            target=res.target,
            max_depth=res.max_depth,
            relationships=res.relationships,
            semantics=res.semantics,
            detection_method=res.detection_method,
            heuristic_rule=res.heuristic_rule,
            disclaimer=res.disclaimer,
            limitations=res.limitations,
            parent_change_policy=res.parent_change_policy,
            limits=GitLimitsInfo(
                max_files=self._limits.max_files,
                max_file_bytes=self._limits.max_file_bytes,
                max_total_bytes=self._limits.max_total_bytes,
                timeout_seconds=self._limits.timeout_seconds,
                max_cached_comparisons=self._max_entries,
                ttl_seconds=int(self._ttl_seconds),
                page_limit_max=MAX_PAGE_LIMIT,
            ),
            summary=res.summary,
            symbol_changes=syms,
            relationship_changes=rels,
            unresolved_changes=unres,
            impact_results=paged_impacts,
            total_symbol_changes=len(res.symbol_changes),
            total_relationship_changes=len(res.relationship_changes),
            total_unresolved_changes=len(res.unresolved_changes),
            total_impact_results=len(res.impact_results),
            has_more_symbols=end < len(res.symbol_changes),
            has_more_relationships=end < len(res.relationship_changes),
            has_more_unresolved=end < len(res.unresolved_changes),
            has_more_impact=end < len(res.impact_results),
            has_more_impact_evidence=has_more_evidence,
            limit=limit,
            offset=offset,
            evidence_limit=eff_ev_limit,
            evidence_offset=evidence_offset,
            truncated=res.truncated,
            partial=res.partial,
        )

    async def read_bound_source(
        self,
        client: Neo4jClient,
        request: GitSourceRequest,
    ) -> GitSourceExcerptResponse:
        entry = self._lookup(request.comparison_id, request.project)

        if "::" not in request.node_id or extract_project_key(request.node_id) != entry.project:
            raise GitCompareError(
                400,
                "wrong_project",
                f"Node '{request.node_id}' does not belong to project '{entry.project}'",
                project=entry.project,
            )

        bound_set = (
            entry.bound_ids_base if request.side == "base" else entry.bound_ids_target
        )
        if request.node_id not in bound_set:
            raise GitCompareError(
                404,
                "not_found",
                "Symbol is not bound to the selected comparison side",
                node_id=request.node_id,
                side=request.side,
            )

        locs = entry.base_locs if request.side == "base" else entry.target_locs
        snapshot = entry.base_snapshot if request.side == "base" else entry.target_snapshot
        sym_loc = locs.get(request.node_id)
        if sym_loc is None or sym_loc.location is None:
            raise GitCompareError(
                422,
                "unsupported",
                "This symbol has no source range on the selected side",
                node_id=request.node_id,
                side=request.side,
            )

        file_entry = snapshot.files.get(sym_loc.relative_path)
        if file_entry is None:
            raise GitCompareError(
                404,
                "object_missing",
                "Source file is missing from the comparison snapshot",
                node_id=request.node_id,
                side=request.side,
            )

        if request.side == "target" and entry.mode == "working_tree":
            await self._verify_working_tree_still_matches(client, entry)
            record = await resolve_project_record(client, entry.project)
            if entry.indexed_root is not None and record["root_path"] != entry.indexed_root:
                self._entries.pop(entry.comparison_id, None)
                raise GitCompareError(
                    409,
                    "comparison_expired",
                    "Project checkout relocated since this comparison ran; refresh the comparison",
                    retryable=True,
                )
            try:
                data = await _read_indexed_file(
                    str(record["root_path"]), sym_loc.relative_path, request.node_id
                )
            except SourceError as exc:
                raise GitCompareError(exc.status_code, exc.code, exc.message, **exc.extra) from None
            if hashlib.sha256(data).hexdigest() != file_entry.content_hash:
                raise GitCompareError(
                    409,
                    "working_tree_changed",
                    "Working tree changed since this comparison ran; refresh the comparison",
                    retryable=True,
                )
        else:
            commit_sha = snapshot.endpoint.commit_sha
            repo_root = snapshot.repo_root
            if not commit_sha or repo_root is None:
                raise GitCompareError(
                    404,
                    "object_missing",
                    "Historical commit is missing from the comparison snapshot",
                )

            def _read_blob() -> bytes:
                deadline = time.monotonic() + self._limits.timeout_seconds
                return read_committed_blob_sync(
                    repo_root,
                    snapshot.repo_relative_prefix,
                    commit_sha=commit_sha,
                    relative_path=sym_loc.relative_path,
                    blob_oid=file_entry.blob_oid,
                    expected_hash=file_entry.content_hash,
                    limits=self._limits,
                    deadline=deadline,
                )

            data = await asyncio.to_thread(_read_blob)

        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise GitCompareError(
                422,
                "unsupported",
                "Source encoding is not supported",
                node_id=request.node_id,
            ) from None

        loc = sym_loc.location
        if not 0 <= loc.start_byte <= loc.end_byte <= len(data):
            raise GitCompareError(
                422,
                "unsupported",
                "Stored source range does not match the snapshot bytes",
                node_id=request.node_id,
            )

        try:
            excerpt_start, excerpt_end = _fit_excerpt(
                data, loc.start_byte, loc.end_byte, request.context_lines, request.node_id
            )
            data[loc.start_byte : loc.end_byte].decode("utf-8")
            text = data[excerpt_start:excerpt_end].decode("utf-8")
        except SourceError as exc:
            raise GitCompareError(exc.status_code, exc.code, exc.message, **exc.extra) from None
        except UnicodeDecodeError:
            raise GitCompareError(
                422,
                "unsupported",
                "Stored source range does not match the snapshot bytes",
                node_id=request.node_id,
            ) from None

        definition = SourceRangeModel(
            start_line=loc.start_line,
            start_column=loc.start_column,
            end_line=loc.end_line,
            end_column=loc.end_column,
            start_byte=loc.start_byte,
            end_byte=loc.end_byte,
        )
        excerpt = _range_at(data, excerpt_start, excerpt_end)
        logger.info(
            "git_source_excerpt",
            project=entry.project,
            comparison_id=entry.comparison_id,
            side=request.side,
            relative_path=sym_loc.relative_path,
        )
        return GitSourceExcerptResponse(
            comparison_id=entry.comparison_id,
            project=entry.project,
            side=request.side,
            snapshot_id=snapshot.endpoint.resolved,
            node_id=request.node_id,
            relative_path=sym_loc.relative_path,
            content_hash=file_entry.content_hash,
            definition=definition,
            excerpt=excerpt,
            text=text,
            selection_start=loc.start_byte - excerpt_start,
            selection_end=loc.end_byte - excerpt_start,
        )


_git_comparison_service = GitComparisonService()


def get_git_comparison_service() -> GitComparisonService:
    """Return the process-wide GitComparisonService singleton."""
    return _git_comparison_service


# Keep unused SourceExcerptResponse imported only if needed by callers; verify clean exports.
__all__ = [
    "COMPARISON_TTL_SECONDS",
    "DEFAULT_PAGE_LIMIT",
    "MAX_CACHED_COMPARISONS",
    "MAX_PAGE_LIMIT",
    "GitBranchRefModel",
    "GitCompareRequest",
    "GitCompareResponse",
    "GitComparisonService",
    "GitLimitsInfo",
    "GitRefsResponse",
    "GitSourceExcerptResponse",
    "GitSourceRequest",
    "SourceExcerptResponse",
    "get_git_comparison_service",
]
