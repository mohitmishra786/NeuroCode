"""
NeuroCode Streaming Project Parser.

Processes large codebases in chunks to prevent memory exhaustion while
preserving cross-chunk references: all chunks register into one shared
ProjectParser state and the linker runs once at the end.
Requires Python 3.11+.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path

from parser.models import ModuleInfo, PackageInfo, Relationship
from parser.project_parser import ProjectParser
from utils.config import get_settings
from utils.logger import LoggerMixin


class StreamingProjectParser(LoggerMixin):
    """
    Memory-efficient parser for large codebases.

    File parsing runs in bounded-parallel chunks (the expensive part),
    while registration and linking are centralized so relationships
    reference the whole project, not just the current chunk.
    """

    def __init__(self, root_path: Path, chunk_size: int = 100, project_key: str | None = None):
        """
        Initialize streaming parser.

        Args:
            root_path: Root directory of the Python project
            chunk_size: Number of files to process per chunk
            project_key: Optional explicit project key for ID scoping
        """
        self.root = root_path.resolve()
        self.chunk_size = chunk_size
        self._base_parser = ProjectParser(self.root, project_key=project_key)

        settings = get_settings()
        self._max_workers = settings.parser.max_workers

        # Streaming state
        self._total_files = 0
        self._processed_files = 0
        self._current_chunk: list[Path] = []

        # Results accumulated across chunks
        self._packages: list[PackageInfo] = []
        self._modules: list[ModuleInfo] = []
        self._relationships: list[Relationship] = []
        self._errors: list[str] = []

    async def _discover_files_async(self) -> list[Path]:
        """Discover files asynchronously using thread pool."""
        return await asyncio.to_thread(self._base_parser.discover_files)

    def _parse_chunk_sync(self, chunk_files: list[Path]) -> list[ModuleInfo]:
        """Parse one chunk of files (pure per-file parsing, thread-safe)."""
        modules: list[ModuleInfo] = []
        for file_path in chunk_files:
            try:
                modules.append(self._base_parser.parse_source(file_path))
            except Exception as e:
                error_msg = f"{file_path}: {e}"
                self._errors.append(error_msg)
                self.log.warning("parse_error", path=str(file_path), error=str(e))
        return modules

    async def parse_project_parallel(
        self,
    ) -> tuple[list[PackageInfo], list[ModuleInfo], list[Relationship], list[str]]:
        """
        Parse project with parallel file processing.

        Uses semaphore to limit concurrent chunks and thread pool for I/O.
        Cross-chunk references are preserved because every chunk registers
        into the same project symbol table before linking.

        Returns:
            Tuple of (packages, modules, relationships, errors)
        """
        self.log.info(
            "starting_parallel_parse",
            chunk_size=self.chunk_size,
            max_workers=self._max_workers,
        )

        all_files = await self._discover_files_async()
        all_files = sorted(all_files, key=lambda p: str(p))
        self._total_files = len(all_files)

        if not all_files:
            return [], [], [], []

        self._base_parser.discover_packages(all_files)

        chunks = [
            all_files[i:i + self.chunk_size]
            for i in range(0, self._total_files, self.chunk_size)
        ]

        semaphore = asyncio.Semaphore(self._max_workers)

        async def process_chunk(
            chunk_files: list[Path],
        ) -> tuple[list[ModuleInfo], int]:
            async with semaphore:
                chunk_modules = await asyncio.to_thread(self._parse_chunk_sync, chunk_files)
                return chunk_modules, len(chunk_files)

        tasks = [process_chunk(chunk) for chunk in chunks]
        for task in asyncio.as_completed(tasks):
            chunk_modules, file_count = await task
            # Registration is cheap and runs on the event loop thread;
            # parsing (the expensive part) stays in the worker thread.
            for module in chunk_modules:
                self._base_parser.register_module(module)
            self._processed_files += file_count

        self._packages, self._modules, self._relationships = self._base_parser.link()

        self.log.info(
            "parallel_parse_complete",
            total_files=self._total_files,
            total_errors=len(self._errors),
        )

        return self._packages, self._modules, self._relationships, self._errors

    def parse_project_streaming(
        self,
    ) -> Iterator[tuple[list[PackageInfo], list[ModuleInfo], list[Relationship], list[str]]]:
        """
        Parse project in chunks, yielding results for each chunk.

        Relationships are produced by the final link over all chunks, so
        per-chunk yields carry (packages, modules, relationships=[], errors)
        and the complete edge set is available from ``get_final_results``
        once the generator is exhausted.

        Yields:
            Tuple of (packages, modules, relationships, errors) for each chunk
        """
        all_files = self._base_parser.discover_files()
        all_files = sorted(all_files, key=lambda p: str(p))
        self._total_files = len(all_files)

        self.log.info(
            "starting_streaming_parse",
            total_files=self._total_files,
            chunk_size=self.chunk_size,
        )

        self._base_parser.discover_packages(all_files)

        for chunk_start in range(0, self._total_files, self.chunk_size):
            chunk_end = min(chunk_start + self.chunk_size, self._total_files)
            chunk_files = all_files[chunk_start:chunk_end]

            self.log.info(
                "processing_chunk",
                chunk_start=chunk_start,
                chunk_end=chunk_end,
                chunk_size=len(chunk_files),
            )

            chunk_modules = self._parse_chunk_sync(chunk_files)
            for module in chunk_modules:
                self._base_parser.register_module(module)
            self._processed_files += len(chunk_files)

            yield [], chunk_modules, [], []

        self._packages, self._modules, self._relationships = self._base_parser.link()

        self.log.info(
            "streaming_parse_complete",
            total_files=self._total_files,
            processed_files=self._processed_files,
            total_errors=len(self._errors),
        )

    def get_final_results(
        self,
    ) -> tuple[list[PackageInfo], list[ModuleInfo], list[Relationship], list[str]]:
        """
        Get accumulated results from all chunks.

        Returns:
            Tuple of (packages, modules, relationships, errors)
        """
        return self._packages, self._modules, self._relationships, self._errors

    def get_progress(self) -> dict[str, float]:
        """Get current parsing progress."""
        if self._total_files == 0:
            return {"progress": 0.0, "processed": 0, "total": 0}
        return {
            "progress": self._processed_files / self._total_files,
            "processed": self._processed_files,
            "total": self._total_files,
        }
