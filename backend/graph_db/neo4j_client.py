"""
NeuroCode Neo4j Client.

Async Neo4j driver wrapper with connection pooling and query caching.
Requires Python 3.11+.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from neo4j import AsyncDriver, AsyncGraphDatabase, AsyncSession, AsyncTransaction
from neo4j.exceptions import ServiceUnavailable, SessionExpired, TransientError

from graph_db.schema import GraphSchema
from parser.models import (
    ClassInfo,
    FunctionInfo,
    ModuleInfo,
    PackageInfo,
    ProjectInfo,
    Relationship,
    SourceLocation,
    VariableInfo,
)
from utils.config import get_settings
from utils.logger import LoggerMixin

_allowed_relationship_types = {
    "CONTAINS", "IMPORTS", "CALLS", "INSTANTIATES", "INHERITS",
    "DECORATES", "DEFINES", "USES", "RETURNS", "RAISES"
}

_MAX_RETRY_ATTEMPTS = 3
_INITIAL_RETRY_DELAY = 0.1
_MAX_ANCESTOR_DEPTH = 100


def _span_params(
    span: SourceLocation | None,
    *,
    module_id: str,
    relative_path: str,
) -> dict[str, Any]:
    """Persisted range. A missing span stays null instead of being guessed."""
    if span is None:
        return {
            "module_id": module_id or None,
            "relative_path": relative_path or None,
            "start_line": None,
            "start_column": None,
            "end_line": None,
            "end_column": None,
            "start_byte": None,
            "end_byte": None,
        }
    return {
        "module_id": module_id or None,
        "relative_path": relative_path or None,
        "start_line": span.line,
        "start_column": span.column,
        "end_line": span.end_line,
        "end_column": span.end_column,
        "start_byte": span.start_byte,
        "end_byte": span.end_byte,
    }


def _symbol_span(
    location: SourceLocation | None,
    span: SourceLocation | None,
) -> SourceLocation | None:
    """Decorators widen ``span``. Otherwise the definition location is stored."""
    return span if span is not None else location


class StaleReadError(Exception):
    """Queries in one attempt did not observe a single project revision.

    Neo4j community transactions are READ COMMITTED. A later statement in the
    same transaction can see a commit that landed after the transaction
    started, so a revision read and a following traversal can disagree.
    Callers discard the attempt and open a new transaction.
    """

    def __init__(self, project_key: str) -> None:
        self.project_key = project_key
        super().__init__(
            f"Project '{project_key}' revision changed during the read"
        )


def _validate_relationship_type(rel_type: str) -> str:
    """
    Validate and return relationship type name.

    Args:
        rel_type: Relationship type to validate

    Returns:
        Validated relationship type

    Raises:
        ValueError: If relationship type is not in whitelist
    """
    if rel_type not in _allowed_relationship_types:
        raise ValueError(f"Invalid relationship type: {rel_type}")
    return rel_type


class Neo4jClient(LoggerMixin):
    """
    Async Neo4j client with connection pooling and retry logic.

    Provides high-level methods for graph operations with
    automatic retry on transient failures.
    """

    _instances: set["Neo4jClient"] = set()

    def __init__(self) -> None:
        """Initialize the Neo4j client."""
        self._driver: AsyncDriver | None = None
        self._transaction: ContextVar[AsyncTransaction | None] = ContextVar(
            "graph_transaction", default=None
        )
        self._settings = get_settings().neo4j
        self._closed = False
        self._connection_time: float | None = None
        Neo4jClient._instances.add(self)

    @classmethod
    def get_active_instances(cls) -> set["Neo4jClient"]:
        """Get all active (non-closed) instances."""
        return {inst for inst in cls._instances if not inst._closed}

    @classmethod
    async def close_all(cls) -> None:
        """Close all active Neo4j client instances to prevent leaks."""
        from utils.logger import get_logger

        closed_count = 0
        for instance in list(cls._instances):
            if not instance._closed:
                await instance.close()
                closed_count += 1
        if closed_count > 0:
            get_logger("neo4j").info("closed_all_instances", count=closed_count)

    async def connect(self, timeout: float = 5.0) -> bool:
        """
        Establish connection to Neo4j asynchronously.

        Creates an async driver with connection pooling.
        Validates credentials before proceeding.

        Args:
            timeout: Connection timeout in seconds (default 5s)

        Returns:
            True if connection successful, False if failed gracefully

        Note:
            Does not raise on connection failure - caller should check return value
            and handle degraded mode appropriately.
        """
        if self._driver is not None:
            return True

        if not self._settings.uri or not self._settings.user:
            self.log.warning("neo4j_config_incomplete", uri=bool(self._settings.uri), user=bool(self._settings.user))
            return False

        if self._settings.password == "password" or self._settings.password == "":
            self.log.warning("neo4j_default_password")
            return False

        try:
            self._driver = AsyncGraphDatabase.driver(
                self._settings.uri,
                auth=(self._settings.user, self._settings.password),
                max_connection_pool_size=self._settings.max_connection_pool_size,
                connection_timeout=timeout,
            )

            # Verify connectivity with timeout
            await asyncio.wait_for(self._driver.verify_connectivity(), timeout=timeout)

            # Quick auth check
            async with self._driver.session(database=self._settings.database) as session:
                await asyncio.wait_for(session.run("RETURN 1 as test"), timeout=timeout)

            self.log.info(
                "neo4j_connected",
                uri=self._settings.uri,
                database=self._settings.database,
            )
            return True

        except TimeoutError:
            self.log.warning("neo4j_connection_timeout", timeout=timeout)
            if self._driver:
                await self._driver.close()
                self._driver = None
            return False
        except Exception as e:
            self.log.warning("neo4j_connection_failed", error=str(e))
            if self._driver:
                await self._driver.close()
                self._driver = None
            return False

    async def close(self) -> None:
        """Close the Neo4j connection and cleanup resources."""
        if self._closed:
            return

        self._closed = True
        Neo4jClient._instances.discard(self)

        if self._driver is not None:
            try:
                await self._driver.close()
            except Exception as e:
                self.log.warning("driver_close_error", error=str(e))
            self._driver = None

        self.log.info("neo4j_disconnected")

    def __del__(self) -> None:
        """Ensure instance is cleaned up when garbage collected."""
        if not self._closed:
            self._closed = True
            Neo4jClient._instances.discard(self)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """
        Get a Neo4j session with automatic cleanup.

        Yields:
            AsyncSession for executing queries
        """
        if self._driver is None:
            await self.connect()

        assert self._driver is not None
        session = self._driver.session(database=self._settings.database)
        try:
            yield session
        finally:
            await session.close()

    @asynccontextmanager
    async def graph_update(self) -> AsyncIterator[None]:
        """Commit node and edge changes together, isolated from concurrent readers."""
        async with self.session() as session:
            async with await session.begin_transaction(timeout=self._settings.query_timeout) as tx:
                token = self._transaction.set(tx)
                try:
                    yield
                    await tx.commit()
                finally:
                    self._transaction.reset(token)

    @asynccontextmanager
    async def graph_read(self) -> AsyncIterator[None]:
        """Run queries in one read transaction.

        This is not a frozen snapshot. Each statement sees the latest commit
        at the time that statement starts. Impact reads must compare the
        project revision before and after their graph queries via
        ``graph_read_checked``.
        """
        async with self.session() as session:
            async with await session.begin_transaction(timeout=self._settings.query_timeout) as tx:
                token = self._transaction.set(tx)
                try:
                    yield
                finally:
                    self._transaction.reset(token)

    @asynccontextmanager
    async def graph_read_checked(self, project_key: str) -> AsyncIterator[int]:
        """Yield the revision observed before graph work.

        Raises ``StaleReadError`` when the revision changes before the
        attempt finishes, including when a graph error such as a missing
        node races with that change. The in-progress result is discarded.
        A stable revision re-raises the original graph error unchanged.
        """
        async with self.graph_read():
            revision = await self.get_project_revision(project_key)
            try:
                yield revision
            except StaleReadError:
                raise
            except Exception as exc:
                if await self.get_project_revision(project_key) != revision:
                    raise StaleReadError(project_key) from exc
                raise
            else:
                if await self.get_project_revision(project_key) != revision:
                    raise StaleReadError(project_key)

    async def execute_query(
        self,
        query: str,
        parameters: dict[str, Any] | None = None,
        retries: int = 3,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """
        Execute a Cypher query with retry logic and timeout.

        Args:
            query: Cypher query string
            parameters: Query parameters
            retries: Number of retries on transient errors (default 3)
            timeout: Query timeout in seconds (default from settings)

        Returns:
            List of result records as dictionaries

        Raises:
            TimeoutError: If query execution exceeds timeout
            ServiceUnavailable: If all retries are exhausted
        """
        if timeout is None:
            timeout = self._settings.query_timeout

        tx = self._transaction.get()
        if tx is not None:
            result = await tx.run(query, parameters or {})
            return await result.data()

        last_error: Exception | None = None
        bounded_retries = min(retries, _MAX_RETRY_ATTEMPTS)

        for attempt in range(bounded_retries):
            try:
                async with self.session() as session:
                    result = await asyncio.wait_for(
                        session.run(query, parameters or {}),
                        timeout=timeout
                    )
                    records = await result.data()
                    return records

            except TimeoutError:
                self.log.warning(
                    "query_timeout",
                    attempt=attempt + 1,
                    max_attempts=bounded_retries,
                    query=query[:100],
                    timeout=timeout,
                )
                raise

            except (ServiceUnavailable, SessionExpired, TransientError) as e:
                last_error = e
                delay = _INITIAL_RETRY_DELAY * (2 ** attempt)
                self.log.warning(
                    "query_retry",
                    attempt=attempt + 1,
                    max_attempts=bounded_retries,
                    error=str(e),
                    delay=delay,
                )
                await asyncio.sleep(delay)

            except Exception as e:
                self.log.error("query_failed", query=query[:100], error=str(e))
                raise

        if last_error:
            self.log.error(
                "query_retries_exhausted",
                attempts=bounded_retries,
                query=query[:100],
                error=str(last_error),
            )
            raise last_error
        return []

    async def execute_write(
        self,
        query: str,
        parameters: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """
        Execute a write query in a transaction.

        Args:
            query: Cypher query string
            parameters: Query parameters
            timeout: Query timeout in seconds (default from settings)

        Returns:
            Summary of the write operation

        Raises:
            TimeoutError: If query execution exceeds timeout
        """
        if timeout is None:
            timeout = self._settings.query_timeout

        try:
            async with self.session() as session:
                result = await asyncio.wait_for(
                    session.run(query, parameters or {}),
                    timeout=timeout
                )
                summary = await result.consume()
                return {
                    "nodes_created": summary.counters.nodes_created,
                    "nodes_deleted": summary.counters.nodes_deleted,
                    "relationships_created": summary.counters.relationships_created,
                    "relationships_deleted": summary.counters.relationships_deleted,
                    "properties_set": summary.counters.properties_set,
                }
        except TimeoutError:
            self.log.error("query_timeout_exceeded", query=query[:100], timeout=timeout)
            raise TimeoutError(f"Query execution exceeded {timeout} seconds")

    async def initialize_schema(self) -> None:
        """
        Initialize the graph schema with indexes and constraints.

        Safe to call multiple times (uses IF NOT EXISTS).
        Creates constraints and indexes in parallel for faster
        initialization. A containerized DBMS can still be completing
        internal startup after accepting connections; constraint
        creation is retried a bounded number of times for that window.

        Raises:
            RuntimeError: If critical schema initialization fails
                after retries
        """
        self.log.info("initializing_schema")

        last_error: RuntimeError | None = None
        for attempt in range(_MAX_RETRY_ATTEMPTS):
            try:
                await self._run_schema_statements()
                return
            except RuntimeError as e:
                last_error = e
                self.log.warning(
                    "schema_init_retry",
                    attempt=attempt + 1,
                    max_attempts=_MAX_RETRY_ATTEMPTS,
                    error=str(e),
                )
                await asyncio.sleep(_INITIAL_RETRY_DELAY * (2 ** attempt))

        self.log.error(
            "schema_initialization_failed_permanently",
            attempts=_MAX_RETRY_ATTEMPTS,
        )
        raise last_error if last_error else RuntimeError("schema init failed")

    async def _run_schema_statements(self) -> None:
        """Execute all schema DDL once (constraints must all succeed)."""
        constraint_stmts = GraphSchema.get_constraint_creation_statements()
        index_stmts = GraphSchema.get_index_creation_statements()

        # The two generators overlap (unique properties produce constraint
        # statements in both); deduplicate so identical DDL never races
        # against itself under the parallel gather below.
        seen: set[str] = set()
        deduped_constraints = [
            s for s in constraint_stmts if s not in seen
        ]
        for stmt in constraint_stmts:
            seen.add(stmt)
        constraint_set = set(deduped_constraints)
        deduped_indexes = [s for s in index_stmts if s not in constraint_set]

        constraint_errors: list[tuple[str, str]] = []
        index_errors: list[tuple[str, str]] = []

        async def create_constraint(stmt: str) -> tuple[str, str | None]:
            """Create a single constraint."""
            try:
                await self.execute_write(stmt)
                return (stmt, None)
            except Exception as e:
                error_msg = str(e)
                soft = (
                    "ConstraintAlreadyExists" in error_msg
                    or "EquivalentSchemaRuleAlreadyExists" in error_msg
                    or "already exists" in error_msg.lower()
                    or "Database not available" in error_msg
                    or "Enterprise Edition" in error_msg
                )
                if not soft:
                    return (stmt, error_msg)
                return (stmt, None)

        async def create_index(stmt: str) -> tuple[str, str | None]:
            """Create a single index."""
            try:
                await self.execute_write(stmt)
                return (stmt, None)
            except Exception as e:
                error_msg = str(e)
                if "IndexAlreadyExists" not in error_msg and "Database not available" not in error_msg:
                    return (stmt, error_msg)
                return (stmt, None)

        constraint_tasks = [create_constraint(stmt) for stmt in deduped_constraints]
        index_tasks = [create_index(stmt) for stmt in deduped_indexes]

        all_tasks = constraint_tasks + index_tasks
        results = await asyncio.gather(*all_tasks, return_exceptions=True)

        for result in results:
            if isinstance(result, BaseException):
                raise result
            stmt, error = result
            if error:
                if stmt in constraint_stmts:
                    constraint_errors.append((stmt, error))
                else:
                    index_errors.append((stmt, error))

        # Raise error if critical constraint creation failed
        if constraint_errors:
            self.log.error(
                "schema_initialization_failed",
                constraint_count=len(constraint_errors),
                index_count=len(index_errors),
            )
            raise RuntimeError(
                f"Failed to create {len(constraint_errors)} constraint(s). "
                f"Schema may be in inconsistent state."
            )

        # Log warning if indexes failed (non-critical)
        if index_errors:
            self.log.warning(
                "schema_index_issues",
                index_count=len(index_errors),
            )

        self.log.info("schema_initialized")

    async def clear_database(self) -> None:
        """
        Clear all nodes and relationships from the database.

        WARNING: This is destructive and cannot be undone.
        """
        self.log.warning("clearing_database")
        await self.execute_write("MATCH (n) DETACH DELETE n")
        self.log.info("database_cleared")

    # Node operations

    async def create_project(self, project: ProjectInfo) -> str:
        """
        Create (or refresh) a Project node.

        Root packages must be linked separately with ``link_project_roots``
        after they have been stored, so the CONTAINS edges exist only for
        packages that are actually in the graph.

        Args:
            project: ProjectInfo describing the indexed repository

        Returns:
            Node ID
        """
        query = """
        MERGE (proj:Project {id: $id})
        ON CREATE SET proj.revision = 1
        SET proj.name = $name,
            proj.root_path = $root_path,
            proj.remote_url = $remote_url,
            proj.index_version = $index_version,
            proj.last_indexed = datetime()
        RETURN proj.id as id
        """
        params = {
            "id": project.id,
            "name": project.name,
            "root_path": str(project.root_path),
            "remote_url": project.remote_url,
            "index_version": project.index_version,
        }
        result = await self.execute_query(query, params)
        return result[0]["id"] if result else project.id

    async def link_project_roots(
        self, project_key: str, root_package_ids: list[str]
    ) -> int:
        """
        Attach a project's root packages (idempotent MERGE).

        Must run after the packages have been stored. Returns the number
        of links (existing links are not double-counted).
        """
        if not root_package_ids:
            return 0
        query = """
        MATCH (proj:Project {id: $project_key})
        UNWIND $root_package_ids as pkg_id
        MATCH (p:Package {id: pkg_id})
        MERGE (proj)-[:CONTAINS]->(p)
        RETURN count(p) as linked
        """
        results = await self.execute_query(
            query,
            {"project_key": project_key, "root_package_ids": root_package_ids},
        )
        return results[0]["linked"] if results else 0

    async def link_package_children(self, package_id: str) -> int:
        """
        Attach a package's direct modules that are not yet contained.

        A module that existed before the package appeared (its directory
        gained an __init__.py) is adopted here; modules already linked
        are untouched (idempotent MERGE). Only modules directly inside
        the package directory are linked — deeper files belong to their
        own packages.

        Returns:
            Number of modules now linked to the package
        """
        query = """
        MATCH (p:Package {id: $package_id})
        MATCH (m:Module)
        WHERE m.id STARTS WITH $prefix
          AND NOT EXISTS { (:Package)-[:CONTAINS]->(m) }
          AND size([x IN split(substring(m.id, size($prefix)), '/') WHERE x <> '']) = 1
        MERGE (p)-[:CONTAINS]->(m)
        RETURN count(m) as linked
        """
        results = await self.execute_query(
            query,
            {"package_id": package_id, "prefix": f"{package_id}/"},
        )
        return results[0]["linked"] if results else 0

    async def list_projects(self) -> list[dict[str, Any]]:
        """List all indexed projects."""
        query = """
        MATCH (proj:Project)
        OPTIONAL MATCH (proj)-[:CONTAINS]->(root:Package)
        RETURN proj.id as id,
               proj.name as name,
               proj.root_path as root_path,
               proj.remote_url as remote_url,
               proj.index_version as index_version,
               coalesce(proj.revision, 0) as revision,
               toString(proj.last_indexed) as last_indexed,
               count(root) as root_count
        ORDER BY proj.name
        """
        return await self.execute_query(query)

    async def find_project_for_path(self, file_path: str) -> dict[str, Any] | None:
        """
        Find the deepest indexed project whose root contains ``file_path``.

        Used by incremental updates to recover the project identity after a
        restart (no in-memory session state).

        Returns:
            Project record (id, root_path, revision) or None
        """
        query = """
        MATCH (proj:Project)
        WHERE $file_path STARTS WITH proj.root_path + '/'
        RETURN proj.id as id,
               proj.root_path as root_path,
               coalesce(proj.revision, 0) as revision
        ORDER BY size(proj.root_path) DESC
        LIMIT 1
        """
        results = await self.execute_query(query, {"file_path": file_path})
        return results[0] if results else None

    async def get_module_baselines(self, project_key: str) -> list[dict[str, Any]]:
        """
        Load the persisted indexing baseline for a project.

        Returns one record per module: canonical ID, absolute path, raw file
        content hash, and the per-symbol merkle hashes keyed by qualified
        name. This is the restart/recovery source for incremental updates.

        Args:
            project_key: Project key (ID prefix)

        Returns:
            List of module baseline records
        """
        prefix = f"{project_key}::"
        query = """
        MATCH (m:Module)
        WHERE m.id STARTS WITH $prefix
        OPTIONAL MATCH (m)-[:CONTAINS*1..4]->(s)
        WHERE s.hash IS NOT NULL AND s.qualified_name IS NOT NULL
        WITH m, collect(DISTINCT [s.qualified_name, s.hash]) as symbol_pairs
        RETURN m.id as id,
               m.path as path,
               m.content_hash as content_hash,
               m.hash as hash,
               symbol_pairs
        ORDER BY m.id
        """
        results = await self.execute_query(query, {"prefix": prefix})
        return [
            {
                "id": r["id"],
                "path": r["path"],
                "content_hash": r.get("content_hash") or "",
                "hash": r.get("hash") or "",
                "symbol_hashes": {
                    pair[0]: pair[1] for pair in r.get("symbol_pairs") or []
                },
            }
            for r in results
        ]

    async def get_importers(
        self, project_key: str, module_ids: list[str], package_ids: list[str]
    ) -> list[str]:
        """
        Direct importers of the given modules/packages within a project.

        Covers all three import forms: module-level edges to changed
        modules, symbol-level edges whose target lives inside a changed
        module, and package imports (``import pkg``) which depend on the
        whole package subtree.

        Returns:
            List of importing module IDs (excluding the changed modules)
        """
        query = """
        MATCH (a:Module)-[:IMPORTS]->(t)
        WHERE a.id STARTS WITH $prefix
          AND (
            t.id IN $module_ids
            OR t.id IN $package_ids
            OR any(mid IN $module_ids WHERE t.id STARTS WITH mid + '::')
          )
        RETURN DISTINCT a.id as id
        ORDER BY id
        """
        results = await self.execute_query(
            query,
            {
                "prefix": f"{project_key}::",
                "module_ids": module_ids,
                "package_ids": package_ids,
            },
        )
        return [r["id"] for r in results]

    async def get_declaring_importers(
        self, project_key: str, targets: list[str]
    ) -> list[str]:
        """
        Modules of a project that declare any of the given dotted targets.

        Declarations persist for both resolved and unresolved imports, so a
        module that imports a not-yet-existing dependency is discovered
        here as soon as that dependency (module or symbol) appears.

        Args:
            project_key: Project key (ID prefix scope)
            targets: Dotted qualified names of the newly available
                modules (a declaration matches when it equals a target
                or extends it: ``target == t or t STARTS WITH target + '.'``)

        Returns:
            Sorted list of declaring module IDs
        """
        if not targets:
            return []
        query = """
        MATCH (m:Module)
        WHERE m.id STARTS WITH $prefix AND m.declared_imports IS NOT NULL
        WITH m,
             [t IN m.declared_imports
              WHERE any(q IN $targets WHERE t = q OR t STARTS WITH q + '.')]
             as hits
        WHERE size(hits) > 0
        RETURN m.id as id
        ORDER BY id
        """
        results = await self.execute_query(
            query,
            {"prefix": f"{project_key}::", "targets": targets},
        )
        return [r["id"] for r in results]

    async def get_import_targets(
        self, project_key: str, module_ids: list[str]
    ) -> tuple[set[str], set[str]]:
        """
        Outgoing import targets of the given modules from stored edges.

        Returns:
            Tuple of (target module IDs, target package qualified names).
            Symbol-level targets are reduced to their owning module ID.
        """
        query = """
        MATCH (a:Module)-[:IMPORTS]->(t)
        WHERE a.id IN $module_ids
        RETURN DISTINCT t.id as id, labels(t) as labels, t.qualified_name as qn
        """
        results = await self.execute_query(query, {"module_ids": module_ids})
        module_targets: set[str] = set()
        package_names: set[str] = set()
        for r in results:
            if "Package" in (r["labels"] or []):
                if r["qn"]:
                    package_names.add(r["qn"])
            elif "Module" in (r["labels"] or []):
                module_targets.add(r["id"])
            else:
                # Symbol target: owning module is the id's first two
                # components (project key + relative path).
                parts = r["id"].split("::", 2)
                if len(parts) >= 2:
                    module_targets.add("::".join(parts[:2]))
        return module_targets, package_names

    async def find_modules_by_qualified_prefix(
        self, project_key: str, names: list[str]
    ) -> list[str]:
        """
        Modules of a project whose qualified name equals or lives under
        one of the given dotted names.

        ``names`` includes plain import paths (``import x.y`` binds the
        whole subtree) and package names whose ``__init__.py`` module must
        be present for re-export resolution.

        Returns:
            Sorted list of matching module IDs
        """
        if not names:
            return []
        query = """
        MATCH (m:Module)
        WHERE m.id STARTS WITH $prefix
          AND any(
            n IN $names
            WHERE m.qualified_name = n OR m.qualified_name STARTS WITH n + '.'
          )
        RETURN m.id as id
        ORDER BY id
        """
        results = await self.execute_query(
            query, {"prefix": f"{project_key}::", "names": names}
        )
        return [r["id"] for r in results]

    async def bump_revision(self, project_key: str) -> int:
        """
        Increment and return the project's graph revision.

        Must run inside the same transaction as the graph writes so the
        published revision only advances after a successful commit.
        """
        query = """
        MATCH (proj:Project {id: $project_key})
        SET proj.revision = coalesce(proj.revision, 0) + 1
        RETURN proj.revision as revision
        """
        results = await self.execute_query(query, {"project_key": project_key})
        return results[0]["revision"] if results else 0

    async def get_project_revision(self, project_key: str) -> int:
        """Current committed revision of a project (0 when unknown)."""
        results = await self.execute_query(
            "MATCH (proj:Project {id: $project_key}) "
            "RETURN coalesce(proj.revision, 0) as revision",
            {"project_key": project_key},
        )
        return results[0]["revision"] if results else 0

    async def list_module_ids(self, project_key: str) -> list[str]:
        """All module IDs stored for a project."""
        results = await self.execute_query(
            "MATCH (m:Module) WHERE m.id STARTS WITH $prefix RETURN m.id as id",
            {"prefix": f"{project_key}::"},
        )
        return [r["id"] for r in results]

    async def list_package_ids(self, project_key: str) -> list[str]:
        """All package IDs stored for a project."""
        results = await self.execute_query(
            "MATCH (p:Package) WHERE p.id STARTS WITH $prefix RETURN p.id as id",
            {"prefix": f"{project_key}::"},
        )
        return [r["id"] for r in results]

    async def list_project_edges(self, project_key: str) -> list[tuple[str, str, str]]:
        """All stored relationships with both endpoints in the project."""
        results = await self.execute_query(
            "MATCH (a)-[r]->(b) "
            "WHERE a.id STARTS WITH $prefix AND b.id STARTS WITH $prefix "
            "RETURN a.id as source, b.id as target, type(r) as rel_type",
            {"prefix": f"{project_key}::"},
        )
        return [(r["source"], r["target"], r["rel_type"]) for r in results]

    async def delete_modules_by_ids(self, module_ids: list[str]) -> int:
        """DETACH-delete modules, their symbol subtrees and relationships."""
        if not module_ids:
            return 0
        results = await self.execute_query(
            """
            UNWIND $ids as mid
            MATCH (m:Module {id: mid})
            OPTIONAL MATCH (m)-[:CONTAINS*0..]->(descendant)
            WITH collect(DISTINCT descendant) as nodes
            UNWIND nodes as node
            DETACH DELETE node
            RETURN count(node) as deleted
            """,
            {"ids": module_ids},
        )
        return results[0]["deleted"] if results else 0

    async def delete_packages_by_ids(self, package_ids: list[str]) -> int:
        """
        DETACH-delete packages by exact ID.

        Modules and symbols under a deleted package are reconciled
        separately through their own obsolete-module IDs; this removes the
        package nodes and their relationships.
        """
        if not package_ids:
            return 0
        results = await self.execute_query(
            "UNWIND $ids as pid MATCH (p:Package {id: pid}) "
            "DETACH DELETE p RETURN count(p) as deleted",
            {"ids": package_ids},
        )
        return results[0]["deleted"] if results else 0

    async def delete_edge(
        self, source_id: str, target_id: str, rel_type: str
    ) -> int:
        """Delete one relationship between two nodes by exact IDs."""
        safe_type = _validate_relationship_type(rel_type.upper())
        results = await self.execute_query(
            f"MATCH (a {{id: $source_id}})-[r:{safe_type}]->(b {{id: $target_id}}) "
            "DELETE r RETURN count(r) as deleted",
            {"source_id": source_id, "target_id": target_id},
        )
        return results[0]["deleted"] if results else 0

    async def reconcile_module_symbols(
        self, module_id: str, keep_symbol_ids: list[str]
    ) -> int:
        """
        Delete symbols under a module that are not in the keep list.

        Covers classes, methods, nested definitions and variables. The
        module node itself is preserved. Must run inside a transaction.
        """
        if not keep_symbol_ids and not await self._module_has_symbols(module_id):
            return 0
        results = await self.execute_query(
            """
            MATCH (m:Module {id: $module_id})-[:CONTAINS*1..4]->(s)
            WHERE NOT s.id IN $keep_ids
            DETACH DELETE s
            RETURN count(s) as deleted
            """,
            {"module_id": module_id, "keep_ids": keep_symbol_ids},
        )
        return results[0]["deleted"] if results else 0

    async def _module_has_symbols(self, module_id: str) -> bool:
        results = await self.execute_query(
            "MATCH (m:Module {id: $module_id})-[:CONTAINS*1..4]->(s) "
            "RETURN count(s) as total LIMIT 1",
            {"module_id": module_id},
        )
        return bool(results and results[0]["total"] > 0)

    async def create_package(self, package: PackageInfo) -> str:
        """
        Create a package node in the graph.

        Args:
            package: PackageInfo to create

        Returns:
            Node ID
        """
        query = """
        MERGE (p:Package {id: $id})
        SET p.path = $path,
            p.name = $name,
            p.qualified_name = $qualified_name,
            p.parent_id = $parent_id,
            p.docstring = $docstring
        RETURN p.id as id
        """
        params = {
            "id": package.id,
            "path": str(package.path),
            "name": package.name,
            "qualified_name": package.qualified_name,
            "parent_id": package.parent_id,
            "docstring": package.docstring,
        }
        result = await self.execute_query(query, params)
        return result[0]["id"] if result else package.id

    async def create_module(self, module: ModuleInfo) -> str:
        """
        Create a module node in the graph.

        Args:
            module: ModuleInfo to create

        Returns:
            Node ID
        """
        query = """
        MERGE (m:Module {id: $id})
        SET m.path = $path,
            m.name = $name,
            m.package = $package,
            m.qualified_name = $qualified_name,
            m.hash = $hash,
            m.content_hash = $content_hash,
            m.declared_imports = $declared_imports,
            m.lines_of_code = $lines_of_code,
            m.docstring = $docstring,
            m.last_modified = datetime(),
            m.module_id = $module_id,
            m.relative_path = $relative_path,
            m.start_line = $start_line,
            m.start_column = $start_column,
            m.end_line = $end_line,
            m.end_column = $end_column,
            m.start_byte = $start_byte,
            m.end_byte = $end_byte
        RETURN m.id as id
        """
        params = {
            "id": str(module.id),
            "path": str(module.path),
            "name": module.name,
            "package": module.package,
            "qualified_name": module.qualified_name,
            "hash": module.hash,
            "content_hash": module.content_hash,
            "declared_imports": module.declared_imports,
            "lines_of_code": module.lines_of_code,
            "docstring": module.docstring,
            **_span_params(
                module.location,
                module_id=module.id,
                relative_path=module.relative_path,
            ),
        }
        result = await self.execute_query(query, params)
        return result[0]["id"] if result else str(module.id)

    async def create_class(self, cls: ClassInfo, parent_id: str) -> str:
        """
        Create a class node and link to parent.

        Args:
            cls: ClassInfo to create
            parent_id: ID of parent node (module or class)

        Returns:
            Node ID
        """
        query = """
        MATCH (parent {id: $parent_id})
        MERGE (c:Class {id: $id})
        SET c.name = $name,
            c.qualified_name = $qualified_name,
            c.hash = $hash,
            c.is_abstract = $is_abstract,
            c.bases = $bases,
            c.line_number = $line_number,
            c.docstring = $docstring,
            c.module_id = $module_id,
            c.relative_path = $relative_path,
            c.start_line = $start_line,
            c.start_column = $start_column,
            c.end_line = $end_line,
            c.end_column = $end_column,
            c.start_byte = $start_byte,
            c.end_byte = $end_byte
        MERGE (parent)-[:CONTAINS]->(c)
        RETURN c.id as id
        """
        params = {
            "parent_id": parent_id,
            "id": str(cls.id),
            "name": cls.name,
            "qualified_name": cls.qualified_name,
            "hash": cls.hash,
            "is_abstract": cls.is_abstract,
            "bases": json.dumps(cls.bases),
            "line_number": cls.location.line if cls.location else None,
            "docstring": cls.docstring,
            **_span_params(
                _symbol_span(cls.location, cls.span),
                module_id=cls.module_id,
                relative_path=cls.relative_path,
            ),
        }
        result = await self.execute_query(query, params)
        return result[0]["id"] if result else str(cls.id)

    async def create_function(self, func: FunctionInfo, parent_id: str) -> str:
        """
        Create a function node and link to parent.

        Args:
            func: FunctionInfo to create
            parent_id: ID of parent node (module or class)

        Returns:
            Node ID
        """
        query = """
        MATCH (parent {id: $parent_id})
        MERGE (f:Function {id: $id})
        SET f.name = $name,
            f.qualified_name = $qualified_name,
            f.hash = $hash,
            f.is_async = $is_async,
            f.is_generator = $is_generator,
            f.is_method = $is_method,
            f.is_classmethod = $is_classmethod,
            f.is_staticmethod = $is_staticmethod,
            f.is_property = $is_property,
            f.parameters = $parameters,
            f.return_type = $return_type,
            f.complexity = $complexity,
            f.line_number = $line_number,
            f.docstring = $docstring,
            f.module_id = $module_id,
            f.relative_path = $relative_path,
            f.start_line = $start_line,
            f.start_column = $start_column,
            f.end_line = $end_line,
            f.end_column = $end_column,
            f.start_byte = $start_byte,
            f.end_byte = $end_byte
        MERGE (parent)-[:CONTAINS]->(f)
        RETURN f.id as id
        """
        params = {
            "parent_id": parent_id,
            "id": str(func.id),
            "name": func.name,
            "qualified_name": func.qualified_name,
            "hash": func.hash or func.body_hash,
            "is_async": func.is_async,
            "is_generator": func.is_generator,
            "is_method": func.is_method,
            "is_classmethod": func.is_classmethod,
            "is_staticmethod": func.is_staticmethod,
            "is_property": func.is_property,
            "parameters": json.dumps([p.as_dict for p in func.parameters]),
            "return_type": func.return_type,
            "complexity": func.complexity,
            "line_number": func.location.line if func.location else None,
            "docstring": func.docstring,
            **_span_params(
                _symbol_span(func.location, func.span),
                module_id=func.module_id,
                relative_path=func.relative_path,
            ),
        }
        result = await self.execute_query(query, params)
        return result[0]["id"] if result else str(func.id)

    async def create_variable(self, var: VariableInfo, parent_id: str) -> str:
        """
        Create a variable node and link to parent.

        Args:
            var: VariableInfo to create
            parent_id: ID of parent node

        Returns:
            Node ID
        """
        query = """
        MATCH (parent {id: $parent_id})
        MERGE (v:Variable {id: $id})
        SET v.name = $name,
            v.scope = $scope,
            v.type_hint = $type_hint,
            v.initial_value = $initial_value,
            v.is_constant = $is_constant,
            v.line_number = $line_number,
            v.module_id = $module_id,
            v.relative_path = $relative_path,
            v.start_line = $start_line,
            v.start_column = $start_column,
            v.end_line = $end_line,
            v.end_column = $end_column,
            v.start_byte = $start_byte,
            v.end_byte = $end_byte
        MERGE (parent)-[:CONTAINS]->(v)
        RETURN v.id as id
        """
        params = {
            "parent_id": parent_id,
            "id": str(var.id),
            "name": var.name,
            "scope": var.scope,
            "type_hint": var.type_hint,
            "initial_value": var.initial_value,
            "is_constant": var.is_constant,
            "line_number": var.location.line if var.location else None,
            **_span_params(
                var.location,
                module_id=var.module_id,
                relative_path=var.relative_path,
            ),
        }
        result = await self.execute_query(query, params)
        return result[0]["id"] if result else str(var.id)

    async def create_relationship(self, rel: Relationship) -> None:
        """
        Create a relationship between two nodes.

        Args:
            rel: Relationship to create

        Raises:
            ValueError: If relationship type is not valid
        """
        rel_type = _validate_relationship_type(rel.relationship_type.value.upper())

        query = f"""
        MATCH (source {{id: $source_id}})
        MATCH (target {{id: $target_id}})
        MERGE (source)-[r:{rel_type}]->(target)
        SET r += $properties
        """
        await self.execute_query(query, {
            "source_id": rel.source_id,
            "target_id": rel.target_id,
            "properties": rel.properties,
        })

    # Bulk operations

    async def bulk_create_packages(self, packages: list[PackageInfo]) -> int:
        """
        Bulk create package nodes.

        Args:
            packages: List of PackageInfo to create

        Returns:
            Number of packages created
        """
        for package in packages:
            await self.create_package(package)

        self.log.info("bulk_packages_created", count=len(packages))
        return len(packages)

    async def bulk_create_nodes(self, modules: list[ModuleInfo]) -> int:
        """
        Bulk create nodes from parsed modules.

        Args:
            modules: List of ModuleInfo to create

        Returns:
            Number of nodes created
        """
        total_created = 0

        for module in modules:
            await self.create_module(module)
            total_created += 1

            for cls in module.classes:
                await self._create_class_recursive(cls, str(module.id))
                total_created += 1 + len(cls.methods) + len(cls.all_variables)

            for func in module.functions:
                await self.create_function(func, str(module.id))
                total_created += 1
                total_created += await self._create_nested_functions(func)

            for var in module.variables:
                await self.create_variable(var, str(module.id))
                total_created += 1

        self.log.info("bulk_nodes_created", count=total_created)
        return total_created

    async def _create_nested_functions(self, func: FunctionInfo) -> int:
        """Recursively create functions defined inside ``func``."""
        created = 0
        for nested in func.nested_functions:
            await self.create_function(nested, str(func.id))
            created += 1
            created += await self._create_nested_functions(nested)
        return created

    async def _create_class_recursive(self, cls: ClassInfo, parent_id: str) -> None:
        """Recursively create a class and its members."""
        class_id = await self.create_class(cls, parent_id)

        for method in cls.methods:
            await self.create_function(method, class_id)
            await self._create_nested_functions(method)

        for var in cls.all_variables:
            await self.create_variable(var, class_id)

        for nested in cls.nested_classes:
            await self._create_class_recursive(nested, class_id)

    async def bulk_create_relationships(self, relationships: list[Relationship]) -> int:
        """
        Bulk create relationships.

        Args:
            relationships: List of Relationship to create

        Returns:
            Number of relationships created
        """
        for rel in relationships:
            await self.create_relationship(rel)

        self.log.info("bulk_relationships_created", count=len(relationships))
        return len(relationships)

    # Query operations

    async def get_root_nodes(self, project_id: str | None = None) -> list[dict[str, Any]]:
        """
        Get all root-level packages and top-level modules with child counts.

        Args:
            project_id: Optional project key. When given, only that
                project's roots are returned (matching on the
                ``project::`` ID prefix and the Project->CONTAINS links).

        Returns:
            List of package/module nodes with metadata
        """
        if project_id:
            prefix = f"{project_id}::"
            query = """
            // Project-scoped root packages
            MATCH (proj:Project {id: $project_id})-[:CONTAINS]->(p:Package)
            OPTIONAL MATCH (p)-[:CONTAINS]->(child)
            WITH p as node, count(child) as child_count, 'package' as node_type
            RETURN node.id as id,
                   node.name as name,
                   node.path as path,
                   node.qualified_name as qualified_name,
                   node.lines_of_code as lines_of_code,
                   node.docstring as docstring,
                   child_count,
                   node_type as type

            UNION ALL

            // Project-scoped orphan modules (not contained in any package)
            MATCH (m:Module)
            WHERE NOT EXISTS { (:Package)-[:CONTAINS]->(m) }
              AND m.id STARTS WITH $prefix
            OPTIONAL MATCH (m)-[:CONTAINS]->(child)
            WITH m as node, count(child) as child_count, 'module' as node_type
            RETURN node.id as id,
                   node.name as name,
                   node.path as path,
                   node.qualified_name as qualified_name,
                   node.lines_of_code as lines_of_code,
                   node.docstring as docstring,
                   child_count,
                   node_type as type

            ORDER BY type DESC, name
            """
            return await self.execute_query(
                query, {"project_id": project_id, "prefix": prefix}
            )

        query = """
        // Get root packages (packages without a parent package)
        MATCH (p:Package)
        WHERE p.parent_id = '' OR p.parent_id IS NULL
        OPTIONAL MATCH (p)-[:CONTAINS]->(child)
        WITH p as node, count(child) as child_count, 'package' as node_type
        RETURN node.id as id,
               node.name as name,
               node.path as path,
               node.qualified_name as qualified_name,
               node.lines_of_code as lines_of_code,
               node.docstring as docstring,
               child_count,
               node_type as type

        UNION ALL

        // Get orphan modules (modules not contained in any package)
        MATCH (m:Module)
        WHERE NOT EXISTS { (:Package)-[:CONTAINS]->(m) }
        OPTIONAL MATCH (m)-[:CONTAINS]->(child)
        WITH m as node, count(child) as child_count, 'module' as node_type
        RETURN node.id as id,
               node.name as name,
               node.path as path,
               node.qualified_name as qualified_name,
               node.lines_of_code as lines_of_code,
               node.docstring as docstring,
               child_count,
               node_type as type

        ORDER BY type DESC, name
        """
        return await self.execute_query(query)

    async def get_node_children(self, node_id: str) -> list[dict[str, Any]]:
        """
        Get immediate children of a node.

        Args:
            node_id: ID of the parent node

        Returns:
            List of child nodes with metadata
        """
        query = """
        MATCH (parent {id: $node_id})-[:CONTAINS]->(child)
        OPTIONAL MATCH (child)-[:CONTAINS]->(grandchild)
        WITH child, labels(child) as labels, count(grandchild) as child_count
        RETURN child.id as id,
               child.name as name,
               child.qualified_name as qualified_name,
               child.line_number as line_number,
               child.docstring as docstring,
               child_count,
               CASE
                   WHEN 'Package' IN labels THEN 'package'
                   WHEN 'Module' IN labels THEN 'module'
                   WHEN 'Class' IN labels THEN 'class'
                   WHEN 'Function' IN labels THEN 'function'
                   WHEN 'Variable' IN labels THEN 'variable'
                   ELSE 'unknown'
               END as type,
               child.is_async as is_async,
               child.is_method as is_method,
               child.is_abstract as is_abstract,
               child.complexity as complexity
        ORDER BY
            CASE
                WHEN 'Project' IN labels THEN -1
                WHEN 'Package' IN labels THEN 0
                WHEN 'Module' IN labels THEN 1
                WHEN 'Class' IN labels THEN 2
                WHEN 'Function' IN labels THEN 3
                WHEN 'Variable' IN labels THEN 4
                ELSE 5
            END,
            child.name, child.line_number
        """
        return await self.execute_query(query, {"node_id": node_id})

    async def get_node_ancestors(self, node_id: str) -> list[dict[str, Any]]:
        """
        Get path from root to this node (for breadcrumbs).

        Args:
            node_id: ID of the node

        Returns:
            List of ancestor nodes from root to parent
        """
        query = """
        MATCH path = (root)-[:CONTAINS*0..""" + str(_MAX_ANCESTOR_DEPTH) + """]->(node {id: $node_id})
        WHERE NOT ()-[:CONTAINS]->(root)
        UNWIND nodes(path) as ancestor
        WITH ancestor, labels(ancestor) as labels
        RETURN ancestor.id as id,
               ancestor.name as name,
               ancestor.qualified_name as qualified_name,
               CASE
                   WHEN 'Module' IN labels THEN 'module'
                   WHEN 'Class' IN labels THEN 'class'
                   WHEN 'Function' IN labels THEN 'function'
                   WHEN 'Variable' IN labels THEN 'variable'
                   ELSE 'unknown'
               END as type
        """
        return await self.execute_query(query, {"node_id": node_id})

    async def search_nodes(
        self, query_text: str, limit: int = 50, project_id: str | None = None
    ) -> list[dict[str, Any]]:
        """
        Full-text search across all node names.

        Args:
            query_text: Search query
            limit: Maximum results to return
            project_id: Optional project key; restricts results to nodes
                whose ID starts with ``project_id::``

        Returns:
            List of matching nodes with scores
        """
        # Escape special characters for Lucene query
        escaped = query_text.replace("~", "\\~").replace("*", "\\*")

        project_filter = ""
        params: dict[str, Any] = {"search_text": f"{escaped}~", "limit": limit}
        if project_id:
            project_filter = "WHERE node.id STARTS WITH $prefix"
            params["prefix"] = f"{project_id}::"

        query = f"""
        CALL db.index.fulltext.queryNodes('node_name_search', $search_text)
        YIELD node, score
        WITH node, score, labels(node) as labels
        {project_filter}
        RETURN node.id as id,
               node.name as name,
               node.qualified_name as qualified_name,
               node.line_number as line_number,
               score,
               CASE
                   WHEN 'Project' IN labels THEN 'project'
                   WHEN 'Module' IN labels THEN 'module'
                   WHEN 'Class' IN labels THEN 'class'
                   WHEN 'Function' IN labels THEN 'function'
                   WHEN 'Variable' IN labels THEN 'variable'
                   ELSE 'unknown'
               END as type
        ORDER BY score DESC
        LIMIT $limit
        """
        return await self.execute_query(query, params)

    async def get_node_references(self, node_id: str) -> list[dict[str, Any]]:
        """
        Get all nodes that reference or are referenced by this node.

        Args:
            node_id: ID of the node

        Returns:
            List of related nodes with relationship types
        """
        query = """
        MATCH (node {id: $node_id})-[r]-(related)
        WHERE NOT type(r) = 'CONTAINS'
        WITH related, type(r) as rel_type, labels(related) as labels,
             CASE WHEN startNode(r) = node THEN 'outgoing' ELSE 'incoming' END as direction
        RETURN related.id as id,
               related.name as name,
               related.qualified_name as qualified_name,
               rel_type,
               direction,
               CASE
                   WHEN 'Module' IN labels THEN 'module'
                   WHEN 'Class' IN labels THEN 'class'
                   WHEN 'Function' IN labels THEN 'function'
                   WHEN 'Variable' IN labels THEN 'variable'
                   ELSE 'unknown'
               END as type
        """
        return await self.execute_query(query, {"node_id": node_id})

    async def get_node_by_id(self, node_id: str) -> dict[str, Any] | None:
        """
        Get a node by its ID.

        Args:
            node_id: ID of the node

        Returns:
            Node data or None if not found
        """
        query = """
        MATCH (n {id: $node_id})
        WITH n, labels(n) as labels
        OPTIONAL MATCH (n)-[:CONTAINS]->(child)
        WITH n, labels, count(child) as child_count
        RETURN n as node,
               labels,
               child_count
        """
        result = await self.execute_query(query, {"node_id": node_id})
        if not result:
            return None

        record = result[0]
        node_data = dict(record["node"])
        node_data["labels"] = record["labels"]
        node_data["child_count"] = record["child_count"]
        return node_data

    async def clear_module_contents_by_id(self, module_id: str) -> None:
        """Retain the module and incoming links while replacing its symbols."""
        await self.execute_query(
            """
            MATCH (m:Module {id: $module_id})
            OPTIONAL MATCH (m)-[r:IMPORTS]->()
            DELETE r
            WITH DISTINCT m
            MATCH (m)-[:CONTAINS*1..]->(child)
            WITH DISTINCT child
            DETACH DELETE child
            """,
            {"module_id": module_id},
        )

    async def delete_module_by_id(self, module_id: str) -> int:
        """
        Delete a module (by canonical project-scoped ID) and its subtree.

        Canonical IDs are unique per project, so overlapping indexed roots
        sharing physical files cannot affect each other.

        Returns:
            Number of nodes deleted
        """
        query = """
        MATCH (m:Module {id: $module_id})
        OPTIONAL MATCH (m)-[:CONTAINS*0..]->(descendant)
        WITH collect(DISTINCT descendant) as nodes
        UNWIND nodes as node
        DETACH DELETE node
        RETURN count(node) as deleted_count
        """
        result = await self.execute_query(query, {"module_id": module_id})
        return result[0]["deleted_count"] if result else 0

    async def update_node_hash(self, node_id: str, new_hash: str) -> None:
        """
        Update the hash of a node (for Merkle tree updates).

        Args:
            node_id: ID of the node
            new_hash: New hash value
        """
        query = """
        MATCH (n {id: $node_id})
        SET n.hash = $hash
        """
        await self.execute_write(query, {"node_id": node_id, "hash": new_hash})

    async def expand_node(self, node_id: str) -> dict[str, Any]:
        """
        Get a node with all its outgoing connections for incremental loading.

        Returns the node, its direct children (via CONTAINS),
        and outgoing edges (CALLS, IMPORTS, INHERITS).

        Args:
            node_id: Hierarchical ID of the node to expand

        Returns:
            Dictionary containing:
            - node: The expanded node
            - children: Direct child nodes (via CONTAINS)
            - outgoing: Nodes connected via CALLS/IMPORTS/INHERITS
            - edges: Edge details
        """
        query = """
        MATCH (n {id: $node_id})
        WITH n, labels(n) as node_labels

        // Get children via CONTAINS with grandchild counts
        OPTIONAL MATCH (n)-[:CONTAINS]->(child)
        OPTIONAL MATCH (child)-[:CONTAINS]->(grandchild)
        WITH n, node_labels, child, count(grandchild) as grandchild_count
        WITH n, node_labels, collect({
            id: child.id,
            name: child.name,
            type: CASE
                WHEN 'Project' IN labels(child) THEN 'Project'
                WHEN 'Package' IN labels(child) THEN 'Package'
                WHEN 'Module' IN labels(child) THEN 'Module'
                WHEN 'Class' IN labels(child) THEN 'Class'
                WHEN 'Function' IN labels(child) THEN 'Function'
                WHEN 'Variable' IN labels(child) THEN 'Variable'
                ELSE head(labels(child))
            END,
            qualified_name: child.qualified_name,
            line_number: child.line_number,
            docstring: child.docstring,
            is_async: child.is_async,
            complexity: child.complexity,
            child_count: grandchild_count
        }) as children

        // Get outgoing relationships (CALLS, IMPORTS, INHERITS)
        OPTIONAL MATCH (n)-[r]->(target)
        WHERE type(r) IN ['CALLS', 'IMPORTS', 'INHERITS', 'INSTANTIATES']
        WITH n, node_labels, children, collect({
            target_id: target.id,
            target_name: target.name,
            target_type: CASE
                WHEN 'Project' IN labels(target) THEN 'Project'
                WHEN 'Package' IN labels(target) THEN 'Package'
                WHEN 'Module' IN labels(target) THEN 'Module'
                WHEN 'Class' IN labels(target) THEN 'Class'
                WHEN 'Function' IN labels(target) THEN 'Function'
                WHEN 'Variable' IN labels(target) THEN 'Variable'
                ELSE head(labels(target))
            END,
            edge_type: type(r),
            properties: properties(r)
        }) as outgoing

        RETURN n as node,
               node_labels as labels,
               [c IN children WHERE c.id IS NOT NULL] as children,
               [o IN outgoing WHERE o.target_id IS NOT NULL] as outgoing
        """
        result = await self.execute_query(query, {"node_id": node_id})

        if not result:
            return {"node": None, "children": [], "outgoing": [], "edges": []}

        record = result[0]
        node_data = dict(record["node"]) if record["node"] else {}
        node_data["labels"] = record["labels"]

        return {
            "node": node_data,
            "children": record["children"],
            "outgoing": record["outgoing"],
        }

    async def get_children_paginated(
        self,
        node_id: str,
        limit: int = 50,
        offset: int = 0,
        type_filter: str | None = None,
    ) -> dict[str, Any]:
        """
        Get paginated children of a node.

        Args:
            node_id: ID of the parent node
            limit: Maximum number of results
            offset: Number of results to skip
            type_filter: Optional filter by node type (package, module, class, function, variable)

        Returns:
            Dictionary containing:
            - children: List of child nodes
            - total: Total number of children
            - has_more: Whether there are more results
        """
        type_clause = ""
        if type_filter:
            type_map = {
                "package": "Package",
                "module": "Module",
                "class": "Class",
                "function": "Function",
                "variable": "Variable",
            }
            if type_filter.lower() in type_map:
                type_clause = f"AND '{type_map[type_filter.lower()]}' IN labels(child)"

        query = f"""
        MATCH (parent {{id: $node_id}})-[:CONTAINS]->(child)
        WHERE true {type_clause}
        WITH child, labels(child) as labels
        OPTIONAL MATCH (child)-[:CONTAINS]->(grandchild)
        WITH child, labels, count(grandchild) as child_count
        WITH collect({{
            id: child.id,
            name: child.name,
            qualified_name: child.qualified_name,
            line_number: child.line_number,
            docstring: child.docstring,
            child_count: child_count,
            type: CASE
                WHEN 'Package' IN labels THEN 'package'
                WHEN 'Module' IN labels THEN 'module'
                WHEN 'Class' IN labels THEN 'class'
                WHEN 'Function' IN labels THEN 'function'
                WHEN 'Variable' IN labels THEN 'variable'
                ELSE 'unknown'
            END,
            is_async: child.is_async,
            is_method: child.is_method,
            is_abstract: child.is_abstract,
            complexity: child.complexity
        }}) as all_children
        RETURN size(all_children) as total,
               all_children[$offset..$offset + $limit] as children
        """
        result = await self.execute_query(query, {
            "node_id": node_id,
            "limit": limit,
            "offset": offset
        })

        if not result:
            return {"children": [], "total": 0, "has_more": False}

        record = result[0]
        total = record["total"]
        children = record["children"]

        return {
            "children": children,
            "total": total,
            "has_more": offset + len(children) < total,
        }

    async def get_nodes_at_depth(
        self,
        root_id: str,
        depth: int = 1,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """
        Get all nodes at a specific depth from a root node.

        Args:
            root_id: ID of the root node (or empty for absolute root)
            depth: Depth level (1 = direct children, 2 = grandchildren, etc.)
            limit: Maximum number of results

        Returns:
            List of nodes at the specified depth
        """
        if root_id:
            query = """
            MATCH (root {id: $root_id})-[:CONTAINS*""" + str(depth) + """]->(node)
            WITH node, labels(node) as labels
            OPTIONAL MATCH (node)-[:CONTAINS]->(child)
            WITH node, labels, count(child) as child_count
            RETURN node.id as id,
                   node.name as name,
                   node.qualified_name as qualified_name,
                   node.docstring as docstring,
                   child_count,
                   CASE
                       WHEN 'Project' IN labels THEN 'project'
                       WHEN 'Package' IN labels THEN 'package'
                       WHEN 'Module' IN labels THEN 'module'
                       WHEN 'Class' IN labels THEN 'class'
                       WHEN 'Function' IN labels THEN 'function'
                       WHEN 'Variable' IN labels THEN 'variable'
                       ELSE 'unknown'
                   END as type
            LIMIT $limit
            """
            return await self.execute_query(query, {"root_id": root_id, "limit": limit})
        else:
            # Get root-level nodes if no root_id
            return await self.get_root_nodes()

    async def get_subtree(
        self,
        root_id: str,
        max_depth: int = 2,
        limit_per_level: int = 50,
    ) -> dict[str, Any]:
        """
        Get a subtree starting from a node up to a maximum depth.

        Useful for preloading visible portions of the tree.

        Args:
            root_id: ID of the root node
            max_depth: Maximum depth to traverse
            limit_per_level: Maximum children per node

        Returns:
            Dictionary containing the node and its nested children
        """
        query = """
        MATCH (root {id: $root_id})
        WITH root, labels(root) as root_labels
        OPTIONAL MATCH path = (root)-[:CONTAINS*1..""" + str(max_depth) + """]->(descendant)
        WITH root, root_labels, descendant, length(path) as depth, labels(descendant) as desc_labels
        WHERE depth IS NOT NULL
        WITH root, root_labels, collect({
            id: descendant.id,
            name: descendant.name,
            qualified_name: descendant.qualified_name,
            depth: depth,
            type: CASE
                WHEN 'Package' IN desc_labels THEN 'package'
                WHEN 'Module' IN desc_labels THEN 'module'
                WHEN 'Class' IN desc_labels THEN 'class'
                WHEN 'Function' IN desc_labels THEN 'function'
                WHEN 'Variable' IN desc_labels THEN 'variable'
                ELSE 'unknown'
            END,
            docstring: descendant.docstring,
            line_number: descendant.line_number
        }) as descendants
        RETURN root.id as id,
               root.name as name,
               CASE
                   WHEN 'Package' IN root_labels THEN 'package'
                   WHEN 'Module' IN root_labels THEN 'module'
                   WHEN 'Class' IN root_labels THEN 'class'
                   WHEN 'Function' IN root_labels THEN 'function'
                   ELSE 'unknown'
               END as type,
               descendants
        """
        result = await self.execute_query(query, {"root_id": root_id})

        if not result:
            return {"id": root_id, "name": "", "type": "unknown", "children": []}

        record = result[0]
        return {
            "id": record["id"],
            "name": record["name"],
            "type": record["type"],
            "descendants": record["descendants"],
        }

    async def get_node_connections(self, node_id: str) -> list[dict[str, Any]]:
        """
        Get all nodes that this node connects to (outgoing) and are connected from (incoming).

        Excludes CONTAINS relationships.

        Args:
            node_id: ID of the node

        Returns:
            List of connected nodes with edge information
        """
        query = """
        MATCH (n {id: $node_id})
        OPTIONAL MATCH (n)-[out]->(target)
        WHERE NOT type(out) IN ['CONTAINS']
        WITH n, collect({
            id: target.id,
            name: target.name,
            type: head(labels(target)),
            qualified_name: target.qualified_name,
            edge_type: type(out),
            direction: 'outgoing',
            line_number: target.line_number
        }) as outgoing

        OPTIONAL MATCH (source)-[inc]->(n)
        WHERE NOT type(inc) IN ['CONTAINS']
        WITH outgoing, collect({
            id: source.id,
            name: source.name,
            type: head(labels(source)),
            qualified_name: source.qualified_name,
            edge_type: type(inc),
            direction: 'incoming',
            line_number: source.line_number
        }) as incoming

        RETURN [c IN outgoing + incoming WHERE c.id IS NOT NULL] as connections
        """
        result = await self.execute_query(query, {"node_id": node_id})
        return result[0]["connections"] if result else []

    # ------------------------------------------------------------------
    # Impact analysis queries (bounded, project-scoped)
    # ------------------------------------------------------------------

    async def get_impact_node(self, node_id: str) -> dict[str, Any] | None:
        """Fetch basic node metadata needed for impact analysis validation."""
        query = """
        MATCH (n {id: $node_id})
        RETURN n.id AS id,
               n.name AS name,
               labels(n) AS labels,
               n.qualified_name AS qualified_name,
               n.path AS path,
               n.line_number AS line_number
        LIMIT 1
        """
        results = await self.execute_query(query, {"node_id": node_id})
        return results[0] if results else None

    async def get_structural_children_frontier(
        self,
        frontier_ids: list[str],
        project_key: str,
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        """Single-hop structural ownership edges (CONTAINS|DEFINES) within one project."""
        if not frontier_ids:
            return []
        query = """
        MATCH (parent)-[r:CONTAINS|DEFINES]->(child)
        WHERE parent.id IN $frontier_ids
          AND child.id STARTS WITH $prefix
        RETURN DISTINCT parent.id AS source_id,
               child.id AS target_id,
               type(r) AS rel_type,
               labels(child) AS labels
        ORDER BY source_id, target_id, rel_type
        LIMIT $limit
        """
        return await self.execute_query(
            query,
            {
                "frontier_ids": frontier_ids,
                "prefix": f"{project_key}::",
                "limit": limit,
            },
        )

    async def get_dependency_frontier(
        self,
        frontier_ids: list[str],
        visited_ids: list[str],
        project_key: str,
        rel_types: list[str],
        direction: str,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        """
        Single-hop bounded dependency expansion within a single project.

        Uses stored relationship directions:
        - ``incoming``: ``(neighbor)-[r]->(frontier)`` (dependents / callers)
        - ``outgoing``: ``(frontier)-[r]->(neighbor)`` (dependencies / callees)
        """
        if not frontier_ids or not rel_types:
            return []
        prefix = f"{project_key}::"
        if direction == "incoming":
            query = """
            MATCH (neighbor)-[r:CALLS|IMPORTS|INHERITS]->(target)
            WHERE target.id IN $frontier_ids
              AND neighbor.id STARTS WITH $prefix
              AND type(r) IN $rel_types
              AND NOT neighbor.id IN $visited_ids
            RETURN DISTINCT neighbor.id AS node_id,
                   neighbor.name AS name,
                   labels(neighbor) AS labels,
                   neighbor.qualified_name AS qualified_name,
                   neighbor.path AS path,
                   neighbor.line_number AS line_number,
                   neighbor.id AS source_id,
                   target.id AS target_id,
                   type(r) AS rel_type,
                   target.id AS via_id
            ORDER BY node_id, rel_type, via_id
            LIMIT $limit
            """
        elif direction == "outgoing":
            query = """
            MATCH (source)-[r:CALLS|IMPORTS|INHERITS]->(neighbor)
            WHERE source.id IN $frontier_ids
              AND neighbor.id STARTS WITH $prefix
              AND type(r) IN $rel_types
              AND NOT neighbor.id IN $visited_ids
            RETURN DISTINCT neighbor.id AS node_id,
                   neighbor.name AS name,
                   labels(neighbor) AS labels,
                   neighbor.qualified_name AS qualified_name,
                   neighbor.path AS path,
                   neighbor.line_number AS line_number,
                   source.id AS source_id,
                   neighbor.id AS target_id,
                   type(r) AS rel_type,
                   source.id AS via_id
            ORDER BY node_id, rel_type, via_id
            LIMIT $limit
            """
        else:
            raise ValueError(f"Unsupported traversal direction: {direction}")

        return await self.execute_query(
            query,
            {
                "frontier_ids": frontier_ids,
                "visited_ids": visited_ids,
                "prefix": prefix,
                "rel_types": rel_types,
                "limit": limit,
            },
        )

