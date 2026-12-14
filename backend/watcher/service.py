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
from pathlib import Path

from graph_db.neo4j_client import Neo4jClient
from utils.config import get_settings
from utils.logger import LoggerMixin
from watcher.file_watcher import FileWatcher


class WatchService(LoggerMixin):
    """Manages per-project file watchers and routes events to indexing."""

    def __init__(self) -> None:
        self._watchers: dict[str, FileWatcher] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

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
            except Exception as e:
                self.log.error(
                    "startup_catchup_failed", project=project_key, error=str(e)
                )

    async def _scan_project_changes(
        self, client: Neo4jClient, root: Path, project_key: str
    ) -> list[Path]:
        """Files whose on-disk content no longer matches the baseline."""
        import hashlib

        baselines = await client.get_module_baselines(project_key)
        changed: list[Path] = []
        for entry in baselines:
            rel = str(entry["id"]).removeprefix(f"{project_key}::")
            path = root / rel
            if not path.exists():
                changed.append(path)
                continue
            try:
                content = path.read_bytes()
            except OSError:
                continue
            if hashlib.sha256(content).hexdigest() != (entry.get("content_hash") or ""):
                changed.append(path)
        return changed

    def stop_all(self) -> None:
        """Flush and stop every watcher (application shutdown)."""
        for watcher in self._watchers.values():
            try:
                watcher.stop()
            except Exception as e:
                self.log.warning("watcher_stop_failed", error=str(e))
        self._watchers.clear()

    @property
    def watched_roots(self) -> list[str]:
        """Roots with active watchers."""
        return sorted(self._watchers.keys())

    # -- event handling ----------------------------------------------------

    async def _on_changes(self, changes: list[tuple[Path, str]]) -> None:
        """Apply a debounced batch of file changes and broadcast.

        Paths are routed to their owning projects; each project's batch
        commits (and broadcasts) independently.
        """
        # Import lazily: api.routes.graph imports this module at startup.
        from api.dependencies import get_neo4j_client
        from api.routes.graph import apply_file_changes

        client = get_neo4j_client()
        if client is None:
            self.log.warning("watch_event_skipped_no_db", count=len(changes))
            return

        paths = [path for path, _change_type in changes]
        try:
            results = await apply_file_changes(paths, client)
        except Exception as e:
            self.log.error("watch_update_failed", error=str(e), files=len(paths))
            return

        if not results:
            return

        # Broadcast only after each project's transaction committed.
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


# Single process-wide instance (watchers are per-project).
watch_service = WatchService()


def get_watch_service() -> WatchService:
    """Return the process-wide watch service."""
    return watch_service
