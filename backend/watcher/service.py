"""
NeuroCode Watch Service.

Connects file watchers to the incremental indexing flow: debounced file
events are applied through the same canonical update pipeline as
``POST /graph/update``, and a WebSocket notification with the committed
revision and affected module IDs is broadcast after each successful
commit.

Lifecycle:
- ``ensure_watching(root)`` starts (or keeps) a watcher for one project
  root. Called after successful ingestion.
- ``start_all_indexed(client)`` resumes watchers for every indexed
  project at application startup.
- ``stop_all()`` flushes and stops every watcher at shutdown.
Requires Python 3.11+.
"""

import asyncio
import weakref
from pathlib import Path
from typing import Any

from graph_db.ingest import IncompleteIngestionError
from graph_db.neo4j_client import Neo4jClient
from utils.config import get_settings
from utils.logger import LoggerMixin
from watcher.file_watcher import FileWatcher


class WatchService(LoggerMixin):
    """Manages per-project file watchers and routes events to indexing."""

    DEFAULT_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)

    def __init__(
        self,
        retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
    ) -> None:
        self._watchers: dict[str, FileWatcher] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._retry_delays = retry_delays
        self._retry_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_retry_paths: dict[str, set[Path]] = {}
        self._retry_attempts: dict[str, int] = {}
        self._exhausted_retries: dict[str, list[str]] = {}
        self._locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = weakref.WeakKeyDictionary()
        self._generation = 0

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    # -- lifecycle -------------------------------------------------------

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the running event loop for debouncer callbacks."""
        self._loop = loop

    def is_watching(self, root: Path) -> bool:
        key = str(root.resolve())
        watcher = self._watchers.get(key)
        return watcher is not None and watcher.is_running

    async def ensure_watching(self, root: Path) -> None:
        """Start a watcher for ``root`` if none is running."""
        settings = get_settings()
        if not settings.watcher.enabled:
            return
        key = str(root.resolve())
        existing = self._watchers.get(key)
        if existing is not None:
            if not existing.is_running:
                existing.start()
            return
        if not root.is_dir():
            return
        watcher = FileWatcher(
            root_path=root,
            on_change=self._on_changes,
            debounce_delay_ms=settings.watcher.debounce_delay_ms,
        )
        if self._loop is not None:
            watcher.set_event_loop(self._loop)
        watcher.start()
        self._watchers[key] = watcher
        self.log.info("watcher_started", root=key)

    async def sync_project_watcher(
        self,
        new_root: Path,
        client: Neo4jClient,
        *,
        old_root: str | Path | None = None,
        project_key: str | None = None,
    ) -> None:
        """Ensure watcher tracks ``new_root`` and retire ``old_root`` if orphaned."""
        if project_key:
            self._clear_retry_state(project_key)
        await self.ensure_watching(new_root)
        if not old_root:
            return
        try:
            old_key = str(Path(old_root).expanduser().resolve())
            new_key = str(new_root.resolve())
        except OSError:
            return
        if old_key == new_key:
            return
        watcher = self._watchers.get(old_key)
        if watcher is None:
            return
        try:
            projects = await client.list_projects()
        except Exception as e:
            self.log.warning("watcher_sync_list_failed", error=str(e))
            return
        still_used = any(
            str(Path(str(p.get("root_path", ""))).expanduser().resolve()) == old_key
            for p in projects
            if p.get("root_path")
        )
        if still_used:
            return
        self._watchers.pop(old_key, None)
        try:
            watcher.stop()
        except Exception as e:
            self.log.warning("watcher_stop_failed", root=old_key, error=str(e))
        self.log.info("watcher_retired_relocated_root", old_root=old_key, new_root=new_key)

    async def start_all_indexed(self, client: Neo4jClient) -> None:
        """Resume watchers for every project recorded in the database.

        Files that changed while the application was down produce no
        filesystem event, so each project is also scanned against its
        persisted baseline; differences flow through the normal
        incremental pipeline (and broadcast once committed).
        """
        try:
            projects = await client.list_projects()
        except Exception as e:
            self.log.warning("watcher_resume_failed", error=str(e))
            return
        for project in projects:
            root = Path(project.get("root_path", ""))
            if not root.is_dir():
                continue
            await self.ensure_watching(root)
        self.log.info("watchers_resumed", count=len(self._watchers))

        # Catch up on changes that happened while the process was down.
        from api.routes.graph import apply_file_changes

        for project in projects:
            root = Path(project.get("root_path", ""))
            project_key = str(project.get("id", ""))
            if not root.is_dir() or not project_key:
                continue
            try:
                changed = await self._scan_project_changes(
                    client, root, project_key
                )
            except Exception as e:
                self.log.warning(
                    "startup_scan_failed", project=project_key, error=str(e)
                )
                continue
            if not changed:
                continue
            self.log.info(
                "startup_scan_found_changes", project=project_key, count=len(changed)
            )
            try:
                await apply_file_changes(changed, client)
            except IncompleteIngestionError as e:
                self.log.warning(
                    "startup_catchup_incomplete",
                    project=project_key,
                    failed=len(e.failed_paths),
                )
                self._schedule_retry(
                    project_key,
                    e.failed_batches.get(project_key, changed),
                    e.failed_projects.get(project_key, e.failed_paths),
                    client,
                    self._generation,
                )
            except Exception as e:
                self.log.error(
                    "startup_catchup_failed", project=project_key, error=str(e)
                )

    async def _scan_project_changes(
        self, client: Neo4jClient, root: Path, project_key: str
    ) -> list[Path]:
        """Files whose on-disk content no longer matches the baseline."""
        import hashlib

        fast_loader = getattr(client, "get_module_content_hashes", None)
        if callable(fast_loader):
            baselines = await fast_loader(project_key)
        else:
            baselines = await client.get_module_baselines(project_key)

        prefix = f"{project_key}::"

        def _diff_disk() -> list[Path]:
            changed: list[Path] = []
            for entry in baselines:
                rel = str(entry["id"]).removeprefix(prefix)
                path = root / rel
                if not path.exists():
                    changed.append(path)
                    continue
                try:
                    content = path.read_bytes()
                except OSError:
                    # Transient read failure during startup scan: include the path
                    # so incremental catch-up can detect/retry recovery safely.
                    changed.append(path)
                    continue
                if hashlib.sha256(content).hexdigest() != (entry.get("content_hash") or ""):
                    changed.append(path)
            return changed

        return await asyncio.to_thread(_diff_disk)

    def stop_all(self) -> None:
        """Flush and stop every watcher and cancel pending retries (shutdown)."""
        self._generation += 1
        for watcher in self._watchers.values():
            try:
                watcher.stop()
            except Exception as e:
                self.log.warning("watcher_stop_failed", error=str(e))
        self._watchers.clear()
        for task in self._retry_tasks.values():
            if not task.done():
                task.cancel()
        self._retry_tasks.clear()
        self._pending_retry_paths.clear()
        self._retry_attempts.clear()
        self._exhausted_retries.clear()

    @property
    def watched_roots(self) -> list[str]:
        """Roots with active watchers."""
        return sorted(self._watchers.keys())

    @property
    def pending_retry_count(self) -> int:
        """Number of projects currently queued for retry."""
        return len(self._pending_retry_paths)

    @property
    def exhausted_retries(self) -> dict[str, list[str]]:
        """Per-project failed paths after bounded retry exhaustion."""
        return {k: list(v) for k, v in self._exhausted_retries.items()}

    def _clear_retry_state(self, project_key: str) -> None:
        task = self._retry_tasks.pop(project_key, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self._pending_retry_paths.pop(project_key, None)
        self._retry_attempts.pop(project_key, None)
        self._exhausted_retries.pop(project_key, None)

    def _schedule_retry(
        self,
        project_key: str,
        batch_paths: list[Path],
        failed_paths: list[str],
        client: Neo4jClient,
        gen: int,
    ) -> None:
        if gen != self._generation:
            return
        pending = self._pending_retry_paths.setdefault(project_key, set())
        pending.update(batch_paths)
        attempt = self._retry_attempts.get(project_key, 0)
        if attempt >= len(self._retry_delays):
            self._pending_retry_paths.pop(project_key, None)
            self._retry_attempts.pop(project_key, None)
            self._retry_tasks.pop(project_key, None)
            self._exhausted_retries[project_key] = list(failed_paths)
            self.log.error(
                "watch_retry_exhausted",
                project=project_key,
                attempts=attempt,
                failed_paths=failed_paths,
            )
            return

        delay = self._retry_delays[attempt]
        self._retry_attempts[project_key] = attempt + 1
        existing = self._retry_tasks.get(project_key)
        if (
            existing is not None
            and not existing.done()
            and existing is not asyncio.current_task()
        ):
            existing.cancel()
        self._retry_tasks[project_key] = asyncio.create_task(
            self._run_retry(project_key, delay, client, gen)
        )

    async def _run_retry(
        self,
        project_key: str,
        delay: float,
        client: Neo4jClient,
        gen: int,
    ) -> None:
        from api.routes.graph import apply_file_changes

        try:
            await asyncio.sleep(delay)
            async with self._get_lock():
                if gen != self._generation:
                    return
                retry_paths = sorted(
                    self._pending_retry_paths.get(project_key, set()),
                    key=str,
                )
                if not retry_paths:
                    self._retry_tasks.pop(project_key, None)
                    return
                try:
                    results = await apply_file_changes(retry_paths, client)
                except IncompleteIngestionError as e:
                    if gen != self._generation:
                        return
                    await self._broadcast_results(e.committed_results)
                    failed_paths = e.failed_projects.get(project_key, e.failed_paths)
                    batch = e.failed_batches.get(project_key, retry_paths)
                    self._schedule_retry(project_key, batch, failed_paths, client, gen)
                    return
                except Exception as e:
                    self.log.error(
                        "watch_retry_failed", project=project_key, error=str(e)
                    )
                    self._schedule_retry(
                        project_key,
                        retry_paths,
                        [str(p) for p in retry_paths],
                        client,
                        gen,
                    )
                    return

                self._clear_retry_state(project_key)
                if gen == self._generation:
                    await self._broadcast_results(results)
        except asyncio.CancelledError:
            return

    async def _broadcast_results(
        self, results: list[tuple[str, Any, list[str]]]
    ) -> None:
        if not results:
            return
        from api.routes.websocket import broadcast_graph_update

        for project_key, response, affected in results:
            await broadcast_graph_update(
                project=project_key,
                added=response.nodes_added,
                modified=response.nodes_modified,
                removed=response.nodes_removed,
                affected_modules=affected,
                revision=response.revision,
            )

    # -- event handling ----------------------------------------------------

    async def _on_changes(self, changes: list[tuple[Path, str]]) -> None:
        """Apply a debounced batch of file changes and broadcast.

        Paths are routed to their owning projects; each project's batch
        commits (and broadcasts) independently. Transient incomplete
        failures schedule bounded per-project retries without requiring
        another filesystem event.
        """
        # Import lazily: api.routes.graph imports this module at startup.
        from api.dependencies import get_neo4j_client
        from api.routes.graph import apply_file_changes

        async with self._get_lock():
            gen = self._generation
            client = get_neo4j_client()
            if client is None:
                self.log.warning("watch_event_skipped_no_db", count=len(changes))
                return

            raw_paths = list(dict.fromkeys(path for path, _change_type in changes))
            if not raw_paths:
                return

            merged_paths: list[Path] = list(raw_paths)
            seen_paths: set[Path] = set(raw_paths)
            touched_projects: set[str] = set()
            for path in raw_paths:
                try:
                    resolved = str(path.resolve())
                except OSError:
                    resolved = str(path)
                state = await client.find_project_for_path(resolved)
                if state is None:
                    continue
                pkey = str(state["id"])
                touched_projects.add(pkey)
                task = self._retry_tasks.pop(pkey, None)
                if task is not None and not task.done():
                    task.cancel()
                for pending_path in self._pending_retry_paths.get(pkey, set()):
                    if pending_path not in seen_paths:
                        seen_paths.add(pending_path)
                        merged_paths.append(pending_path)

            try:
                results = await apply_file_changes(merged_paths, client)
            except IncompleteIngestionError as e:
                if gen != self._generation:
                    return
                for project_key, _resp, _affected in e.committed_results:
                    self._clear_retry_state(project_key)
                for pkey in touched_projects - set(e.failed_projects):
                    self._clear_retry_state(pkey)
                await self._broadcast_results(e.committed_results)
                for pkey, batch_paths in e.failed_batches.items():
                    self._schedule_retry(
                        pkey,
                        batch_paths,
                        e.failed_projects.get(pkey, e.failed_paths),
                        client,
                        gen,
                    )
                return
            except Exception as e:
                self.log.error("watch_update_failed", error=str(e), files=len(merged_paths))
                return

            for project_key, _resp, _affected in results:
                self._clear_retry_state(project_key)
            for pkey in touched_projects:
                self._clear_retry_state(pkey)

            if gen == self._generation:
                await self._broadcast_results(results)


# Single process-wide instance (watchers are per-project).
watch_service = WatchService()


def get_watch_service() -> WatchService:
    """Return the process-wide watch service."""
    return watch_service
