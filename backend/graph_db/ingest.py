"""
Project ingestion orchestration shared by the CLI scripts and the REST API.

Full ingestion is a *reconciliation*, not a blind merge: entities that no
longer exist in the parsed project (deleted files, removed symbols,
removed packages, obsolete relationships) are removed in the same
transaction that stores the new graph, so a reindexed project equals a
fresh index exactly.

Safety rules:
- Deletions are scoped to the project's ``project_key::`` ID prefix, so
  unrelated projects are never touched.
- An obsolete module/package is only deleted when its file/directory no
  longer exists on disk; a path that still exists means parsing failed
  for it and the stored graph must be preserved.
- The revision only advances when the graph actually changed.
- Everything commits in one transaction; a failure leaves the previous
  graph intact.

Requires Python 3.11+.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from graph_db.neo4j_client import Neo4jClient
from merkle.hash_calculator import HashCalculator
from parser.models import (
    ClassInfo,
    FunctionInfo,
    ModuleInfo,
    PackageInfo,
    ProjectInfo,
    Relationship,
)


class IncompleteIngestionError(Exception):
    """
    Full ingestion or incremental update could not observe all required files.

    Raised when any source file failed to parse (typically a transient
    read failure during an editor save or filesystem interruption). The
    last committed graph, baseline and revision are preserved for every
    incomplete project: an incomplete parse must never drive writes or
    reconciliation, because obsolete-entity cleanup would treat
    readable-but-unobserved modules as deleted.

    When a multi-project update batch spans healthy and incomplete
    projects, ``committed_results`` carries the healthy projects that
    committed independently, while ``failed_projects`` and
    ``failed_batches`` identify the incomplete projects for retry.
    """

    def __init__(
        self,
        failed_paths: list[str],
        *,
        committed_results: list[Any] | None = None,
        failed_projects: dict[str, list[str]] | None = None,
        failed_batches: dict[str, list[Path]] | None = None,
    ) -> None:
        self.failed_paths = failed_paths
        self.committed_results: list[Any] = list(committed_results or [])
        self.failed_projects: dict[str, list[str]] = dict(failed_projects or {})
        self.failed_batches: dict[str, list[Path]] = dict(failed_batches or {})
        super().__init__(
            "ingestion incomplete; no graph changes were applied "
            f"({len(failed_paths)} file(s) failed to parse)"
        )


@dataclass(slots=True)
class IngestStats:
    """Outcome of one reconciled full ingestion."""

    nodes_created: int = 0
    relationships_created: int = 0
    modules_deleted: int = 0
    packages_deleted: int = 0
    symbols_deleted: int = 0
    edges_deleted: int = 0
    revision: int = 0
    changed: bool = False
    relocated: bool = False
    previous_root: str | None = None
    notes: list[str] = field(default_factory=list)


def _normalize_root(path_val: str | Path) -> str:
    try:
        return str(Path(path_val).expanduser().resolve())
    except OSError:
        return str(path_val)


def _invalidate_git_cache(project_id: str) -> None:
    try:
        from graph_db.git_service import get_git_comparison_service

        get_git_comparison_service().invalidate_project(project_id)
    except Exception:
        pass


def is_package_dir(directory: Path) -> bool:
    """A directory is a package only while it contains __init__.py.

    Namespace packages (PEP 420) are not modeled: removing a directory's
    initializer demotes its modules to plain root modules, matching what
    a clean index of the same tree produces.
    """
    return directory.is_dir() and (directory / "__init__.py").exists()


def module_symbol_ids(module: ModuleInfo) -> list[str]:
    """All symbol node IDs defined under a module (recursive)."""

    def walk_function(func: FunctionInfo) -> list[str]:
        ids = [func.id]
        for nested in func.nested_functions:
            ids.extend(walk_function(nested))
        return ids

    def walk_class(cls: ClassInfo) -> list[str]:
        ids = [cls.id]
        for method in cls.methods:
            ids.extend(walk_function(method))
        for var in cls.class_variables:
            ids.append(var.id)
        for nested in cls.nested_classes:
            ids.extend(walk_class(nested))
        return ids

    ids: list[str] = []
    for cls in module.classes:
        ids.extend(walk_class(cls))
    for func in module.functions:
        ids.extend(walk_function(func))
    for var in module.variables:
        ids.append(var.id)
    return ids


def structural_contains_edges(
    modules: list[ModuleInfo],
) -> set[tuple[str, str, str]]:
    """CONTAINS edges that node creation writes in addition to the parser list.

    ``create_variable`` links a variable with CONTAINS. The parser list
    records that same link as DEFINES. Both stay in the database. Change
    detection has to expect the CONTAINS edge or every reindex deletes it
    and bumps the revision.
    """
    edges: set[tuple[str, str, str]] = set()

    def walk_function(parent_id: str, func: FunctionInfo) -> None:
        edges.add((parent_id, func.id, "CONTAINS"))
        for nested in func.nested_functions:
            walk_function(func.id, nested)

    def walk_class(parent_id: str, cls: ClassInfo) -> None:
        edges.add((parent_id, cls.id, "CONTAINS"))
        for method in cls.methods:
            walk_function(cls.id, method)
        for var in cls.all_variables:
            edges.add((cls.id, var.id, "CONTAINS"))
        for nested in cls.nested_classes:
            walk_class(cls.id, nested)

    for module in modules:
        for cls in module.classes:
            walk_class(module.id, cls)
        for func in module.functions:
            walk_function(module.id, func)
        for var in module.variables:
            edges.add((module.id, var.id, "CONTAINS"))
    return edges


_CHUNKED_MODULE_LIMIT = 2500
_CHUNKED_REL_LIMIT = 25000
_INGEST_MODULE_CHUNK = 2000
_INGEST_REL_CHUNK = 15000


async def store_project_index(
    client: Neo4jClient,
    project: ProjectInfo,
    packages: list[PackageInfo],
    modules: list[ModuleInfo],
    relationships: list[Relationship],
    root_dir: Path,
    parse_errors: list[str] | None = None,
) -> IngestStats:
    """
    Store a fully parsed project with project-scoped reconciliation.

    One transaction covers deletions, node/edge writes and the conditional
    revision bump for typical updates, so the graph and its indexing metadata
    stay consistent. Initial ingests exceeding Neo4j's per-transaction memory
    budget write bounded chunks with revision 0 and commit revision 1 only at
    completion, rolling back all project data on failure.

    Raises:
        IncompleteIngestionError: when ``parse_errors`` is non-empty —
            the repository could not be fully observed, so nothing is
            written and the last committed graph is preserved. Retry once
            the sources are readable again.
    """
    if parse_errors:
        raise IncompleteIngestionError(list(parse_errors))
    stats = IngestStats()
    prefix = f"{project.id}::"

    # Symbol/content hashes are persisted with the nodes (incremental
    # baseline).
    hasher = HashCalculator()
    for module in modules:
        hasher.hash_tree(module)

    # --- current stored state ------------------------------------------
    staging_loader = getattr(client, "get_project_staging_state", None)
    raw_state = await staging_loader(project.id) if callable(staging_loader) else None
    project_state: dict[str, Any] | None = (
        raw_state if isinstance(raw_state, dict) else None
    )
    old_baselines = {
        entry["id"]: entry for entry in await client.get_module_baselines(project.id)
    }
    old_module_ids = set(old_baselines.keys())
    old_package_ids = set(await client.list_package_ids(project.id))
    old_edges = set(await client.list_project_edges(project.id))
    if project_state is not None:
        is_published = bool(project_state.get("published", True))
        old_revision = int(project_state.get("revision") or 0) if is_published else 0
    else:
        old_revision_raw = await client.get_project_revision(project.id)
        old_revision = old_revision_raw if isinstance(old_revision_raw, int) else 0
        is_published = old_revision > 0

    new_module_ids = {m.id for m in modules}
    new_package_ids = {p.id for p in packages}
    new_edges = {
        (r.source_id, r.target_id, r.relationship_type.value.upper())
        for r in relationships
    } | structural_contains_edges(modules)

    # --- obsolete entities, guarded by on-disk existence ----------------
    obsolete_modules = sorted(
        module_id
        for module_id in old_module_ids - new_module_ids
        if not (root_dir / module_id.removeprefix(prefix)).exists()
    )
    kept_for_read_failure = (old_module_ids - new_module_ids) - set(obsolete_modules)
    if kept_for_read_failure:
        stats.notes.append(
            f"{len(kept_for_read_failure)} module(s) left in place; "
            "their files exist but parsing reported errors"
        )
    obsolete_packages = sorted(
        package_id
        for package_id in old_package_ids - new_package_ids
        if not is_package_dir(root_dir / package_id.removeprefix(prefix))
    )
    obsolete_edges = sorted(old_edges - new_edges)
    missing_edges = new_edges - old_edges

    # --- change detection for the revision ------------------------------
    changed = bool(obsolete_modules or obsolete_packages or obsolete_edges)
    if not changed:
        for module in modules:
            base = old_baselines.get(module.id)
            if base is None or (base.get("content_hash") or "") != module.content_hash:
                changed = True
                break
    if not changed:
        changed = old_module_ids != new_module_ids or old_package_ids != new_package_ids

    stored_root = str(project_state.get("root_path") or "") if project_state else ""
    relocated = bool(
        is_published
        and old_revision > 0
        and stored_root
        and _normalize_root(stored_root) != _normalize_root(project.root_path)
    )
    metadata_changed = bool(
        is_published
        and old_revision > 0
        and project_state is not None
        and (
            relocated
            or not stored_root
            or stored_root != str(project.root_path)
            or (project_state.get("name") or "") != project.name
            or project_state.get("remote_url") != project.remote_url
            or project_state.get("index_version") != project.index_version
        )
    )
    path_drift = bool(
        is_published
        and old_revision > 0
        and any(
            (old_baselines.get(module.id) or {}).get("path") != str(module.path)
            for module in modules
        )
    )
    stats.relocated = relocated
    stats.previous_root = stored_root or None

    # Unchanged same-root reindex fast-path: skip full graph merges unless ranges
    # are missing, edges are incomplete, or project root/metadata drifted.
    if (
        is_published
        and old_revision > 0
        and not changed
        and not missing_edges
        and not relocated
        and not metadata_changed
        and not path_drift
        and not await client.has_missing_source_ranges(project.id)
    ):
        stats.revision = old_revision
        stats.changed = False
        return stats

    if (
        is_published
        and old_revision > 0
        and not changed
        and not missing_edges
        and (relocated or metadata_changed or path_drift)
        and not await client.has_missing_source_ranges(project.id)
    ):
        async with client.graph_update():
            await client.create_project(project, initial_revision=old_revision, published=True)
            if (relocated or path_drift) and callable(
                getattr(client, "bulk_update_package_paths", None)
            ):
                await client.bulk_update_package_paths(packages)
            if (relocated or path_drift) and callable(
                getattr(client, "bulk_update_module_paths", None)
            ):
                await client.bulk_update_module_paths(modules)
            if relocated:
                stats.revision = await client.bump_revision(project.id)
                stats.changed = True
            else:
                stats.revision = old_revision
                stats.changed = False
        if relocated:
            _invalidate_git_cache(project.id)
        return stats

    root_package_ids = [p.id for p in packages if not p.parent_id]

    # Large fresh/unpublished ingest: keep within Neo4j's per-transaction memory budget
    # while holding published=false under a per-attempt staging token until completion.
    if (
        not is_published
        and old_revision == 0
        and (len(modules) > _CHUNKED_MODULE_LIMIT or len(relationships) > _CHUNKED_REL_LIMIT)
    ):
        staging_token = uuid4().hex
        try:
            async with client.graph_update():
                await client.claim_staging_project(project, staging_token)
            if old_module_ids or old_package_ids:
                await client.purge_unpublished_project_children(
                    project.id, staging_token
                )
            async with client.graph_update():
                await client.bulk_create_packages(packages)
                await client.link_project_roots(project.id, root_package_ids)
                await client.assert_staging_owner(project.id, staging_token)

            for i in range(0, len(modules), _INGEST_MODULE_CHUNK):
                async with client.graph_update():
                    stats.nodes_created += await client.bulk_create_nodes(
                        modules[i : i + _INGEST_MODULE_CHUNK]
                    )
                    await client.assert_staging_owner(project.id, staging_token)

            for i in range(0, len(relationships), _INGEST_REL_CHUNK):
                async with client.graph_update():
                    stats.relationships_created += await client.bulk_create_relationships(
                        relationships[i : i + _INGEST_REL_CHUNK]
                    )
                    await client.assert_staging_owner(project.id, staging_token)

            async with client.graph_update():
                stats.revision = await client.publish_staged_project(
                    project.id, staging_token
                )
        except BaseException:
            await client.cleanup_staged_project(project.id, staging_token)
            raise

        stats.changed = True
        return stats

    # --- one atomic transaction -----------------------------------------
    if not is_published:
        changed = True
    async with client.graph_update():
        await client.create_project(project)
        await client.bulk_create_packages(packages)
        await client.link_project_roots(project.id, root_package_ids)

        if obsolete_packages:
            stats.packages_deleted = await client.delete_packages_by_ids(
                obsolete_packages
            )
        if obsolete_modules:
            stats.modules_deleted = await client.delete_modules_by_ids(
                obsolete_modules
            )

        # Symbol reconciliation: only for already-existing modules whose content
        # actually changed, keeping fresh ingest and unchanged reindexes cheap.
        for module in modules:
            if module.id not in old_module_ids:
                continue
            base = old_baselines.get(module.id)
            content_changed = base is None or (
                (base.get("content_hash") or "") != module.content_hash
            )
            if not content_changed:
                continue
            stats.symbols_deleted += await client.reconcile_module_symbols(
                module.id, module_symbol_ids(module)
            )

        if obsolete_edges:
            stats.edges_deleted += await client.bulk_delete_edges(obsolete_edges)

        stats.nodes_created = await client.bulk_create_nodes(modules)
        stats.relationships_created = await client.bulk_create_relationships(
            relationships
        )

        if changed or relocated:
            if old_revision == 0:
                if project_state is not None and callable(
                    getattr(client, "set_project_revision", None)
                ):
                    stats.revision = await client.set_project_revision(project.id, 1)
                else:
                    stats.revision = 1
            else:
                stats.revision = await client.bump_revision(project.id)
        else:
            stats.revision = old_revision or await client.get_project_revision(
                project.id
            )

    stats.changed = changed or relocated
    if relocated:
        _invalidate_git_cache(project.id)
    return stats
