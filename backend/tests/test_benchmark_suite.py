"""Fast deterministic tests for the workload generator and benchmark suite."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import benchmark_suite as bs  # noqa: E402
import workload_generator as wg  # noqa: E402

from parser.project_parser import ProjectParser  # noqa: E402


def test_generator_exact_counts_for_smoke_1000_and_10000() -> None:
    """Analytical generator counts exact files (including initializers) at 120, 1000, and 10000."""
    for target in (120, 1000, 10000):
        raw, shadow, manifest = wg.build_workload_spec(
            file_count=target, seed=42, project_key="bench"
        )
        assert len(raw) == target
        assert manifest.file_count == target
        assert manifest.node_counts["Module"] == target
        inits = sum(1 for k in raw if k.endswith("/__init__.py") or k == "__init__.py")
        assert manifest.initializer_count == inits
        assert manifest.node_counts["Package"] == inits
        assert "probes/pkg_a/leaf.py" in shadow
        assert manifest.total_bytes == sum(len(v) for v in raw.values())
        assert manifest.total_lines > target


def test_identical_seeds_different_paths_produce_identical_digest_and_parser_parity(
    tmp_path: Path,
) -> None:
    """Different roots with the same seed yield identical digests and exact ProjectParser parity."""
    dir_a = tmp_path / "alpha_root"
    dir_b = tmp_path / "beta_nested" / "sub_root"

    m_a = wg.materialize_workload(dir_a, file_count=120, seed=77, project_key="p", with_git_history=False)
    m_b = wg.materialize_workload(dir_b, file_count=120, seed=77, project_key="p", with_git_history=False)

    assert m_a.content_digest == m_b.content_digest
    assert m_a.node_counts == m_b.node_counts
    assert m_a.edge_counts == m_b.edge_counts
    assert m_a.expected_unresolved_calls == m_b.expected_unresolved_calls
    assert m_a.expected_unresolved_imports == m_b.expected_unresolved_imports

    # Analytical expectations must match production ProjectParser canonically
    pp = ProjectParser(dir_a / "project", project_key="p")
    packages, modules, relationships = pp.parse_project()
    assert not pp.errors
    assert len(modules) == m_a.file_count
    assert len(packages) == m_a.node_counts["Package"]
    assert sum(len(m.classes) for m in modules) == m_a.node_counts["Class"]
    assert sum(len(m.functions) + sum(len(c.methods) for c in m.classes) for m in modules) == m_a.node_counts["Function"]
    assert sum(len(m.variables) + sum(len(c.class_variables) for c in m.classes) for m in modules) == m_a.node_counts["Variable"]

    edge_counts: dict[str, int] = {}
    for rel in relationships:
        rt = rel.relationship_type.value.upper()
        edge_counts[rt] = edge_counts.get(rt, 0) + 1
    assert edge_counts == m_a.edge_counts
    assert len(pp.unresolved_references) == m_a.expected_unresolved_calls
    assert len(pp.unresolved_imports) == m_a.expected_unresolved_imports


def test_fail_safely_on_occupied_destination(tmp_path: Path) -> None:
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "existing.txt").write_text("keep me", encoding="utf-8")

    with pytest.raises(FileExistsError):
        wg.materialize_workload(occupied, file_count=60, seed=1, with_git_history=False)
    assert (occupied / "existing.txt").read_text(encoding="utf-8") == "keep me"


def test_timing_aggregation_and_small_sample_p95_policy() -> None:
    small = bs.summarize_samples([10.0, 20.0, 30.0])
    assert small["count"] == 3
    assert small["median_ms"] == 20.0
    assert small["p95_ms"] is None
    assert small["p95_estimator"] is None

    large = bs.summarize_samples([float(i) for i in range(1, 21)])
    assert large["count"] == 20
    assert large["p95_ms"] == pytest.approx(19.05, abs=0.01)
    assert large["p95_estimator"] is not None


def test_result_comparison_and_sanitization(tmp_path: Path) -> None:
    before = {
        "metadata": {"commit": "aaa111"},
        "workload": {"file_count": 1000},
        "stages": {
            "parse_and_link": {"total": {"median_ms": 100.0}, "link": {"median_ms": 40.0}},
            "git_comparison": {"eligible_comparisons": {"small": {"compare_and_impact_ms": 50.0}}},
        },
    }
    after = {
        "metadata": {"commit": "bbb222"},
        "workload": {"file_count": 1000},
        "stages": {
            "parse_and_link": {"total": {"median_ms": 75.0}, "link": {"median_ms": 20.0}},
            "git_comparison": {"eligible_comparisons": {"small": {"compare_and_impact_ms": 30.0}}},
        },
    }
    diff = bs.compare_benchmark_results(before, after)
    by_metric = {m["metric"]: m for m in diff["metrics"]}
    assert by_metric["parse_and_link.total.median_ms"]["delta"] == -25.0
    assert by_metric["parse_and_link.total.median_ms"]["pct_change"] == -25.0
    assert by_metric["git.small.compare_and_impact_ms"]["delta"] == -20.0

    # Sanitization strips personal home dir and credentials
    raw_msg = f"path={Path.home()}/secret pwd={bs.BENCH_PASSWORD}"
    clean = bs.sanitize_text(raw_msg)
    assert str(Path.home()) not in clean
    assert bs.BENCH_PASSWORD not in clean
    assert "<HOME>" in clean
    assert "[REDACTED]" in clean

    # Ownership cleanup removes only recorded dir
    owned_dir = tmp_path / "owned_tmp"
    owned_dir.mkdir()
    keep_dir = tmp_path / "unrelated_keep"
    keep_dir.mkdir()
    own_file = tmp_path / "own.json"
    owned = bs.OwnedResources(run_id="r1", ownership_file=own_file)
    owned.register_dir(owned_dir)
    res = bs.cleanup_ownership_file(own_file)
    assert not owned_dir.exists()
    assert keep_dir.exists()
    assert not res["errors"]


def test_benchmark_script_reports_incomplete_parse_failures_nonzero(tmp_path: Path) -> None:
    """scripts/benchmark.py must never swallow parse errors silently."""
    bad_proj = tmp_path / "broken_proj"
    bad_proj.mkdir()
    (bad_proj / "a_good.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    bad_file = bad_proj / "z_bad.py"
    bad_file.write_text("def hidden():\n    return 2\n", encoding="utf-8")
    bad_file.chmod(0o000)
    try:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "benchmark.py"), str(bad_proj)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode != 0
        assert "INCOMPLETE" in proc.stdout or "failed" in proc.stderr.lower()
    finally:
        bad_file.chmod(0o644)


def test_smoke_cli_end_to_end_without_neo4j(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    rc = bs.main(
        [
            "smoke",
            "--files",
            "60",
            "--seed",
            "9",
            "--out-dir",
            str(out_dir),
            "--label",
            "smoke_test",
            "--skip-neo4j",
            "--repetitions",
            "2",
        ]
    )
    assert rc == 0
    report = json.loads((out_dir / "smoke_test.json").read_text(encoding="utf-8"))
    assert report["status"] == "passed"
    assert report["workload"]["file_count"] == 60
    assert report["stages"]["parse_and_link"]["correctness_matches_manifest"] is True
    assert report["stages"]["git_comparison"]["status"] == "passed"
    assert (out_dir / "smoke_test.md").exists()
