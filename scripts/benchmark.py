#!/usr/bin/env python3
"""
NeuroCode Benchmark Script.

Performance benchmarks for parsing and graph operations.
Requires Python 3.11+.

Usage:
    python scripts/benchmark.py /path/to/python/project
"""

import argparse
import asyncio
import statistics
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

# Add backend to path
sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))

from graph_db.neo4j_client import Neo4jClient
from merkle.hash_calculator import HashCalculator
from parser.models import ModuleInfo, PackageInfo, Relationship
from parser.project_parser import ProjectParser
from utils.logger import configure_logging, get_logger

configure_logging()
logger = get_logger("benchmark")

T = TypeVar("T")


def benchmark(name: str, func: Callable[[], T], iterations: int = 5) -> tuple[T, dict[str, Any]]:
    """
    Benchmark a function.

    Returns:
        Tuple of (result, stats)
    """
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    times: list[float] = []
    result: T | None = None

    for _i in range(iterations):
        start = time.perf_counter()
        result = func()
        elapsed = time.perf_counter() - start
        times.append(elapsed * 1000)  # Convert to ms

    stats: dict[str, Any] = {
        "name": name,
        "iterations": iterations,
        "min_ms": min(times),
        "max_ms": max(times),
        "mean_ms": statistics.mean(times),
        "median_ms": statistics.median(times),
        "stdev_ms": statistics.stdev(times) if len(times) > 1 else 0.0,
    }

    assert result is not None
    return result, stats


async def benchmark_async(
    name: str, func: Callable[[], Awaitable[T]], iterations: int = 5
) -> tuple[T, dict[str, Any]]:
    """Async version of benchmark."""
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    times: list[float] = []
    result: T | None = None

    for _i in range(iterations):
        start = time.perf_counter()
        result = await func()
        elapsed = time.perf_counter() - start
        times.append(elapsed * 1000)

    stats: dict[str, Any] = {
        "name": name,
        "iterations": iterations,
        "min_ms": min(times),
        "max_ms": max(times),
        "mean_ms": statistics.mean(times),
        "median_ms": statistics.median(times),
        "stdev_ms": statistics.stdev(times) if len(times) > 1 else 0.0,
    }

    assert result is not None
    return result, stats


def print_stats(stats: dict[str, Any]) -> None:
    """Print benchmark statistics."""
    print(f"\n  {stats['name']}:")
    print(f"    Mean:   {stats['mean_ms']:.2f}ms")
    print(f"    Median: {stats['median_ms']:.2f}ms")
    print(f"    Min:    {stats['min_ms']:.2f}ms")
    print(f"    Max:    {stats['max_ms']:.2f}ms")
    if stats["stdev_ms"] > 0:
        print(f"    StdDev: {stats['stdev_ms']:.2f}ms")


async def run_benchmarks(codebase_path: Path) -> None:
    """Run all benchmarks."""
    print("\n=== NeuroCode Benchmarks ===")
    print(f"Codebase: {codebase_path}")

    # Find Python files
    python_files = list(codebase_path.rglob("*.py"))
    python_files = [f for f in python_files if "__pycache__" not in str(f)]
    print(f"Python files: {len(python_files)}")

    if not python_files:
        print("No Python files found!")
        return

    project_parser = ProjectParser(codebase_path)
    hasher = HashCalculator()

    # Benchmark: Single file parsing (canonical pipeline)
    sample_file = python_files[0]
    _, stats = benchmark(
        f"Parse single file ({sample_file.name})",
        lambda: project_parser.parse_source(sample_file),
    )
    print_stats(stats)

    # Benchmark: Sampled file parse (explicitly capped at 100 files)
    sample_limit = min(100, len(python_files))
    sample_errors: list[tuple[str, str]] = []

    def parse_sample() -> list[ModuleInfo]:
        modules: list[ModuleInfo] = []
        sample_errors.clear()
        project_parser.errors.clear()
        for f in python_files[:sample_limit]:
            try:
                mod = project_parser.parse_source(f)
                if project_parser.errors:
                    continue
                modules.append(mod)
            except Exception as exc:
                sample_errors.append((str(f), str(exc)))
                logger.error("sample_parse_failed", file=str(f), error=str(exc))
        for err in project_parser.errors:
            sample_errors.append((str(err), str(err)))
        return modules

    modules, stats = benchmark(
        f"Sample parse ({sample_limit} of {len(python_files)} files)",
        parse_sample,
        iterations=3,
    )
    print_stats(stats)
    if sample_errors:
        print(f"    STATUS: INCOMPLETE ({len(sample_errors)} failed file(s))")
        for path_str, err_msg in sample_errors[:5]:
            print(f"      - {path_str}: {err_msg}")
    else:
        files_per_sec = len(modules) / (stats["mean_ms"] / 1000)
        print(f"    Files/sec (sampled {sample_limit}/{len(python_files)}): {files_per_sec:.1f}")

    # Benchmark: Hash calculation
    if modules:
        sample_module = modules[0]
        _, stats = benchmark(
            "Hash single module",
            lambda: hasher.hash_tree(sample_module),
        )
        print_stats(stats)

        # Hash all modules
        _, stats = benchmark(
            "Hash all modules",
            lambda: [hasher.hash_tree(m) for m in modules],
            iterations=3,
        )
        print_stats(stats)

    # Benchmark: Relationship extraction (canonical ProjectParser pipeline)
    if len(modules) >= 2:
        def extract_canonical() -> tuple[list[PackageInfo], list[ModuleInfo], list[Relationship]]:
            project_parser = ProjectParser(codebase_path)
            return project_parser.ingest(modules)

        _, stats = benchmark(
            "Extract relationships (canonical)",
            extract_canonical,
            iterations=3,
        )
        print_stats(stats)
        _, _, rels = extract_canonical()
        print(f"    Relationships: {len(rels)}")

    # Benchmark: Neo4j operations (if available)
    print("\n  Neo4j Benchmarks:")
    client = Neo4jClient()
    try:
        await client.connect()

        # Root nodes query
        _, stats = await benchmark_async(
            "Get root nodes",
            client.get_root_nodes,
        )
        print_stats(stats)

        # Search query
        async def search() -> list[dict[str, Any]]:
            return await client.search_nodes("test", limit=50)

        _, stats = await benchmark_async("Search nodes", search)
        print_stats(stats)

        await client.close()

    except Exception as e:
        print(f"    Skipped (not connected): {e}")

    print("\n=== Benchmark Complete ===\n")
    if sample_errors:
        raise RuntimeError(
            f"Sample benchmark incomplete: {len(sample_errors)} file(s) failed to parse"
        )


def main() -> None:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Run NeuroCode performance benchmarks"
    )
    parser.add_argument(
        "path",
        type=Path,
        nargs="?",
        default=Path.cwd(),
        help="Path to Python codebase to benchmark",
    )

    args = parser.parse_args()

    if not args.path.exists():
        print(f"Error: Path does not exist: {args.path}")
        sys.exit(1)

    try:
        asyncio.run(run_benchmarks(args.path))
    except KeyboardInterrupt:
        print("\nCancelled by user")
        sys.exit(1)
    except Exception as exc:
        print(f"\nBenchmark failed: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
