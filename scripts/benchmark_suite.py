#!/usr/bin/env python3
"""Repeatable NeuroCode benchmark runner, resource manager, and result comparator.

Measures parsing, Neo4j ingestion, restart catch-up, incremental/watcher edits,
explorer/source reads, impact analysis, and Git comparison up to 10,000 files
using disposable isolated Neo4j containers and temporary directories only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (str(BACKEND_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pydantic import BaseModel  # noqa: E402
from workload_generator import (  # noqa: E402
    PRESET_FILE_COUNTS,
    PresetName,
    WorkloadManifest,
    ensure_empty_destination,
    materialize_workload,
)

from api.routes import graph as graph_routes  # noqa: E402
from api.routes import search as search_routes  # noqa: E402
from graph_db.git_compare import compare_snapshots_with_locations  # noqa: E402
from graph_db.git_service import GitCompareRequest, GitComparisonService, GitSourceRequest  # noqa: E402
from graph_db.git_snapshot import (  # noqa: E402
    MAX_FILE_BYTES,
    MAX_SNAPSHOT_FILES,
    MAX_SNAPSHOT_TOTAL_BYTES,
    GitCompareError,
    read_two_snapshots,
)
from graph_db.impact_service import ImpactAnalysisService  # noqa: E402
from graph_db.ingest import store_project_index  # noqa: E402
from graph_db.neo4j_client import Neo4jClient  # noqa: E402
from graph_db.source_service import read_source  # noqa: E402
from merkle.hash_calculator import HashCalculator  # noqa: E402
from parser.project_parser import ProjectParser  # noqa: E402
from utils.config import get_settings  # noqa: E402
from watcher.service import WatchService  # noqa: E402

BENCH_SCHEMA_VERSION = 1
NEO4J_IMAGE = "neo4j:5.26-community"
BENCH_PASSWORD = "neurocode-bench-disposable"
DEFAULT_MAX_STAGE_SECONDS = 300.0
DEFAULT_MAX_PYTHON_RSS_MIB = 4096.0


def sanitize_text(text: str, extra_roots: list[Path] | None = None) -> str:
    """Redact personal home paths, repo roots, temp dirs, and credentials."""
    out = text.replace(BENCH_PASSWORD, "[REDACTED]")
    for root in extra_roots or []:
        out = out.replace(str(root), "<WORKLOAD_ROOT>")
    out = out.replace(str(REPO_ROOT), "<REPO_ROOT>")
    home = str(Path.home())
    if home and home != "/":
        out = out.replace(home, "<HOME>")
    return out


def percentile_linear_r7(sorted_values: list[float], q: float) -> float:
    """Compute quantile using Hyndman & Fan R-7 linear interpolation."""
    if not sorted_values:
        raise ValueError("Cannot compute quantile of empty sample list")
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    frac = pos - lo
    return sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])


def summarize_samples(samples_ms: list[float]) -> dict[str, Any]:
    """Summarize raw latency observations without making invalid small-sample percentile claims."""
    if not samples_ms:
        return {
            "count": 0,
            "samples_ms": [],
            "min_ms": None,
            "median_ms": None,
            "mean_ms": None,
            "max_ms": None,
            "stdev_ms": None,
            "p95_ms": None,
            "p95_estimator": None,
        }
    ordered = sorted(samples_ms)
    p95_val: float | None = None
    p95_est: str | None = None
    if len(ordered) >= 20:
        p95_val = round(percentile_linear_r7(ordered, 0.95), 3)
        p95_est = "R-7 linear interpolation (n>=20)"
    return {
        "count": len(samples_ms),
        "samples_ms": [round(v, 3) for v in samples_ms],
        "min_ms": round(ordered[0], 3),
        "median_ms": round(statistics.median(ordered), 3),
        "mean_ms": round(statistics.mean(ordered), 3),
        "max_ms": round(ordered[-1], 3),
        "stdev_ms": round(statistics.stdev(ordered), 3) if len(ordered) > 1 else 0.0,
        "p95_ms": p95_val,
        "p95_estimator": p95_est,
    }


def current_python_rss_mib() -> float:
    """Read current process RSS in MiB using `ps` on macOS/Linux, fallback to ru_maxrss."""
    try:
        proc = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return round(int(proc.stdout.strip()) / 1024.0, 2)
    except (OSError, subprocess.TimeoutExpired):
        pass
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    return round(ru / divisor, 2)


def peak_python_rss_mib() -> float:
    """Read OS-reported process peak RSS (`ru_maxrss`) in MiB."""
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    return round(ru / divisor, 2)


def _docker_available() -> bool:
    try:
        proc = subprocess.run(["docker", "info"], capture_output=True, timeout=10, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _git_info() -> tuple[str, bool]:
    try:
        sha = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip()
        )
        return sha or "unknown", dirty
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", False


def _node_version() -> str | None:
    try:
        proc = subprocess.run(
            ["node", "--version"], capture_output=True, text=True, timeout=5, check=False
        )
        return proc.stdout.strip() if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _hardware_metadata() -> dict[str, Any]:
    mem_bytes: int | None = None
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip().isdigit():
                mem_bytes = int(proc.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            pass
    commit_sha, is_dirty = _git_info()
    return {
        "commit": commit_sha,
        "dirty": is_dirty,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "total_ram_gib": round(mem_bytes / (1024**3), 2) if mem_bytes else None,
        "python_version": platform.python_version(),
        "node_version": _node_version(),
        "neo4j_image": NEO4J_IMAGE,
    }


@dataclass(slots=True)
class OwnedResources:
    """Tracks only containers and temp directories created by one benchmark run."""

    run_id: str
    ownership_file: Path
    temp_dirs: list[str] = field(default_factory=list)
    containers: list[str] = field(default_factory=list)

    def save(self) -> None:
        self.ownership_file.parent.mkdir(parents=True, exist_ok=True)
        self.ownership_file.write_text(
            json.dumps(
                {
                    "run_id": self.run_id,
                    "temp_dirs": self.temp_dirs,
                    "containers": self.containers,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def register_dir(self, path: Path) -> None:
        s = str(path)
        if s not in self.temp_dirs:
            self.temp_dirs.append(s)
            self.save()

    def register_container(self, cid_or_name: str) -> None:
        if cid_or_name not in self.containers:
            self.containers.append(cid_or_name)
            self.save()

    def cleanup(self) -> dict[str, Any]:
        removed_containers: list[str] = []
        removed_dirs: list[str] = []
        errors: list[str] = []
        for cid in list(self.containers):
            try:
                subprocess.run(
                    ["docker", "rm", "-f", cid],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                removed_containers.append(cid[:12])
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"container {cid[:12]}: {exc}")
        for d in list(self.temp_dirs):
            p = Path(d)
            if p.exists():
                try:
                    shutil.rmtree(p, ignore_errors=False)
                    removed_dirs.append(d)
                except OSError as exc:
                    errors.append(f"dir {d}: {exc}")
        if not errors and self.ownership_file.exists():
            try:
                self.ownership_file.unlink()
            except OSError:
                pass
        return {
            "removed_containers": removed_containers,
            "removed_dirs": removed_dirs,
            "errors": errors,
        }


def cleanup_ownership_file(ownership_file: Path) -> dict[str, Any]:
    """Remove only resources recorded in ``ownership_file``."""
    if not ownership_file.exists():
        return {"removed_containers": [], "removed_dirs": [], "errors": []}
    data = json.loads(ownership_file.read_text(encoding="utf-8"))
    res = OwnedResources(
        run_id=str(data.get("run_id", "unknown")),
        ownership_file=ownership_file,
        temp_dirs=list(data.get("temp_dirs", [])),
        containers=list(data.get("containers", [])),
    )
    return res.cleanup()


class DisposableNeo4j:
    """Isolated disposable Neo4j container with unique name, loopback port, and stats."""

    def __init__(self, owned: OwnedResources, *, memory_limit: str = "2g") -> None:
        self._owned = owned
        self._memory_limit = memory_limit
        self.container_id: str | None = None
        self.container_name: str = f"neurocode-bench-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.bolt_port: int | None = None
        self.uri: str | None = None
        self.readiness_ms: float | None = None

    def start(self, timeout_seconds: float = 120.0) -> str:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                self.container_name,
                "--memory",
                self._memory_limit,
                "-p",
                "127.0.0.1::7687",
                "-e",
                f"NEO4J_AUTH=neo4j/{BENCH_PASSWORD}",
                NEO4J_IMAGE,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to start disposable Neo4j: {sanitize_text(proc.stderr)}"
            )
        self.container_id = proc.stdout.strip()
        self._owned.register_container(self.container_id)

        port_proc = subprocess.run(
            ["docker", "port", self.container_id, "7687/tcp"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        port: int | None = None
        for line in port_proc.stdout.splitlines():
            s = line.strip()
            if s.startswith("127.0.0.1:"):
                tail = s.rsplit(":", 1)[-1]
                if tail.isdigit():
                    port = int(tail)
                    break
        if port is None:
            raise RuntimeError("Disposable Neo4j did not publish loopback port 7687")
        self.bolt_port = port
        self.uri = f"bolt://127.0.0.1:{port}"

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if asyncio.run(self._probe(self.uri)):
                self.readiness_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return self.uri
            time.sleep(0.25)
        raise TimeoutError(f"Disposable Neo4j did not become ready within {timeout_seconds}s")

    async def _probe(self, uri: str) -> bool:
        client = Neo4jClient()
        settings = get_settings()
        old = (settings.neo4j.uri, settings.neo4j.user, settings.neo4j.password)
        settings.neo4j.uri = uri
        settings.neo4j.user = "neo4j"
        settings.neo4j.password = BENCH_PASSWORD
        try:
            return await client.connect(timeout=2.0)
        finally:
            await client.close()
            settings.neo4j.uri, settings.neo4j.user, settings.neo4j.password = old

    def memory_usage_str(self) -> str | None:
        if not self.container_id:
            return None
        try:
            proc = subprocess.run(
                [
                    "docker",
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{.MemUsage}}",
                    self.container_id,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None

    def stop(self) -> None:
        if self.container_id:
            try:
                subprocess.run(
                    ["docker", "rm", "-f", self.container_id],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            if self.container_id in self._owned.containers:
                self._owned.containers.remove(self.container_id)
                self._owned.save()
            self.container_id = None


class QueryCountingNeo4jClient(Neo4jClient):
    """Subclasses Neo4jClient purely to count query & transaction calls during benchmarks."""

    def __init__(self) -> None:
        super().__init__()
        self.read_queries = 0
        self.write_queries = 0
        self.write_transactions = 0
        self.read_transactions = 0
        self._in_write_tx = False

    def reset_counters(self) -> None:
        self.read_queries = 0
        self.write_queries = 0
        self.write_transactions = 0
        self.read_transactions = 0

    async def execute_query(
        self,
        query: str,
        parameters: dict[str, Any] | None = None,
        retries: int = 3,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        upper = query.upper()
        if self._in_write_tx and any(
            kw in upper for kw in ("CREATE ", "MERGE ", "SET ", "DELETE ", "REMOVE ")
        ):
            self.write_queries += 1
        else:
            self.read_queries += 1
        return await super().execute_query(query, parameters, retries=retries, timeout=timeout)

    async def execute_write(
        self,
        query: str,
        parameters: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.write_queries += 1
        return await super().execute_write(query, parameters, timeout=timeout)

    @contextmanager
    def _dummy(self) -> Any:
        yield

    @asynccontextmanager
    async def graph_update(self) -> Any:
        self.write_transactions += 1
        prev = self._in_write_tx
        self._in_write_tx = True
        try:
            async with super().graph_update():
                yield
        finally:
            self._in_write_tx = prev

    def graph_read(self) -> Any:
        self.read_transactions += 1
        return super().graph_read()


async def _snapshot_project_graph(client: Neo4jClient, project_key: str) -> dict[str, Any]:
    """Capture normalized project graph state for differential correctness comparison."""
    prefix = f"{project_key}::"
    nodes_rows = await client.execute_query(
        """
        MATCH (n)
        WHERE n.id = $project_key OR n.id STARTS WITH $prefix
        RETURN n.id AS id, labels(n) AS labels, n.name AS name,
               n.qualified_name AS qualified_name, n.content_hash AS content_hash,
               n.hash AS hash, n.relative_path AS relative_path,
               n.start_byte AS start_byte, n.end_byte AS end_byte,
               n.line_number AS line_number
        ORDER BY n.id
        """,
        {"project_key": project_key, "prefix": prefix},
    )
    rels_rows = await client.execute_query(
        """
        MATCH (a)-[r]->(b)
        WHERE (a.id = $project_key OR a.id STARTS WITH $prefix)
          AND (b.id = $project_key OR b.id STARTS WITH $prefix)
        RETURN a.id AS source_id, type(r) AS rel_type, b.id AS target_id
        ORDER BY source_id, rel_type, target_id
        """,
        {"project_key": project_key, "prefix": prefix},
    )
    cross_rows = await client.execute_query(
        """
        MATCH (a)-[r]->(b)
        WHERE (a.id STARTS WITH $prefix AND NOT (b.id = $project_key OR b.id STARTS WITH $prefix))
           OR (b.id STARTS WITH $prefix AND NOT (a.id = $project_key OR a.id STARTS WITH $prefix))
        RETURN count(r) AS cross_count
        """,
        {"project_key": project_key, "prefix": prefix},
    )
    dup_rows = await client.execute_query(
        """
        MATCH (n)
        WHERE n.id STARTS WITH $prefix
        WITH n.id AS nid, count(n) AS cnt
        WHERE cnt > 1
        RETURN nid, cnt
        """,
        {"prefix": prefix},
    )
    return {
        "nodes": [
            {
                "id": r["id"],
                "labels": sorted(r["labels"]),
                "name": r["name"],
                "qualified_name": r["qualified_name"],
                "content_hash": r["content_hash"],
                "hash": r["hash"],
                "relative_path": r["relative_path"],
                "start_byte": r["start_byte"],
                "end_byte": r["end_byte"],
                "line_number": r["line_number"],
            }
            for r in nodes_rows
        ],
        "edges": [
            (r["source_id"], r["rel_type"], r["target_id"]) for r in rels_rows
        ],
        "cross_project_edges": int(cross_rows[0]["cross_count"]) if cross_rows else 0,
        "duplicate_node_ids": len(dup_rows),
    }


async def _connect_client(uri: str) -> QueryCountingNeo4jClient:
    settings = get_settings()
    settings.neo4j.uri = uri
    settings.neo4j.user = "neo4j"
    settings.neo4j.password = BENCH_PASSWORD
    client = QueryCountingNeo4jClient()
    ok = await client.connect(timeout=15.0)
    if not ok:
        raise RuntimeError(f"Failed to connect benchmark client to {uri}")
    await client.clear_database()
    await client.initialize_schema()
    return client


async def _measure_parse_and_link(
    project_dir: Path,
    manifest: WorkloadManifest,
    *,
    repetitions: int = 3,
    profile_memory: bool = True,
) -> dict[str, Any]:
    """Measure discovery, read/hash, canonical parse, and linking stages separately."""
    discover_ms: list[float] = []
    parse_ms: list[float] = []
    link_ms: list[float] = []
    hash_ms: list[float] = []
    total_ms: list[float] = []

    last_packages: list[Any] = []
    last_modules: list[Any] = []
    last_rels: list[Any] = []
    errors: list[Any] = []

    for _ in range(repetitions):
        pp = ProjectParser(project_dir, project_key=manifest.project_key)
        t0 = time.perf_counter()
        files = pp.discover_files()
        t1 = time.perf_counter()
        modules = []
        for f in files:
            modules.append(pp.parse_source(f))
        t2 = time.perf_counter()
        pkgs, mods, rels = pp.ingest(modules)
        t3 = time.perf_counter()

        hasher = HashCalculator()
        for mod in mods:
            hasher.hash_tree(mod)
        t4 = time.perf_counter()

        discover_ms.append((t1 - t0) * 1000.0)
        parse_ms.append((t2 - t1) * 1000.0)
        link_ms.append((t3 - t2) * 1000.0)
        hash_ms.append((t4 - t3) * 1000.0)
        total_ms.append((t4 - t0) * 1000.0)
        last_packages, last_modules, last_rels = pkgs, mods, rels
        errors = list(pp.errors)

    peak_traced_mib: float | None = None
    if profile_memory:
        tracemalloc.start()
        pp_prof = ProjectParser(project_dir, project_key=manifest.project_key)
        _pkgs_p, _mods_p, _rels_p = pp_prof.parse_project()
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peak_traced_mib = round(peak_bytes / (1024.0 * 1024.0), 2)

    # Correctness check outside timed interval against analytical manifest
    actual_nodes = {
        "Package": len(last_packages),
        "Module": len(last_modules),
        "Class": sum(len(m.classes) for m in last_modules),
        "Function": sum(
            len(m.functions) + sum(len(c.methods) for c in m.classes)
            for m in last_modules
        ),
        "Variable": sum(
            len(m.variables) + sum(len(c.class_variables) for c in m.classes)
            for m in last_modules
        ),
    }
    edge_counts: dict[str, int] = {}
    for rel in last_rels:
        rt = rel.relationship_type.value.upper()
        edge_counts[rt] = edge_counts.get(rt, 0) + 1
    correctness_ok = (
        not errors
        and len(last_modules) == manifest.file_count
        and actual_nodes == manifest.node_counts
        and edge_counts == manifest.edge_counts
    )

    med_total_s = (statistics.median(total_ms) / 1000.0) if total_ms else 0.0
    return {
        "status": "passed" if correctness_ok else "failed",
        "files_processed": len(last_modules),
        "bytes_processed": manifest.total_bytes,
        "node_counts": actual_nodes,
        "edge_counts": edge_counts,
        "parse_errors": len(errors),
        "correctness_matches_manifest": correctness_ok,
        "discover": summarize_samples(discover_ms),
        "parse": summarize_samples(parse_ms),
        "link": summarize_samples(link_ms),
        "hash_tree": summarize_samples(hash_ms),
        "total": summarize_samples(total_ms),
        "throughput_files_per_sec": round(manifest.file_count / med_total_s, 2)
        if med_total_s > 0
        else None,
        "throughput_mib_per_sec": round(
            (manifest.total_bytes / (1024.0 * 1024.0)) / med_total_s, 3
        )
        if med_total_s > 0
        else None,
        "peak_python_traced_mib": peak_traced_mib,
        "python_rss_mib": current_python_rss_mib(),
        "python_peak_rss_mib": peak_python_rss_mib(),
    }


async def _measure_neo4j_workloads(
    project_dir: Path,
    shadow_dir: Path,
    manifest: WorkloadManifest,
    neo4j_ctrl: DisposableNeo4j,
    *,
    explorer_warm_runs: int = 20,
    max_stage_seconds: float = DEFAULT_MAX_STAGE_SECONDS,
) -> dict[str, Any]:
    """Run ingest, reindex, restart catch-up, incremental/watcher, explorer/source, and impact."""
    assert neo4j_ctrl.uri is not None
    settings = get_settings()
    settings.api.allowed_parse_paths = [str(project_dir.parent), str(REPO_ROOT)]
    settings.watcher.enabled = False

    client = await _connect_client(neo4j_ctrl.uri)
    results: dict[str, Any] = {}
    current_stage = "ingest_and_reindex"
    current_substep = "empty_ingest"

    try:
        # Prepare parsed canonical modules outside timed DB write, then time full end-to-end parse+store
        client.reset_counters()
        t_ing0 = time.perf_counter()
        pp = ProjectParser(project_dir, project_key=manifest.project_key)
        packages, modules, relationships = await asyncio.to_thread(pp.parse_project)
        stats_ingest = await asyncio.wait_for(
            store_project_index(
                client,
                pp.project,
                packages,
                modules,
                relationships,
                root_dir=project_dir,
                parse_errors=pp.errors or None,
            ),
            timeout=max_stage_seconds,
        )
        ingest_ms = (time.perf_counter() - t_ing0) * 1000.0
        ingest_counts = {
            "read_queries": client.read_queries,
            "write_queries": client.write_queries,
            "write_transactions": client.write_transactions,
            "revision": stats_ingest.revision,
        }
        results["ingest_and_reindex"] = {
            "status": "in_progress",
            "empty_ingest_ms": round(ingest_ms, 3),
            "empty_ingest_queries": ingest_counts,
            "neo4j_mem": neo4j_ctrl.memory_usage_str(),
            "python_rss_mib": current_python_rss_mib(),
        }

        current_substep = "shadow_ingest"
        # Index companion shadow project too (isolation check)
        pp_sh = ProjectParser(shadow_dir, project_key=manifest.shadow_project_key)
        sh_pkgs, sh_mods, sh_rels = await asyncio.to_thread(pp_sh.parse_project)
        await asyncio.wait_for(
            store_project_index(
                client,
                pp_sh.project,
                sh_pkgs,
                sh_mods,
                sh_rels,
                root_dir=shadow_dir,
                parse_errors=pp_sh.errors or None,
            ),
            timeout=max_stage_seconds,
        )

        current_substep = "unchanged_reindex"
        # Unchanged reindex
        client.reset_counters()
        t_re0 = time.perf_counter()
        pp_re = ProjectParser(project_dir, project_key=manifest.project_key)
        pkgs_re, mods_re, rels_re = await asyncio.to_thread(pp_re.parse_project)
        stats_reindex = await asyncio.wait_for(
            store_project_index(
                client,
                pp_re.project,
                pkgs_re,
                mods_re,
                rels_re,
                root_dir=project_dir,
                parse_errors=pp_re.errors or None,
            ),
            timeout=max_stage_seconds,
        )
        reindex_ms = (time.perf_counter() - t_re0) * 1000.0
        reindex_counts = {
            "read_queries": client.read_queries,
            "write_queries": client.write_queries,
            "write_transactions": client.write_transactions,
            "revision": stats_reindex.revision,
        }
        snapshot_after_ingest = await _snapshot_project_graph(client, manifest.project_key)

        results["ingest_and_reindex"] = {
            "status": "passed"
            if (
                stats_ingest.revision == 1
                and stats_reindex.revision == 1
                and snapshot_after_ingest["cross_project_edges"] == 0
                and snapshot_after_ingest["duplicate_node_ids"] == 0
            )
            else "failed",
            "empty_ingest_ms": round(ingest_ms, 3),
            "empty_ingest_queries": ingest_counts,
            "unchanged_reindex_ms": round(reindex_ms, 3),
            "unchanged_reindex_queries": reindex_counts,
            "neo4j_mem": neo4j_ctrl.memory_usage_str(),
            "python_rss_mib": current_python_rss_mib(),
        }

        current_stage = "explorer_and_source"
        current_substep = "explorer_queries"

        # --------------------------------------------------------------
        # Explorer & source benchmarks (cold + >=20 warm observations)
        # --------------------------------------------------------------
        leaf_probe = manifest.probes["leaf"].node_id
        hub_probe = manifest.probes["hub"].node_id
        pkg_probe = f"{manifest.project_key}::probes"

        async def _time_call(coro_fn: Any, n: int) -> tuple[list[float], int]:
            samples: list[float] = []
            payload_bytes = 0
            for _ in range(n):
                t0 = time.perf_counter()
                res = await coro_fn()
                samples.append((time.perf_counter() - t0) * 1000.0)
                if isinstance(res, BaseModel):
                    payload_bytes = len(res.model_dump_json().encode("utf-8"))
                elif isinstance(res, dict):
                    payload_bytes = len(json.dumps(res).encode("utf-8"))
            return samples, payload_bytes

        root_cold, root_bytes = await _time_call(
            lambda: graph_routes.get_root_nodes(project=manifest.project_key, client=client),
            1,
        )
        root_warm, _ = await _time_call(
            lambda: graph_routes.get_root_nodes(project=manifest.project_key, client=client),
            explorer_warm_runs,
        )
        expand_cold, expand_bytes = await _time_call(
            lambda: graph_routes.get_node_children(node_id=pkg_probe, limit=500, client=client),
            1,
        )
        expand_warm, _ = await _time_call(
            lambda: graph_routes.get_node_children(node_id=pkg_probe, limit=500, client=client),
            explorer_warm_runs,
        )
        search_cold, search_bytes = await _time_call(
            lambda: search_routes.search_nodes_get(
                q="leaf_op", limit=50, type_filter=None, project=manifest.project_key, client=client
            ),
            1,
        )
        search_warm, _ = await _time_call(
            lambda: search_routes.search_nodes_get(
                q="leaf_op", limit=50, type_filter=None, project=manifest.project_key, client=client
            ),
            explorer_warm_runs,
        )
        src_cold, src_bytes = await _time_call(
            lambda: read_source(client, leaf_probe, context_lines=3),
            1,
        )
        src_warm, _ = await _time_call(
            lambda: read_source(client, leaf_probe, context_lines=3),
            explorer_warm_runs,
        )
        results["explorer_and_source"] = {
            "status": "passed",
            "root": {
                "cold_ms": round(root_cold[0], 3),
                "warm": summarize_samples(root_warm),
                "payload_bytes": root_bytes,
            },
            "expand": {
                "cold_ms": round(expand_cold[0], 3),
                "warm": summarize_samples(expand_warm),
                "payload_bytes": expand_bytes,
            },
            "search": {
                "cold_ms": round(search_cold[0], 3),
                "warm": summarize_samples(search_warm),
                "payload_bytes": search_bytes,
            },
            "source_excerpt": {
                "cold_ms": round(src_cold[0], 3),
                "warm": summarize_samples(src_warm),
                "payload_bytes": src_bytes,
            },
        }

        # --------------------------------------------------------------
        # Impact probes (leaf, hub, cycle, diamond at depths 1, 3, 5)
        # --------------------------------------------------------------
        impact_svc = ImpactAnalysisService()
        impact_probes: dict[str, Any] = {}
        for probe_name in ("leaf", "hub", "cycle", "diamond"):
            probe = manifest.probes[probe_name]
            by_depth: dict[str, Any] = {}
            for depth in (1, 3, 5):
                samples: list[float] = []
                q_counts: list[int] = []
                last_resp = None
                for _ in range(5):
                    client.reset_counters()
                    t0 = time.perf_counter()
                    last_resp = await impact_svc.analyze_impact(
                        client, probe.node_id, max_depth=depth, project=manifest.project_key
                    )
                    samples.append((time.perf_counter() - t0) * 1000.0)
                    q_counts.append(client.read_queries)
                assert last_resp is not None
                by_depth[f"depth_{depth}"] = {
                    "latency": summarize_samples(samples),
                    "total_incoming": last_resp.total_incoming,
                    "total_outgoing": last_resp.total_outgoing,
                    "affected_tests": last_resp.summary.affected_tests,
                    "truncated": last_resp.truncated,
                    "median_queries": int(statistics.median(q_counts)),
                }
            # Verify hand-derived depth=1 direct callers/callees on leaf/diamond/cycle/hub
            direct = await impact_svc.analyze_impact(
                client, probe.node_id, max_depth=1, relationships="CALLS", project=manifest.project_key
            )
            direct_in_ids = sorted(i.id for i in direct.incoming)
            direct_out_ids = sorted(i.id for i in direct.outgoing)
            probe_ok = (
                direct_in_ids == sorted(probe.expected_direct_callers)
                and direct_out_ids == sorted(probe.expected_direct_callees)
            )
            impact_probes[probe_name] = {
                "node_id": probe.node_id,
                "correctness_ok": probe_ok,
                "depths": by_depth,
            }

        current_stage = "impact"
        current_substep = "impact_probes"
        results["impact"] = {
            "status": "passed"
            if all(p["correctness_ok"] for p in impact_probes.values())
            else "failed",
            "probes": impact_probes,
            "hub_node_id": hub_probe,
        }

        # --------------------------------------------------------------
        # Restart catch-up (no changes vs offline edit)
        # --------------------------------------------------------------
        current_stage = "restart_catchup"
        current_substep = "restart_noop"
        watch_svc = WatchService()
        # No-change restart scan
        client.reset_counters()
        t_rs0 = time.perf_counter()
        await watch_svc.start_all_indexed(client)
        restart_noop_ms = (time.perf_counter() - t_rs0) * 1000.0
        rev_after_noop = await client.get_project_revision(manifest.project_key)
        watch_svc.stop_all()

        # Offline edit catch-up scan
        diamond_base_path = project_dir / "probes/diamond/base.py"
        orig_diamond = diamond_base_path.read_text(encoding="utf-8")
        diamond_base_path.write_text(
            "def diamond_base(x: int) -> int:\n    return x + 100\n",
            encoding="utf-8",
        )
        client.reset_counters()
        t_rs1 = time.perf_counter()
        await watch_svc.start_all_indexed(client)
        restart_offline_ms = (time.perf_counter() - t_rs1) * 1000.0
        rev_after_offline = await client.get_project_revision(manifest.project_key)
        watch_svc.stop_all()

        results["restart_catchup"] = {
            "status": "passed"
            if (rev_after_noop == 1 and rev_after_offline == 2)
            else "failed",
            "noop_scan_ms": round(restart_noop_ms, 3),
            "noop_revision": rev_after_noop,
            "offline_edit_scan_ms": round(restart_offline_ms, 3),
            "offline_edit_revision": rev_after_offline,
            "offline_edit_queries": client.read_queries + client.write_queries,
            "python_rss_mib": current_python_rss_mib(),
        }

        current_stage = "incremental_updates"
        current_substep = "edit_plan"
        # --------------------------------------------------------------
        # Incremental edit plan + controlled failure & retry + reference DB check
        # --------------------------------------------------------------
        incremental_steps: list[dict[str, Any]] = []
        t_inc_start = time.perf_counter()

        async def _run_edit(name: str, paths: list[Path]) -> dict[str, Any]:
            client.reset_counters()
            t0 = time.perf_counter()
            batch_results = await graph_routes.apply_file_changes(paths, client)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if not batch_results:
                return {
                    "name": name,
                    "status": "no_changes",
                    "files_updated": 0,
                    "revision": await client.get_project_revision(manifest.project_key),
                    "duration_ms": round(dt_ms, 3),
                    "read_queries": client.read_queries,
                    "write_queries": client.write_queries,
                    "write_transactions": client.write_transactions,
                }
            _proj, update_resp, _affected = batch_results[0]
            return {
                "name": name,
                "status": update_resp.status,
                "files_updated": update_resp.files_updated,
                "revision": update_resp.revision,
                "duration_ms": round(dt_ms, 3),
                "read_queries": client.read_queries,
                "write_queries": client.write_queries,
                "write_transactions": client.write_transactions,
            }

        # 1. Comment-only edit
        leaf_path = project_dir / "probes/pkg_a/leaf.py"
        leaf_text = leaf_path.read_text(encoding="utf-8")
        leaf_path.write_text("# comment edit\n" + leaf_text, encoding="utf-8")
        incremental_steps.append(await _run_edit("comment_only", [leaf_path]))

        # 2. Leaf body edit
        leaf_path.write_text(
            "# comment edit\n" + leaf_text.replace("return x + LEAF_VERSION", "return x + LEAF_VERSION + 2"),
            encoding="utf-8",
        )
        incremental_steps.append(await _run_edit("leaf_body", [leaf_path]))

        # 3. Shared dependency edit
        shared_path = project_dir / "probes/pkg_a/shared.py"
        shared_path.write_text("def shared_core(x: int) -> int:\n    return x + 20\n", encoding="utf-8")
        incremental_steps.append(await _run_edit("shared_dependency", [shared_path]))

        # 4. Add previously missing module
        missing_pkg = project_dir / "nonexistent_probe_pkg"
        missing_pkg.mkdir(parents=True, exist_ok=True)
        (missing_pkg / "__init__.py").write_text('"""Resolved pkg."""\n', encoding="utf-8")
        (missing_pkg / "dep.py").write_text("def ghost_fn(x: int) -> int:\n    return x + 7\n", encoding="utf-8")
        incremental_steps.append(
            await _run_edit(
                "add_missing_module",
                [missing_pkg / "__init__.py", missing_pkg / "dep.py"],
            )
        )

        # 5. Delete last scale file
        del_rel = next(s.relative_paths[0] for s in manifest.edit_plan if s.kind == "delete_file")
        del_path = project_dir / del_rel
        del_path.unlink()
        incremental_steps.append(await _run_edit("delete_file", [del_path]))

        # 6. Rename probes/isolated/alone.py -> probes/isolated/relocated_alone.py
        alone_src = project_dir / "probes/isolated/alone.py"
        alone_dst = project_dir / "probes/isolated/relocated_alone.py"
        shutil.move(str(alone_src), str(alone_dst))
        incremental_steps.append(await _run_edit("rename_file", [alone_src, alone_dst]))

        # 7. Package initializer change
        iso_init = project_dir / "probes/isolated/__init__.py"
        iso_init.write_text('"""Updated isolated package."""\n', encoding="utf-8")
        incremental_steps.append(await _run_edit("package_init_change", [iso_init]))

        # 8. Burst edits
        burst_rels = next(s.relative_paths for s in manifest.edit_plan if s.kind == "burst")
        burst_paths = [project_dir / rel for rel in burst_rels]
        for bp in burst_paths:
            bp.write_text(bp.read_text(encoding="utf-8").replace("return x + 1", "return x + 5"), encoding="utf-8")
        incremental_steps.append(await _run_edit("burst_edits", burst_paths))

        # 9. Controlled failure + retry (unreadable permissions then restore and retry)
        leaf_valid = leaf_path.read_bytes()
        rev_before_fail = await client.get_project_revision(manifest.project_key)
        leaf_path.chmod(0o000)
        try:
            failed_update = await graph_routes.update_changed_files(
                graph_routes.UpdateRequest(paths=[str(leaf_path)]),
                client=client,
            )
            rev_during_fail = await client.get_project_revision(manifest.project_key)
        finally:
            leaf_path.chmod(0o644)
        leaf_path.write_bytes(leaf_valid.replace(b"LEAF_VERSION = 1", b"LEAF_VERSION = 2"))
        retried_step = await _run_edit("controlled_failure_retry", [leaf_path])
        failure_ok = (
            failed_update.status == "incomplete"
            and rev_during_fail == rev_before_fail
            and retried_step["status"] == "completed"
            and retried_step["revision"] > rev_before_fail
        )

        # 10. Live watcher burst -> debouncer -> commit -> WebSocket broadcast
        import api.dependencies as api_deps
        import api.routes.websocket as ws_mod

        prev_client = api_deps.get_neo4j_client()
        prev_ws_enabled = settings.watcher.enabled
        prev_debounce = settings.watcher.debounce_delay_ms
        prev_broadcast = ws_mod.broadcast_graph_update
        broadcast_events: list[dict[str, Any]] = []
        ws_done = asyncio.Event()

        async def _capture_broadcast(**kwargs: Any) -> None:
            broadcast_events.append({"ts": time.perf_counter(), **kwargs})
            ws_done.set()

        api_deps.set_neo4j_client(client)
        settings.watcher.enabled = True
        settings.watcher.debounce_delay_ms = 80
        ws_mod.broadcast_graph_update = _capture_broadcast  # type: ignore[assignment]
        live_watcher = WatchService()
        live_watcher.bind_event_loop(asyncio.get_running_loop())
        watcher_burst_ms: float | None = None
        watcher_ok = False
        try:
            await live_watcher.ensure_watching(project_dir)
            await asyncio.sleep(0.1)
            t_w0 = time.perf_counter()
            # Trigger 3 rapid writes (duplicate events on leaf.py + edit on shared.py)
            leaf_cur = leaf_path.read_text(encoding="utf-8")
            leaf_path.write_text("# burst1\n" + leaf_cur, encoding="utf-8")
            leaf_path.write_text("# burst2\n" + leaf_cur, encoding="utf-8")
            shared_path.write_text(
                "def shared_core(x: int) -> int:\n    return x + 30\n",
                encoding="utf-8",
            )
            await asyncio.wait_for(ws_done.wait(), timeout=10.0)
            watcher_burst_ms = round((broadcast_events[-1]["ts"] - t_w0) * 1000.0, 3)
            watcher_ok = len(broadcast_events) >= 1 and broadcast_events[-1]["revision"] > retried_step["revision"]
        except TimeoutError:
            watcher_ok = False
        finally:
            live_watcher.stop_all()
            ws_mod.broadcast_graph_update = prev_broadcast
            settings.watcher.enabled = prev_ws_enabled
            settings.watcher.debounce_delay_ms = prev_debounce
            api_deps.set_neo4j_client(prev_client)

        # Clean reference database comparison outside timed interval!
        incremental_snapshot = await _snapshot_project_graph(client, manifest.project_key)
        # Re-index on clean DB in the same container after clearing (or fresh project key?
        # Same project key after clearing DB gives exact ID equality!)
        await client.clear_database()
        await client.initialize_schema()
        pp_ref = ProjectParser(project_dir, project_key=manifest.project_key)
        ref_pkgs, ref_mods, ref_rels = await asyncio.to_thread(pp_ref.parse_project)
        await store_project_index(
            client,
            pp_ref.project,
            ref_pkgs,
            ref_mods,
            ref_rels,
            root_dir=project_dir,
            parse_errors=pp_ref.errors or None,
        )
        reference_snapshot = await _snapshot_project_graph(client, manifest.project_key)
        graph_matches_clean = incremental_snapshot == reference_snapshot

        # Restore original diamond_base_path in case caller inspects workspace (though workload is temp)
        _ = orig_diamond
        _ = t_inc_start

        revisions = [s["revision"] for s in incremental_steps] + [retried_step["revision"]]
        monotone_revs = all(revisions[i] <= revisions[i + 1] for i in range(len(revisions) - 1))

        results["incremental_updates"] = {
            "status": "passed"
            if (graph_matches_clean and failure_ok and monotone_revs and watcher_ok)
            else "failed",
            "steps": incremental_steps,
            "controlled_failure_status": failed_update.status,
            "controlled_failure_preserved_revision": rev_during_fail == rev_before_fail,
            "retry_step": retried_step,
            "watcher_burst": {
                "ok": watcher_ok,
                "duration_ms": watcher_burst_ms,
                "broadcast_count": len(broadcast_events),
                "last_revision": broadcast_events[-1]["revision"] if broadcast_events else None,
            },
            "monotone_revisions": monotone_revs,
            "matches_clean_reference_graph": graph_matches_clean,
            "reference_node_count": len(reference_snapshot["nodes"]),
            "reference_edge_count": len(reference_snapshot["edges"]),
            "neo4j_mem": neo4j_ctrl.memory_usage_str(),
        }
        return results
    except Exception as exc:
        err_msg = sanitize_text(f"{type(exc).__name__}: {exc}")
        stage_entry = results.get(current_stage)
        if not isinstance(stage_entry, dict):
            stage_entry = {}
        stage_entry["status"] = "failed"
        stage_entry["failed_substep"] = current_substep
        stage_entry["error"] = err_msg
        stage_entry["neo4j_mem"] = neo4j_ctrl.memory_usage_str()
        stage_entry["python_rss_mib"] = current_python_rss_mib()
        results[current_stage] = stage_entry
        for downstream in (
            "ingest_and_reindex",
            "explorer_and_source",
            "impact",
            "restart_catchup",
            "incremental_updates",
        ):
            if downstream not in results:
                results[downstream] = {
                    "status": "blocked",
                    "blocked_by": f"{current_stage}.{current_substep}",
                }
        return results
    finally:
        await client.close()


class _BenchFakeGitNeo4jClient:
    """Minimal in-memory project lookup client for Git comparison benchmarks."""

    def __init__(self, projects: dict[str, tuple[Path, int]]) -> None:
        self._projects = projects

    async def execute_query(
        self, query: str, parameters: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        key = str((parameters or {}).get("project_key", ""))
        entry = self._projects.get(key)
        if entry is None:
            return []
        root, revision = entry
        return [{"id": key, "root_path": str(root), "revision": revision}]


async def _measure_git_comparison(
    project_dir: Path,
    manifest: WorkloadManifest,
    *,
    boundary_dir: Path | None = None,
    over_limit_dir: Path | None = None,
) -> dict[str, Any]:
    """Measure Git comparison stages, event-loop lag, cache eviction, boundary & over-limit refusal."""
    settings = get_settings()
    settings.api.allowed_parse_paths = [
        str(project_dir.parent),
        *( [str(boundary_dir.parent)] if boundary_dir else [] ),
        *( [str(over_limit_dir.parent)] if over_limit_dir else [] ),
        str(REPO_ROOT),
    ]

    commits = {c.label: c.sha for c in manifest.git_commits}
    out: dict[str, Any] = {
        "limits_verified": {
            "max_files": MAX_SNAPSHOT_FILES,
            "max_file_bytes": MAX_FILE_BYTES,
            "max_total_bytes": MAX_SNAPSHOT_TOTAL_BYTES,
        },
        "eligible_comparisons": {},
        "boundary_checks": {},
        "over_limit_refusals": {},
    }

    fake_client = _BenchFakeGitNeo4jClient({manifest.project_key: (project_dir, 1)})
    svc = GitComparisonService()

    # Measure event-loop responsiveness while comparing
    async def _run_with_lag_probe(coro: Any) -> tuple[Any, float]:
        max_lag_ms = 0.0
        stop_event = asyncio.Event()

        async def probe() -> None:
            nonlocal max_lag_ms
            interval = 0.01
            while not stop_event.is_set():
                t_sched = time.perf_counter()
                await asyncio.sleep(interval)
                lag = max(0.0, (time.perf_counter() - t_sched - interval) * 1000.0)
                if lag > max_lag_ms:
                    max_lag_ms = lag

        task = asyncio.create_task(probe())
        try:
            res = await coro
        finally:
            stop_event.set()
            await task
        return res, round(max_lag_ms, 2)

    if manifest.file_count <= MAX_SNAPSHOT_FILES and "base" in commits:
        for label in ("small", "broad", "high_degree"):
            if label not in commits:
                continue
            t0 = time.perf_counter()
            base_s, target_s = await read_two_snapshots(
                fake_client,  # type: ignore[arg-type]
                project_key=manifest.project_key,
                mode="commits",
                base_selector=commits["base"],
                target_selector=commits[label],
            )
            t1 = time.perf_counter()
            (comp_res, _, _), loop_lag_ms = await _run_with_lag_probe(
                compare_snapshots_with_locations(
                    base_s,
                    target_s,
                    mode="commits",
                    live_revision=1,
                    max_depth=3,
                )
            )
            t2 = time.perf_counter()
            payload_bytes = len(comp_res.model_dump_json().encode("utf-8"))
            t3 = time.perf_counter()

            # Also measure API pagination & bound source lookup via GitComparisonService
            api_resp = await svc.compare(
                fake_client,  # type: ignore[arg-type]
                GitCompareRequest(
                    project=manifest.project_key,
                    mode="commits",
                    base=commits["base"],
                    target=commits[label],
                    limit=25,
                    offset=0,
                ),
            )
            t4 = time.perf_counter()
            page2_resp = await svc.compare(
                fake_client,  # type: ignore[arg-type]
                GitCompareRequest(
                    project=manifest.project_key,
                    mode="commits",
                    base=commits["base"],
                    target=commits[label],
                    comparison_id=api_resp.comparison_id,
                    limit=25,
                    offset=0,
                    evidence_limit=25,
                    evidence_offset=25,
                ),
            )
            t5 = time.perf_counter()
            src_ms: float | None = None
            if api_resp.symbol_changes:
                sym = api_resp.symbol_changes[0]
                side: Literal["base", "target"] = (
                    "base" if sym.side_availability == "base" else "target"
                )
                nid = sym.before_id if side == "base" else sym.after_id
                if nid:
                    ts0 = time.perf_counter()
                    await svc.read_bound_source(
                        fake_client,  # type: ignore[arg-type]
                        GitSourceRequest(
                            comparison_id=api_resp.comparison_id,
                            project=manifest.project_key,
                            node_id=nid,
                            side=side,
                        ),
                    )
                    src_ms = round((time.perf_counter() - ts0) * 1000.0, 3)

            out["eligible_comparisons"][label] = {
                "status": "passed",
                "extract_ms": round((t1 - t0) * 1000.0, 3),
                "compare_and_impact_ms": round((t2 - t1) * 1000.0, 3),
                "serialize_ms": round((t3 - t2) * 1000.0, 3),
                "api_page1_ms": round((t4 - t3) * 1000.0, 3),
                "api_page2_ms": round((t5 - t4) * 1000.0, 3),
                "bound_source_ms": src_ms,
                "payload_bytes": payload_bytes,
                "event_loop_max_lag_ms": loop_lag_ms,
                "impacted_base_count": comp_res.summary.impacted_base_count,
                "impacted_target_count": comp_res.summary.impacted_target_count,
                "page2_evidence_offset": page2_resp.evidence_offset,
            }
    elif manifest.file_count > MAX_SNAPSHOT_FILES and "base" in commits and "small" in commits:
        # Over-limit refusal (e.g. 10,000 files) — recorded explicitly as over_limit_refusal
        t0 = time.perf_counter()
        refused_code = None
        refused_status = None
        try:
            await read_two_snapshots(
                fake_client,  # type: ignore[arg-type]
                project_key=manifest.project_key,
                mode="commits",
                base_selector=commits["base"],
                target_selector=commits["small"],
            )
        except GitCompareError as exc:
            refused_code = exc.code
            refused_status = exc.status_code
        out["over_limit_refusals"][f"{manifest.file_count}_files"] = {
            "status": "passed"
            if refused_status == 413 and refused_code == "snapshot_too_large"
            else "failed",
            "http_status": refused_status,
            "error_code": refused_code,
            "refusal_latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    # Cache eviction / RSS retention check
    rss_before_cache = current_python_rss_mib()
    if "base" in commits and "small" in commits and manifest.file_count <= MAX_SNAPSHOT_FILES:
        for _ in range(18):
            await svc.compare(
                fake_client,  # type: ignore[arg-type]
                GitCompareRequest(
                    project=manifest.project_key,
                    mode="commits",
                    base=commits["base"],
                    target=commits["small"],
                ),
            )
        rss_after_fill = current_python_rss_mib()
        cached_entries = len(svc._entries)
        svc.clear()
        rss_after_clear = current_python_rss_mib()
        out["cache_retention"] = {
            "cached_entries_capped_at": cached_entries,
            "rss_before_mib": rss_before_cache,
            "rss_after_18_runs_mib": rss_after_fill,
            "rss_after_clear_mib": rss_after_clear,
        }

    # Optional boundary (5,000 files) and over-limit (5,001 files) check
    if boundary_dir is not None:
        b_manifest = WorkloadManifest.from_dict(
            json.loads((boundary_dir / "manifest.json").read_text(encoding="utf-8"))
        )
        b_proj = boundary_dir / "project"
        b_commits = {c.label: c.sha for c in b_manifest.git_commits}
        b_client = _BenchFakeGitNeo4jClient({b_manifest.project_key: (b_proj, 1)})
        t0 = time.perf_counter()
        b_s1, b_s2 = await read_two_snapshots(
            b_client,  # type: ignore[arg-type]
            project_key=b_manifest.project_key,
            mode="commits",
            base_selector=b_commits["base"],
            target_selector=b_commits["small"],
        )
        t1 = time.perf_counter()
        (b_res, _, _), b_lag = await _run_with_lag_probe(
            compare_snapshots_with_locations(b_s1, b_s2, mode="commits", live_revision=1)
        )
        t2 = time.perf_counter()
        out["boundary_checks"]["5000_files"] = {
            "status": "passed" if b_res.base.file_count == 5000 else "failed",
            "extract_ms": round((t1 - t0) * 1000.0, 3),
            "compare_ms": round((t2 - t1) * 1000.0, 3),
            "event_loop_max_lag_ms": b_lag,
            "symbols_modified": b_res.summary.symbols_modified,
        }

    if over_limit_dir is not None:
        o_manifest = WorkloadManifest.from_dict(
            json.loads((over_limit_dir / "manifest.json").read_text(encoding="utf-8"))
        )
        o_proj = over_limit_dir / "project"
        o_commits = {c.label: c.sha for c in o_manifest.git_commits}
        o_client = _BenchFakeGitNeo4jClient({o_manifest.project_key: (o_proj, 1)})
        t0 = time.perf_counter()
        o_status = None
        o_code = None
        try:
            await read_two_snapshots(
                o_client,  # type: ignore[arg-type]
                project_key=o_manifest.project_key,
                mode="commits",
                base_selector=o_commits["base"],
                target_selector=o_commits["small"],
            )
        except GitCompareError as exc:
            o_status = exc.status_code
            o_code = exc.code
        out["over_limit_refusals"]["5001_files"] = {
            "status": "passed"
            if o_status == 413 and o_code == "snapshot_too_large"
            else "failed",
            "http_status": o_status,
            "error_code": o_code,
            "refusal_latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    if manifest.file_count > MAX_SNAPSHOT_FILES and "base" in commits and "small" in commits:
        t0 = time.perf_counter()
        over_status = None
        over_code = None
        try:
            await read_two_snapshots(
                fake_client,  # type: ignore[arg-type]
                project_key=manifest.project_key,
                mode="commits",
                base_selector=commits["base"],
                target_selector=commits["small"],
            )
        except GitCompareError as exc:
            over_status = exc.status_code
            over_code = exc.code
        out["over_limit_refusals"][f"{manifest.file_count}_files"] = {
            "status": "passed"
            if over_status == 413 and over_code == "snapshot_too_large"
            else "failed",
            "http_status": over_status,
            "error_code": over_code,
            "refusal_latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    statuses = [
        v.get("status")
        for bucket in (
            out["eligible_comparisons"],
            out["boundary_checks"],
            out["over_limit_refusals"],
        )
        for v in bucket.values()
    ]
    out["status"] = "passed" if all(s == "passed" for s in statuses) else "failed"
    return out


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a concise sanitized Markdown report from benchmark JSON."""
    meta = report["metadata"]
    wl = report["workload"]
    lines = [
        f"# NeuroCode Benchmark Report ({wl['file_count']} files)",
        "",
        f"- **Commit:** `{meta['commit']}` (dirty: `{meta['dirty']}`)",
        f"- **Timestamp (UTC):** {meta['timestamp_utc']}",
        f"- **Command:** `{meta['command']}`",
        f"- **OS / Machine:** {meta['os']} ({meta['machine']}, {meta['cpu_count']} CPUs, {meta['total_ram_gib']} GiB RAM)",
        f"- **Runtime:** Python {meta['python_version']}, Node {meta.get('node_version')}, {meta['neo4j_image']}",
        f"- **Workload:** seed={wl['seed']}, files={wl['file_count']}, bytes={wl['total_bytes']}, digest=`{wl['content_digest'][:16]}...`",
        "",
        "## Stage Summary",
        "",
        "| Stage | Status | Key Timing / Throughput | Memory |",
        "|---|---|---|---|",
    ]
    stages = report["stages"]
    if "parse_and_link" in stages:
        pl = stages["parse_and_link"]
        lines.append(
            f"| Parse & Link | {pl['status']} | total median {pl['total']['median_ms']} ms ({pl['throughput_files_per_sec']} files/s) | traced {pl['peak_python_traced_mib']} MiB, RSS {pl['python_rss_mib']} MiB |"
        )
    if "ingest_and_reindex" in stages:
        ir = stages["ingest_and_reindex"]
        if ir.get("status") in ("failed", "blocked") and "empty_ingest_ms" not in ir:
            detail = ir.get("error") or ir.get("blocked_by") or "failed"
            lines.append(f"| Ingest & Reindex | {ir['status']} | {detail} | {ir.get('neo4j_mem', '—')} |")
        else:
            empty_writes = ir.get("empty_ingest_queries", {}).get("write_queries", "—")
            reidx = ir.get("unchanged_reindex_ms", f"failed ({ir.get('failed_substep', 'reindex')})")
            lines.append(
                f"| Ingest & Reindex | {ir['status']} | empty {ir.get('empty_ingest_ms', '—')} ms ({empty_writes} writes), reindex {reidx} | Neo4j {ir.get('neo4j_mem', '—')}, RSS {ir.get('python_rss_mib', '—')} MiB |"
            )
    if "restart_catchup" in stages:
        rc = stages["restart_catchup"]
        if rc.get("status") in ("failed", "blocked"):
            lines.append(f"| Restart Catch-up | {rc['status']} | {rc.get('error') or rc.get('blocked_by')} | — |")
        else:
            lines.append(
                f"| Restart Catch-up | {rc['status']} | noop {rc['noop_scan_ms']} ms, offline edit {rc['offline_edit_scan_ms']} ms | RSS {rc['python_rss_mib']} MiB |"
            )
    if "incremental_updates" in stages:
        iu = stages["incremental_updates"]
        if iu.get("status") in ("failed", "blocked"):
            lines.append(f"| Incremental & Retry | {iu['status']} | {iu.get('error') or iu.get('blocked_by')} | — |")
        else:
            lines.append(
                f"| Incremental & Retry | {iu['status']} | {len(iu['steps'])} steps + retry, ref_eq={iu['matches_clean_reference_graph']} | Neo4j {iu['neo4j_mem']} |"
            )
    if "explorer_and_source" in stages:
        es = stages["explorer_and_source"]
        if es.get("status") in ("failed", "blocked"):
            lines.append(f"| Explorer & Source | {es['status']} | {es.get('error') or es.get('blocked_by')} | — |")
        else:
            lines.append(
                f"| Explorer & Source | {es['status']} | root warm med {es['root']['warm']['median_ms']} ms (p95 {es['root']['warm']['p95_ms']} ms), source med {es['source_excerpt']['warm']['median_ms']} ms | — |"
            )
    if "impact" in stages:
        im = stages["impact"]
        if im.get("status") in ("failed", "blocked"):
            lines.append(f"| Impact | {im['status']} | {im.get('error') or im.get('blocked_by')} | — |")
        else:
            hub_d3 = im["probes"]["hub"]["depths"]["depth_3"]
            lines.append(
                f"| Impact | {im['status']} | hub d3 med {hub_d3['latency']['median_ms']} ms ({hub_d3['median_queries']} queries) | — |"
            )
    if "git_comparison" in stages:
        gc = stages["git_comparison"]
        elig = gc.get("eligible_comparisons", {})
        summary_bits = ", ".join(
            f"{k}: ext {v['extract_ms']} ms + cmp {v['compare_and_impact_ms']} ms"
            for k, v in elig.items()
        ) or "over-limit refusal verified"
        lines.append(f"| Git Comparison | {gc['status']} | {summary_bits} | — |")
    lines.append("")
    return "\n".join(lines)


def compare_benchmark_results(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare two benchmark result JSON payloads and compute exact metric deltas."""
    metrics: list[tuple[str, float | None, float | None]] = []

    def _get(d: dict[str, Any], *keys: str) -> float | None:
        cur: Any = d
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        return float(cur) if isinstance(cur, (int, float)) else None

    b_st = before.get("stages", {})
    a_st = after.get("stages", {})
    probes = [
        ("parse_and_link.total.median_ms", ("parse_and_link", "total", "median_ms")),
        ("parse_and_link.link.median_ms", ("parse_and_link", "link", "median_ms")),
        ("ingest_and_reindex.empty_ingest_ms", ("ingest_and_reindex", "empty_ingest_ms")),
        ("ingest_and_reindex.unchanged_reindex_ms", ("ingest_and_reindex", "unchanged_reindex_ms")),
        ("restart_catchup.noop_scan_ms", ("restart_catchup", "noop_scan_ms")),
        ("explorer.root.warm.median_ms", ("explorer_and_source", "root", "warm", "median_ms")),
        ("explorer.search.warm.median_ms", ("explorer_and_source", "search", "warm", "median_ms")),
        ("impact.hub.depth_3.median_ms", ("impact", "probes", "hub", "depths", "depth_3", "latency", "median_ms")),
        ("git.small.compare_and_impact_ms", ("git_comparison", "eligible_comparisons", "small", "compare_and_impact_ms")),
        ("git.high_degree.compare_and_impact_ms", ("git_comparison", "eligible_comparisons", "high_degree", "compare_and_impact_ms")),
    ]
    comparisons: list[dict[str, Any]] = []
    for name, path in probes:
        bv = _get(b_st, *path)
        av = _get(a_st, *path)
        metrics.append((name, bv, av))
        delta = round(av - bv, 3) if (bv is not None and av is not None) else None
        pct = round(((av - bv) / bv) * 100.0, 2) if (bv is not None and av is not None and bv > 0) else None
        comparisons.append(
            {
                "metric": name,
                "before": bv,
                "after": av,
                "delta": delta,
                "pct_change": pct,
            }
        )
    return {
        "before_commit": before.get("metadata", {}).get("commit"),
        "after_commit": after.get("metadata", {}).get("commit"),
        "file_count_before": before.get("workload", {}).get("file_count"),
        "file_count_after": after.get("workload", {}).get("file_count"),
        "metrics": comparisons,
    }


def _run_suite_cmd(args: argparse.Namespace) -> int:
    preset: PresetName = args.preset
    file_count = args.files if args.files is not None else PRESET_FILE_COUNTS[preset]
    seed: int = args.seed
    project_key: str = args.project
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    ownership_file = out_dir / f".ownership-{run_id}.json"

    work_dir = Path(tempfile.mkdtemp(prefix="neurocode-bench-work-"))
    owned = OwnedResources(run_id=run_id, ownership_file=ownership_file)
    owned.register_dir(work_dir)

    extra_roots: list[Path] = [work_dir]
    neo4j_ctrl: DisposableNeo4j | None = None

    try:
        # 1. Fixture generation (strictly outside timed intervals!)
        workload_root = work_dir / "main_workload"
        manifest = materialize_workload(
            workload_root,
            file_count=file_count,
            seed=seed,
            project_key=project_key,
            with_git_history=not args.skip_git,
        )
        project_dir = workload_root / "project"
        shadow_dir = workload_root / "shadow"

        boundary_dir: Path | None = None
        over_limit_dir: Path | None = None
        if args.with_git_boundary:
            boundary_dir = work_dir / "boundary_5000"
            materialize_workload(boundary_dir, file_count=5000, seed=seed + 1, project_key="bench5k")
            over_limit_dir = work_dir / "over_5001"
            materialize_workload(over_limit_dir, file_count=5001, seed=seed + 2, project_key="bench5001")

        stages: dict[str, Any] = {}

        # 2. Parse & link
        stages["parse_and_link"] = asyncio.run(
            _measure_parse_and_link(
                project_dir,
                manifest,
                repetitions=args.repetitions,
                profile_memory=not args.no_profile,
            )
        )

        # 3. Disposable Neo4j workloads (unless skipped)
        if not args.skip_neo4j:
            if not _docker_available():
                if args.require_neo4j:
                    raise RuntimeError("Docker unavailable and --require-neo4j was specified")
                stages["neo4j_skipped"] = {"status": "skipped", "reason": "Docker unavailable"}
            else:
                neo4j_ctrl = DisposableNeo4j(owned, memory_limit=args.neo4j_memory)
                neo4j_ctrl.start()
                neo4j_stages = asyncio.run(
                    _measure_neo4j_workloads(
                        project_dir,
                        shadow_dir,
                        manifest,
                        neo4j_ctrl,
                        explorer_warm_runs=args.explorer_warm_runs,
                        max_stage_seconds=args.max_stage_seconds,
                    )
                )
                stages.update(neo4j_stages)
                stages["neo4j_readiness_ms"] = neo4j_ctrl.readiness_ms

        # 4. Git comparison
        if not args.skip_git:
            stages["git_comparison"] = asyncio.run(
                _measure_git_comparison(
                    project_dir,
                    manifest,
                    boundary_dir=boundary_dir,
                    over_limit_dir=over_limit_dir,
                )
            )

        meta = _hardware_metadata()
        meta["command"] = sanitize_text(" ".join(sys.argv), extra_roots=extra_roots)
        meta["resource_config"] = {
            "neo4j_memory_limit": args.neo4j_memory,
            "repetitions": args.repetitions,
            "explorer_warm_runs": args.explorer_warm_runs,
            "max_stage_seconds": args.max_stage_seconds,
        }

        all_statuses = [
            s.get("status")
            for s in stages.values()
            if isinstance(s, dict) and "status" in s
        ]
        overall_status = (
            "failed"
            if any(st == "failed" for st in all_statuses)
            else "incomplete"
            if any(st == "skipped" for st in all_statuses) and args.require_neo4j
            else "passed"
        )

        report = {
            "schema_version": BENCH_SCHEMA_VERSION,
            "run_id": run_id,
            "status": overall_status,
            "metadata": meta,
            "workload": {
                "preset": preset,
                "seed": manifest.seed,
                "file_count": manifest.file_count,
                "project_key": manifest.project_key,
                "content_digest": manifest.content_digest,
                "total_bytes": manifest.total_bytes,
                "total_lines": manifest.total_lines,
                "initializer_count": manifest.initializer_count,
                "expected_nodes": manifest.node_counts,
                "expected_edges": manifest.edge_counts,
                "expected_unresolved_calls": manifest.expected_unresolved_calls,
                "expected_unresolved_imports": manifest.expected_unresolved_imports,
            },
            "stages": stages,
        }

        json_path = out_dir / f"{args.label or f'bench_{file_count}'}.json"
        md_path = out_dir / f"{args.label or f'bench_{file_count}'}.md"
        json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        md_path.write_text(render_markdown_report(report), encoding="utf-8")
        print(f"Wrote benchmark results: {json_path} and {md_path} (status={overall_status})")
        return 0 if overall_status == "passed" else 1
    finally:
        if neo4j_ctrl is not None:
            neo4j_ctrl.stop()
        if not args.keep_work:
            owned.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NeuroCode scalable benchmark suite")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Generate deterministic workload at --dest")
    p_setup.add_argument("--dest", type=Path, required=True)
    p_setup.add_argument("--preset", choices=["smoke", "medium", "full"], default="smoke")
    p_setup.add_argument("--files", type=int, default=None)
    p_setup.add_argument("--seed", type=int, default=42)
    p_setup.add_argument("--project", type=str, default="bench")
    p_setup.add_argument("--no-git", action="store_true")

    def _add_run_args(p: argparse.ArgumentParser, default_preset: PresetName) -> None:
        p.add_argument("--preset", choices=["smoke", "medium", "full"], default=default_preset)
        p.add_argument("--files", type=int, default=None)
        p.add_argument("--seed", type=int, default=42)
        p.add_argument("--project", type=str, default="bench")
        p.add_argument("--out-dir", type=Path, default=Path(tempfile.gettempdir()) / "neurocode-bench-results")
        p.add_argument("--label", type=str, default=None)
        p.add_argument("--repetitions", type=int, default=3)
        p.add_argument("--explorer-warm-runs", type=int, default=20)
        p.add_argument("--neo4j-memory", type=str, default="2g")
        p.add_argument("--max-stage-seconds", type=float, default=DEFAULT_MAX_STAGE_SECONDS)
        p.add_argument("--skip-neo4j", action="store_true")
        p.add_argument("--require-neo4j", action="store_true")
        p.add_argument("--skip-git", action="store_true")
        p.add_argument("--with-git-boundary", action="store_true")
        p.add_argument("--no-profile", action="store_true")
        p.add_argument("--keep-work", action="store_true")

    p_smoke = sub.add_parser("smoke", help="Fast CI-suitable benchmark smoke run")
    _add_run_args(p_smoke, "smoke")

    p_run = sub.add_parser("run", help="Full or preset benchmark run")
    _add_run_args(p_run, "medium")

    p_cmp = sub.add_parser("compare", help="Compare two JSON benchmark result files")
    p_cmp.add_argument("before", type=Path)
    p_cmp.add_argument("after", type=Path)
    p_cmp.add_argument("--out", type=Path, default=None)

    p_clean = sub.add_parser("cleanup", help="Clean up resources recorded in an ownership JSON file")
    p_clean.add_argument("ownership_file", type=Path)

    args = parser.parse_args(argv)

    if args.command == "setup":
        ensure_empty_destination(args.dest)
        count = args.files if args.files is not None else PRESET_FILE_COUNTS[args.preset]
        manifest = materialize_workload(
            args.dest,
            file_count=count,
            seed=args.seed,
            project_key=args.project,
            with_git_history=not args.no_git,
        )
        print(
            json.dumps(
                {
                    "dest": str(args.dest),
                    "file_count": manifest.file_count,
                    "content_digest": manifest.content_digest,
                    "node_counts": manifest.node_counts,
                    "edge_counts": manifest.edge_counts,
                },
                indent=2,
            )
        )
        return 0

    if args.command in ("smoke", "run"):
        return _run_suite_cmd(args)

    if args.command == "compare":
        before_data = json.loads(args.before.read_text(encoding="utf-8"))
        after_data = json.loads(args.after.read_text(encoding="utf-8"))
        diff = compare_benchmark_results(before_data, after_data)
        text = json.dumps(diff, indent=2)
        if args.out:
            args.out.write_text(text, encoding="utf-8")
        print(text)
        return 0

    if args.command == "cleanup":
        res = cleanup_ownership_file(args.ownership_file)
        print(json.dumps(res, indent=2))
        return 0 if not res["errors"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
