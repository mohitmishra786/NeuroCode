#!/usr/bin/env python3
"""Deterministic synthetic Python codebase, edit-plan, and Git-history generator.

Generates exact Python file counts (including ``__init__.py`` files) for smoke,
1,000-file, and 10,000-file benchmarks with a fixed seed, stable relative POSIX
paths, an explicit project key, a companion shadow project sharing matching
relative paths, named probes with hand-derived answers, an edit plan covering
incremental/watcher/failure scenarios, and a Git history plan.

Expectations (bytes, lines, node counts, edge counts, and unresolved references)
are calculated analytically from generation rules without invoking production
parsers.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

MANIFEST_SCHEMA_VERSION = 1

PresetName = Literal["smoke", "medium", "full"]
PRESET_FILE_COUNTS: dict[PresetName, int] = {
    "smoke": 120,
    "medium": 1000,
    "full": 10000,
}

# Fixed number of files in the `probes/` package tree.
PROBE_FILE_COUNT = 24


@dataclass(slots=True)
class ProbeExpectation:
    """Hand-derived expected answers for a named structural probe."""

    name: str
    node_id: str
    kind: str
    description: str
    expected_direct_callers: list[str] = field(default_factory=list)
    expected_direct_callees: list[str] = field(default_factory=list)
    expected_affected_tests: list[str] = field(default_factory=list)
    expected_min_depth_by_node: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class EditStepSpec:
    """One deterministic edit operation in the workload edit plan."""

    name: str
    kind: Literal[
        "comment",
        "leaf_body",
        "shared_dependency",
        "add_missing_module",
        "delete_file",
        "rename_file",
        "package_init",
        "burst",
        "offline",
        "controlled_failure_retry",
    ]
    relative_paths: list[str]
    description: str
    expected_semantic_change: bool


@dataclass(slots=True)
class GitCommitSpec:
    """One named commit in the generated Git history."""

    label: str
    sha: str
    changed_files: list[str]
    description: str


@dataclass(slots=True)
class WorkloadManifest:
    """Versioned, path-independent manifest for a generated workload."""

    schema_version: int
    seed: int
    file_count: int
    project_key: str
    shadow_project_key: str
    content_digest: str
    total_bytes: int
    total_lines: int
    initializer_count: int
    node_counts: dict[str, int]
    edge_counts: dict[str, int]
    expected_unresolved_calls: int
    expected_unresolved_imports: int
    probes: dict[str, ProbeExpectation]
    edit_plan: list[EditStepSpec]
    git_commits: list[GitCommitSpec] = field(default_factory=list)
    workload_parameters: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seed": self.seed,
            "file_count": self.file_count,
            "project_key": self.project_key,
            "shadow_project_key": self.shadow_project_key,
            "content_digest": self.content_digest,
            "total_bytes": self.total_bytes,
            "total_lines": self.total_lines,
            "initializer_count": self.initializer_count,
            "node_counts": dict(self.node_counts),
            "edge_counts": dict(self.edge_counts),
            "expected_unresolved_calls": self.expected_unresolved_calls,
            "expected_unresolved_imports": self.expected_unresolved_imports,
            "probes": {k: asdict(v) for k, v in self.probes.items()},
            "edit_plan": [asdict(step) for step in self.edit_plan],
            "git_commits": [asdict(c) for c in self.git_commits],
            "workload_parameters": dict(self.workload_parameters),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkloadManifest:
        return cls(
            schema_version=int(data["schema_version"]),
            seed=int(data["seed"]),
            file_count=int(data["file_count"]),
            project_key=str(data["project_key"]),
            shadow_project_key=str(data["shadow_project_key"]),
            content_digest=str(data["content_digest"]),
            total_bytes=int(data["total_bytes"]),
            total_lines=int(data["total_lines"]),
            initializer_count=int(data["initializer_count"]),
            node_counts={str(k): int(v) for k, v in data["node_counts"].items()},
            edge_counts={str(k): int(v) for k, v in data["edge_counts"].items()},
            expected_unresolved_calls=int(data["expected_unresolved_calls"]),
            expected_unresolved_imports=int(data["expected_unresolved_imports"]),
            probes={
                str(k): ProbeExpectation(**v) for k, v in data["probes"].items()
            },
            edit_plan=[EditStepSpec(**step) for step in data["edit_plan"]],
            git_commits=[GitCommitSpec(**c) for c in data.get("git_commits", [])],
            workload_parameters=dict(data.get("workload_parameters", {})),
        )


def ensure_empty_destination(dest: Path) -> None:
    """Fail safely if ``dest`` already exists and is non-empty or is a file."""
    if dest.exists():
        if not dest.is_dir():
            raise FileExistsError(f"Destination exists and is not a directory: {dest}")
        if any(dest.iterdir()):
            raise FileExistsError(f"Destination directory is not empty: {dest}")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_tree_digest(files: dict[str, bytes]) -> str:
    """Compute a root-independent SHA-256 digest over relative POSIX paths and bytes."""
    hasher = hashlib.sha256()
    for rel_path in sorted(files):
        file_hash = _sha256_bytes(files[rel_path])
        hasher.update(rel_path.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(file_hash.encode("ascii"))
        hasher.update(b"\n")
    return hasher.hexdigest()


class _ExpectationAccumulator:
    """Tracks analytical node, edge, and unresolved counts strictly from templates."""

    def __init__(self, project_key: str) -> None:
        self.project_key = project_key
        self.packages: set[str] = set()
        self.modules: set[str] = set()
        self.classes: set[str] = set()
        self.functions: set[str] = set()
        self.variables: set[str] = set()
        self.contains_edges: set[tuple[str, str]] = set()
        self.defines_edges: set[tuple[str, str]] = set()
        self.imports_edges: set[tuple[str, str]] = set()
        self.calls_edges: set[tuple[str, str]] = set()
        self.inherits_edges: set[tuple[str, str]] = set()
        self.unresolved_calls: int = 0
        self.unresolved_imports: int = 0

    def add_package(self, pkg_rel: str, parent_pkg_rel: str | None = None) -> str:
        pkg_id = f"{self.project_key}::{pkg_rel}"
        self.packages.add(pkg_id)
        if parent_pkg_rel is not None:
            self.contains_edges.add((f"{self.project_key}::{parent_pkg_rel}", pkg_id))
        return pkg_id

    def add_module(self, rel_path: str, parent_pkg_rel: str | None = None) -> str:
        mod_id = f"{self.project_key}::{rel_path}"
        self.modules.add(mod_id)
        if parent_pkg_rel is not None:
            self.contains_edges.add((f"{self.project_key}::{parent_pkg_rel}", mod_id))
        return mod_id

    def add_class(self, mod_rel: str, cls_name: str, base_ids: list[str] | None = None) -> str:
        mod_id = f"{self.project_key}::{mod_rel}"
        cls_id = f"{mod_id}::{cls_name}"
        self.classes.add(cls_id)
        self.contains_edges.add((mod_id, cls_id))
        for base_id in base_ids or []:
            self.inherits_edges.add((cls_id, base_id))
        return cls_id

    def add_method(self, mod_rel: str, cls_name: str, method_name: str) -> str:
        cls_id = f"{self.project_key}::{mod_rel}::{cls_name}"
        fn_id = f"{cls_id}::{method_name}"
        self.functions.add(fn_id)
        self.contains_edges.add((cls_id, fn_id))
        return fn_id

    def add_function(self, mod_rel: str, fn_name: str) -> str:
        mod_id = f"{self.project_key}::{mod_rel}"
        fn_id = f"{mod_id}::{fn_name}"
        self.functions.add(fn_id)
        self.contains_edges.add((mod_id, fn_id))
        return fn_id

    def add_variable(self, mod_rel: str, var_name: str, *, cls_name: str | None = None) -> str:
        parent_id = (
            f"{self.project_key}::{mod_rel}::{cls_name}"
            if cls_name
            else f"{self.project_key}::{mod_rel}"
        )
        var_id = f"{parent_id}::{var_name}"
        self.variables.add(var_id)
        self.defines_edges.add((parent_id, var_id))
        return var_id

    def add_import(
        self,
        mod_rel: str,
        target_mod_rel: str,
        symbol_ids: list[str] | None = None,
    ) -> None:
        mod_id = f"{self.project_key}::{mod_rel}"
        target_mod_id = f"{self.project_key}::{target_mod_rel}"
        self.imports_edges.add((mod_id, target_mod_id))
        for sym_id in symbol_ids or []:
            self.imports_edges.add((mod_id, sym_id))

    def add_call(self, caller_id: str, callee_id: str) -> None:
        self.calls_edges.add((caller_id, callee_id))


def _choose_scale_layout(remaining: int) -> tuple[int, int]:
    """Choose deterministic (domains, subpackages_per_domain) fitting inside ``remaining``.

    Initializers needed = 1 (scale_pkg/__init__.py) + domains + domains * subs.
    """
    if remaining < 5:
        raise ValueError(f"remaining scale files must be >= 5, got {remaining}")
    if remaining <= 120:
        domains, subs = 4, 2  # 1 + 4 + 8 = 13 initializers
    elif remaining <= 1200:
        domains, subs = 10, 5  # 1 + 10 + 50 = 61 initializers
    else:
        domains, subs = 20, 10  # 1 + 20 + 200 = 221 initializers
    init_total = 1 + domains + domains * subs
    if init_total >= remaining:
        domains, subs = 1, 1
    return domains, subs


def build_workload_spec(
    file_count: int = 120,
    *,
    seed: int = 42,
    project_key: str = "bench",
    fanin_cap: int = 40,
    fanout_cap: int = 40,
) -> tuple[dict[str, bytes], dict[str, bytes], WorkloadManifest]:
    """Construct exact file maps and analytical expectations for a workload."""
    if file_count < PROBE_FILE_COUNT + 5:
        raise ValueError(
            f"file_count must be at least {PROBE_FILE_COUNT + 5}, got {file_count}"
        )

    rng = random.Random(seed)
    files: dict[str, str] = {}
    acc = _ExpectationAccumulator(project_key)

    def reg_pkg(rel: str, parent: str | None = None) -> None:
        acc.add_package(rel, parent)
        init_rel = f"{rel}/__init__.py"
        files[init_rel] = f'"""Package {rel}."""\n'
        acc.add_module(init_rel, rel)

    # ------------------------------------------------------------------
    # 1. Fixed 24-file `probes/` subtree with hand-derived probes
    # ------------------------------------------------------------------
    reg_pkg("probes")
    reg_pkg("probes/pkg_a", "probes")
    reg_pkg("probes/diamond", "probes")
    reg_pkg("probes/cycle", "probes")
    reg_pkg("probes/hub", "probes")
    reg_pkg("probes/isolated", "probes")
    reg_pkg("probes/tests", "probes")

    # probes/pkg_a/leaf.py
    files["probes/pkg_a/leaf.py"] = (
        "LEAF_VERSION = 1\n\n\n"
        "def leaf_op(x: int) -> int:\n"
        "    return x + LEAF_VERSION\n\n\n"
        "class HelperBox:\n"
        "    tag: str = 'box'\n\n"
        "    def value(self, x: int) -> int:\n"
        "        return x * 2\n"
    )
    acc.add_module("probes/pkg_a/leaf.py", "probes/pkg_a")
    acc.add_variable("probes/pkg_a/leaf.py", "LEAF_VERSION")
    leaf_op_id = acc.add_function("probes/pkg_a/leaf.py", "leaf_op")
    box_cls_id = acc.add_class("probes/pkg_a/leaf.py", "HelperBox")
    acc.add_variable("probes/pkg_a/leaf.py", "tag", cls_name="HelperBox")
    acc.add_method("probes/pkg_a/leaf.py", "HelperBox", "value")

    # probes/pkg_a/shared.py
    files["probes/pkg_a/shared.py"] = (
        "def shared_core(x: int) -> int:\n"
        "    return x + 10\n"
    )
    acc.add_module("probes/pkg_a/shared.py", "probes/pkg_a")
    shared_core_id = acc.add_function("probes/pkg_a/shared.py", "shared_core")

    # probes/pkg_a/mid.py (uses import alias)
    files["probes/pkg_a/mid.py"] = (
        "from probes.pkg_a.leaf import leaf_op\n"
        "from probes.pkg_a.shared import shared_core as core_alias\n\n\n"
        "def run_mid(x: int) -> int:\n"
        "    return leaf_op(x) + core_alias(x)\n"
    )
    acc.add_module("probes/pkg_a/mid.py", "probes/pkg_a")
    run_mid_id = acc.add_function("probes/pkg_a/mid.py", "run_mid")
    acc.add_import("probes/pkg_a/mid.py", "probes/pkg_a/leaf.py", [leaf_op_id])
    acc.add_import("probes/pkg_a/mid.py", "probes/pkg_a/shared.py", [shared_core_id])
    acc.add_call(run_mid_id, leaf_op_id)
    acc.add_call(run_mid_id, shared_core_id)

    # probes/pkg_a/top.py
    files["probes/pkg_a/top.py"] = (
        "from probes.pkg_a.mid import run_mid\n\n\n"
        "def entry(x: int) -> int:\n"
        "    return run_mid(x)\n"
    )
    acc.add_module("probes/pkg_a/top.py", "probes/pkg_a")
    entry_id = acc.add_function("probes/pkg_a/top.py", "entry")
    acc.add_import("probes/pkg_a/top.py", "probes/pkg_a/mid.py", [run_mid_id])
    acc.add_call(entry_id, run_mid_id)

    # probes/pkg_a/models.py (inheritance)
    files["probes/pkg_a/models.py"] = (
        "class BaseModel:\n"
        "    def kind(self) -> str:\n"
        "        return 'base'\n\n\n"
        "class DerivedModel(BaseModel):\n"
        "    def kind(self) -> str:\n"
        "        return 'derived'\n"
    )
    acc.add_module("probes/pkg_a/models.py", "probes/pkg_a")
    base_model_id = acc.add_class("probes/pkg_a/models.py", "BaseModel")
    acc.add_method("probes/pkg_a/models.py", "BaseModel", "kind")
    acc.add_class("probes/pkg_a/models.py", "DerivedModel", [base_model_id])
    acc.add_method("probes/pkg_a/models.py", "DerivedModel", "kind")

    # probes/pkg_a/unresolved_mod.py (exact known unresolved import + call)
    files["probes/pkg_a/unresolved_mod.py"] = (
        "from nonexistent_probe_pkg.dep import ghost_fn\n\n\n"
        "def probe_unresolved(x: int) -> int:\n"
        "    return ghost_fn(x)\n"
    )
    acc.add_module("probes/pkg_a/unresolved_mod.py", "probes/pkg_a")
    acc.add_function("probes/pkg_a/unresolved_mod.py", "probe_unresolved")
    acc.unresolved_imports += 1
    acc.unresolved_calls += 1

    # probes/diamond/{base,left,right,sink}.py
    files["probes/diamond/base.py"] = "def diamond_base(x: int) -> int:\n    return x\n"
    acc.add_module("probes/diamond/base.py", "probes/diamond")
    diamond_base_id = acc.add_function("probes/diamond/base.py", "diamond_base")

    files["probes/diamond/left.py"] = (
        "from probes.diamond.base import diamond_base\n\n\n"
        "def left_fn(x: int) -> int:\n"
        "    return diamond_base(x) + 1\n"
    )
    acc.add_module("probes/diamond/left.py", "probes/diamond")
    left_fn_id = acc.add_function("probes/diamond/left.py", "left_fn")
    acc.add_import("probes/diamond/left.py", "probes/diamond/base.py", [diamond_base_id])
    acc.add_call(left_fn_id, diamond_base_id)

    files["probes/diamond/right.py"] = (
        "from probes.diamond.base import diamond_base\n\n\n"
        "def right_fn(x: int) -> int:\n"
        "    return diamond_base(x) + 2\n"
    )
    acc.add_module("probes/diamond/right.py", "probes/diamond")
    right_fn_id = acc.add_function("probes/diamond/right.py", "right_fn")
    acc.add_import("probes/diamond/right.py", "probes/diamond/base.py", [diamond_base_id])
    acc.add_call(right_fn_id, diamond_base_id)

    files["probes/diamond/sink.py"] = (
        "from probes.diamond.left import left_fn\n"
        "from probes.diamond.right import right_fn\n\n\n"
        "def combine(x: int) -> int:\n"
        "    return left_fn(x) + right_fn(x)\n"
    )
    acc.add_module("probes/diamond/sink.py", "probes/diamond")
    combine_id = acc.add_function("probes/diamond/sink.py", "combine")
    acc.add_import("probes/diamond/sink.py", "probes/diamond/left.py", [left_fn_id])
    acc.add_import("probes/diamond/sink.py", "probes/diamond/right.py", [right_fn_id])
    acc.add_call(combine_id, left_fn_id)
    acc.add_call(combine_id, right_fn_id)

    # probes/cycle/{node_a,node_b,node_c}.py (3-cycle)
    acc.add_module("probes/cycle/node_a.py", "probes/cycle")
    cycle_a_id = acc.add_function("probes/cycle/node_a.py", "cycle_a")
    acc.add_module("probes/cycle/node_b.py", "probes/cycle")
    cycle_b_id = acc.add_function("probes/cycle/node_b.py", "cycle_b")
    acc.add_module("probes/cycle/node_c.py", "probes/cycle")
    cycle_c_id = acc.add_function("probes/cycle/node_c.py", "cycle_c")

    files["probes/cycle/node_a.py"] = (
        "from probes.cycle.node_b import cycle_b\n\n\n"
        "def cycle_a(n: int) -> int:\n"
        "    return 0 if n <= 0 else cycle_b(n - 1)\n"
    )
    acc.add_import("probes/cycle/node_a.py", "probes/cycle/node_b.py", [cycle_b_id])
    acc.add_call(cycle_a_id, cycle_b_id)

    files["probes/cycle/node_b.py"] = (
        "from probes.cycle.node_c import cycle_c\n\n\n"
        "def cycle_b(n: int) -> int:\n"
        "    return 0 if n <= 0 else cycle_c(n - 1)\n"
    )
    acc.add_import("probes/cycle/node_b.py", "probes/cycle/node_c.py", [cycle_c_id])
    acc.add_call(cycle_b_id, cycle_c_id)

    files["probes/cycle/node_c.py"] = (
        "from probes.cycle.node_a import cycle_a\n\n\n"
        "def cycle_c(n: int) -> int:\n"
        "    return 0 if n <= 0 else cycle_a(n - 1)\n"
    )
    acc.add_import("probes/cycle/node_c.py", "probes/cycle/node_a.py", [cycle_a_id])
    acc.add_call(cycle_c_id, cycle_a_id)

    # probes/hub/hub_core.py (high fan-in target)
    files["probes/hub/hub_core.py"] = (
        "def hub_target(x: int) -> int:\n"
        "    return x * 3\n"
    )
    acc.add_module("probes/hub/hub_core.py", "probes/hub")
    hub_target_id = acc.add_function("probes/hub/hub_core.py", "hub_target")

    # probes/isolated/alone.py (independent branch)
    files["probes/isolated/alone.py"] = (
        "def isolated_fn(x: int) -> int:\n"
        "    return x\n"
    )
    acc.add_module("probes/isolated/alone.py", "probes/isolated")
    isolated_fn_id = acc.add_function("probes/isolated/alone.py", "isolated_fn")

    # probes/tests/test_probes.py
    files["probes/tests/test_probes.py"] = (
        "from probes.pkg_a.top import entry\n"
        "from probes.diamond.sink import combine\n"
        "from probes.hub.hub_core import hub_target\n\n\n"
        "def test_top_flow() -> None:\n"
        "    assert entry(1) == 13\n\n\n"
        "def test_diamond() -> None:\n"
        "    assert combine(1) == 5\n\n\n"
        "def test_hub() -> None:\n"
        "    assert hub_target(2) == 6\n"
    )
    acc.add_module("probes/tests/test_probes.py", "probes/tests")
    test_top_id = acc.add_function("probes/tests/test_probes.py", "test_top_flow")
    test_diamond_id = acc.add_function("probes/tests/test_probes.py", "test_diamond")
    test_hub_id = acc.add_function("probes/tests/test_probes.py", "test_hub")
    acc.add_import("probes/tests/test_probes.py", "probes/pkg_a/top.py", [entry_id])
    acc.add_import("probes/tests/test_probes.py", "probes/diamond/sink.py", [combine_id])
    acc.add_import("probes/tests/test_probes.py", "probes/hub/hub_core.py", [hub_target_id])
    acc.add_call(test_top_id, entry_id)
    acc.add_call(test_diamond_id, combine_id)
    acc.add_call(test_hub_id, hub_target_id)

    # Defer probes/hub/fanout.py body until we generate scale modules so fanout_dispatcher
    # can import and call deterministic scale helpers!
    acc.add_module("probes/hub/fanout.py", "probes/hub")
    fanout_disp_id = acc.add_function("probes/hub/fanout.py", "fanout_dispatcher")

    assert len(files) + 1 == PROBE_FILE_COUNT, (
        f"Expected {PROBE_FILE_COUNT} probe files (including fanout.py), got {len(files) + 1}"
    )

    # ------------------------------------------------------------------
    # 2. Scaled nested packages & modules (`scale_pkg/`)
    # ------------------------------------------------------------------
    remaining = file_count - PROBE_FILE_COUNT
    domains, subs = _choose_scale_layout(remaining)

    reg_pkg("scale_pkg")
    leaf_packages: list[str] = []
    for d in range(domains):
        d_rel = f"scale_pkg/domain_{d:02d}"
        reg_pkg(d_rel, "scale_pkg")
        for s in range(subs):
            s_rel = f"{d_rel}/sub_{s:02d}"
            reg_pkg(s_rel, d_rel)
            leaf_packages.append(s_rel)

    scale_init_count = 1 + domains + domains * subs
    regular_count = remaining - scale_init_count
    assert regular_count >= 1

    # Track generated scale modules so each can import an earlier module (acyclic DAG)
    scale_modules: list[tuple[str, str, str, str]] = []  # (mod_rel, dotted, fn_name, fn_id)
    hub_fanin_callers: list[str] = [test_hub_id]
    hub_fanin_tests: list[str] = [test_hub_id]
    fanout_targets: list[tuple[str, str, str]] = []  # (dotted, fn_name, fn_id)

    # First reserve module indices for fanin & fanout
    effective_fanin = min(fanin_cap, max(1, regular_count // 5))
    effective_fanout = min(fanout_cap, max(1, regular_count // 5))

    for idx in range(regular_count):
        pkg_rel = leaf_packages[idx % len(leaf_packages)]
        is_test_mod = (idx % 10 == 9)
        stem = f"test_unit_{idx:05d}" if is_test_mod else f"mod_{idx:05d}"
        mod_rel = f"{pkg_rel}/{stem}.py"
        dotted = f"{pkg_rel.replace('/', '.')}.{stem}"
        fn_name = f"test_case_{idx:05d}" if is_test_mod else f"compute_{idx:05d}"
        helper_name = f"helper_{idx:05d}"
        cls_name = f"Component_{idx:05d}"
        var_name = f"SCALE_CONST_{idx:05d}"

        acc.add_module(mod_rel, pkg_rel)
        acc.add_variable(mod_rel, var_name)

        # Deterministic properties per module
        inherits_base = (idx % 4 == 0) and not is_test_mod
        cls_id = acc.add_class(
            mod_rel,
            cls_name,
            [base_model_id] if inherits_base else None,
        )
        method_id = acc.add_method(mod_rel, cls_name, "execute")
        helper_id = acc.add_function(mod_rel, helper_name)
        fn_id = acc.add_function(mod_rel, fn_name)

        imports_lines: list[str] = []
        body_expr_parts: list[str] = [f"x + {var_name}"]

        if inherits_base:
            imports_lines.append("from probes.pkg_a.models import BaseModel")
            acc.add_import(mod_rel, "probes/pkg_a/models.py", [base_model_id])

        # Local helper call from primary function
        acc.add_call(fn_id, helper_id)

        # Link to an earlier scale module to form multi-hop chains
        if scale_modules:
            prev_idx = rng.randrange(max(0, len(scale_modules) - 8), len(scale_modules))
            prev_rel, prev_dot, prev_fn, prev_fn_id = scale_modules[prev_idx]
            imports_lines.append(f"from {prev_dot} import {prev_fn}")
            acc.add_import(mod_rel, prev_rel, [prev_fn_id])
            acc.add_call(fn_id, prev_fn_id)
            body_expr_parts.append(f"{prev_fn}(x)")

        # High fan-in callers into probes/hub/hub_core.py::hub_target
        if idx < effective_fanin:
            imports_lines.append("from probes.hub.hub_core import hub_target")
            acc.add_import(mod_rel, "probes/hub/hub_core.py", [hub_target_id])
            acc.add_call(fn_id, hub_target_id)
            body_expr_parts.append("hub_target(x)")
            hub_fanin_callers.append(fn_id)
            if is_test_mod:
                hub_fanin_tests.append(fn_id)

        # Deterministic unresolved call on every 20th module (analytically tracked)
        if idx % 20 == 19:
            body_expr_parts.append(f"dynamic_hook_{idx:05d}(x)")
            acc.unresolved_calls += 1

        # Build clean canonical source text
        cls_base = "(BaseModel)" if inherits_base else ""
        import_block = ("\n".join(imports_lines) + "\n\n\n") if imports_lines else ""
        if is_test_mod:
            fn_code = (
                f"def {fn_name}(x: int = 1) -> None:\n"
                f"    _ = {helper_name}(x)\n"
                + (
                    f"    _ = {body_expr_parts[1]}\n"
                    if len(body_expr_parts) > 1
                    else ""
                )
                + (
                    f"    _ = {body_expr_parts[2]}\n"
                    if len(body_expr_parts) > 2
                    else ""
                )
                + (
                    f"    _ = {body_expr_parts[3]}\n"
                    if len(body_expr_parts) > 3
                    else ""
                )
            )
        else:
            fn_code = (
                f"def {fn_name}(x: int) -> int:\n"
                f"    return {helper_name}(x) + {' + '.join(body_expr_parts)}\n"
            )

        files[mod_rel] = (
            f"{import_block}"
            f"{var_name} = {rng.randint(1, 999)}\n\n\n"
            f"class {cls_name}{cls_base}:\n"
            f"    def execute(self, x: int) -> int:\n"
            f"        return x + 1\n\n\n"
            f"def {helper_name}(x: int) -> int:\n"
            f"    return x * 2\n\n\n"
            f"{fn_code}"
        )

        # Keep method_id referenced so unused-local ruff check never flags it
        _ = (cls_id, method_id)
        scale_modules.append((mod_rel, dotted, fn_name, fn_id))
        if not is_test_mod and len(fanout_targets) < effective_fanout:
            fanout_targets.append((dotted, helper_name, helper_id))

    # Now write probes/hub/fanout.py calling all fanout_targets
    fanout_imports = [
        f"from {dotted} import {hname}" for dotted, hname, _ in fanout_targets
    ]
    fanout_calls = " + ".join(f"{hname}(x)" for _, hname, _ in fanout_targets) or "x"
    for dotted, _, hid in fanout_targets:
        mod_rel = f"{dotted.replace('.', '/')}.py"
        acc.add_import("probes/hub/fanout.py", mod_rel, [hid])
        acc.add_call(fanout_disp_id, hid)

    files["probes/hub/fanout.py"] = (
        "\n".join(fanout_imports)
        + "\n\n\n"
        + "def fanout_dispatcher(x: int) -> int:\n"
        + f"    return {fanout_calls}\n"
    )

    assert len(files) == file_count, f"Expected {file_count} files, generated {len(files)}"

    # ------------------------------------------------------------------
    # 3. Companion shadow project with matching relative paths
    # ------------------------------------------------------------------
    shadow_key = f"{project_key}_shadow"
    shadow_raw: dict[str, bytes] = {
        "probes/__init__.py": b'"""Shadow probes."""\n',
        "probes/pkg_a/__init__.py": b'"""Shadow pkg_a."""\n',
        "probes/pkg_a/leaf.py": (
            b"def leaf_op(x: int) -> int:\n    return x + 999\n"
        ),
        "probes/pkg_a/shared.py": (
            b"def shared_core(x: int) -> int:\n    return x + 500\n"
        ),
    }

    # ------------------------------------------------------------------
    # 4. Named probes (hand-derived expectations)
    # ------------------------------------------------------------------
    probes: dict[str, ProbeExpectation] = {
        "leaf": ProbeExpectation(
            name="leaf",
            node_id=leaf_op_id,
            kind="function",
            description="Leaf function called by mid.run_mid -> top.entry -> test_top_flow",
            expected_direct_callers=[run_mid_id],
            expected_direct_callees=[],
            expected_affected_tests=[test_top_id],
            expected_min_depth_by_node={
                run_mid_id: 1,
                entry_id: 2,
                test_top_id: 3,
            },
        ),
        "shared": ProbeExpectation(
            name="shared",
            node_id=shared_core_id,
            kind="function",
            description="Shared dependency imported with alias `core_alias` in mid.py",
            expected_direct_callers=[run_mid_id],
            expected_direct_callees=[],
            expected_affected_tests=[test_top_id],
            expected_min_depth_by_node={
                run_mid_id: 1,
                entry_id: 2,
                test_top_id: 3,
            },
        ),
        "diamond": ProbeExpectation(
            name="diamond",
            node_id=diamond_base_id,
            kind="function",
            description="Diamond root with equal-length paths through left_fn and right_fn to combine",
            expected_direct_callers=[left_fn_id, right_fn_id],
            expected_direct_callees=[],
            expected_affected_tests=[test_diamond_id],
            expected_min_depth_by_node={
                left_fn_id: 1,
                right_fn_id: 1,
                combine_id: 2,
                test_diamond_id: 3,
            },
        ),
        "cycle": ProbeExpectation(
            name="cycle",
            node_id=cycle_a_id,
            kind="function",
            description="3-cycle: cycle_a -> cycle_b -> cycle_c -> cycle_a",
            expected_direct_callers=[cycle_c_id],
            expected_direct_callees=[cycle_b_id],
            expected_affected_tests=[],
            expected_min_depth_by_node={cycle_c_id: 1, cycle_b_id: 2},
        ),
        "hub": ProbeExpectation(
            name="hub",
            node_id=hub_target_id,
            kind="function",
            description="High fan-in hub called by probes/tests and scaled callers",
            expected_direct_callers=sorted(hub_fanin_callers),
            expected_direct_callees=[],
            expected_affected_tests=sorted(hub_fanin_tests),
        ),
        "fanout": ProbeExpectation(
            name="fanout",
            node_id=fanout_disp_id,
            kind="function",
            description="High fan-out dispatcher calling generated scale helpers",
            expected_direct_callers=[],
            expected_direct_callees=sorted(hid for _, _, hid in fanout_targets),
        ),
        "isolated": ProbeExpectation(
            name="isolated",
            node_id=isolated_fn_id,
            kind="function",
            description="Isolated branch with zero callers and zero callees",
            expected_direct_callers=[],
            expected_direct_callees=[],
            expected_affected_tests=[],
        ),
        "helper_box": ProbeExpectation(
            name="helper_box",
            node_id=box_cls_id,
            kind="class",
            description="Sample class with variable and method for source/explorer checks",
        ),
    }

    # ------------------------------------------------------------------
    # 5. Deterministic edit plan
    # ------------------------------------------------------------------
    last_scale_rel = scale_modules[-1][0]
    burst_paths = [m[0] for m in scale_modules[: min(10, len(scale_modules))]]
    edit_plan = [
        EditStepSpec(
            name="comment_only",
            kind="comment",
            relative_paths=["probes/pkg_a/leaf.py"],
            description="Append comment to leaf.py without changing AST semantics",
            expected_semantic_change=False,
        ),
        EditStepSpec(
            name="leaf_body",
            kind="leaf_body",
            relative_paths=["probes/pkg_a/leaf.py"],
            description="Modify leaf_op return value in probes/pkg_a/leaf.py",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="shared_dependency",
            kind="shared_dependency",
            relative_paths=["probes/pkg_a/shared.py"],
            description="Modify shared_core body (affects aliased importer mid.py)",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="add_missing_module",
            kind="add_missing_module",
            relative_paths=[
                "nonexistent_probe_pkg/__init__.py",
                "nonexistent_probe_pkg/dep.py",
            ],
            description="Create previously missing module so unresolved_mod.py resolves",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="delete_file",
            kind="delete_file",
            relative_paths=[last_scale_rel],
            description="Delete last generated scale module",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="rename_file",
            kind="rename_file",
            relative_paths=[
                "probes/isolated/alone.py",
                "probes/isolated/relocated_alone.py",
            ],
            description="Rename probes/isolated/alone.py -> probes/isolated/relocated_alone.py",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="package_init_change",
            kind="package_init",
            relative_paths=["probes/isolated/__init__.py"],
            description="Update docstring in package initializer probes/isolated/__init__.py",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="burst_edits",
            kind="burst",
            relative_paths=burst_paths,
            description=f"Modify {len(burst_paths)} scale modules in a single burst",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="offline_edits",
            kind="offline",
            relative_paths=["probes/diamond/base.py"],
            description="Edit diamond/base.py while backend/watcher are stopped",
            expected_semantic_change=True,
        ),
        EditStepSpec(
            name="controlled_failure_retry",
            kind="controlled_failure_retry",
            relative_paths=["probes/pkg_a/leaf.py"],
            description="Write invalid UTF-8 bytes to trigger IncompleteIngestionError, then restore valid source and retry",
            expected_semantic_change=True,
        ),
    ]

    raw_files = {rel: text.encode("utf-8") for rel, text in files.items()}
    total_bytes = sum(len(b) for b in raw_files.values())
    total_lines = sum(text.count("\n") for text in files.values())
    initializer_count = sum(1 for rel in files if rel.endswith("/__init__.py") or rel == "__init__.py")

    manifest = WorkloadManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        seed=seed,
        file_count=file_count,
        project_key=project_key,
        shadow_project_key=shadow_key,
        content_digest=compute_tree_digest(raw_files),
        total_bytes=total_bytes,
        total_lines=total_lines,
        initializer_count=initializer_count,
        node_counts={
            "Package": len(acc.packages),
            "Module": len(acc.modules),
            "Class": len(acc.classes),
            "Function": len(acc.functions),
            "Variable": len(acc.variables),
        },
        edge_counts={
            "CONTAINS": len(acc.contains_edges),
            "DEFINES": len(acc.defines_edges),
            "IMPORTS": len(acc.imports_edges),
            "CALLS": len(acc.calls_edges),
            "INHERITS": len(acc.inherits_edges),
        },
        expected_unresolved_calls=acc.unresolved_calls,
        expected_unresolved_imports=acc.unresolved_imports,
        probes=probes,
        edit_plan=edit_plan,
        workload_parameters={
            "domains": domains,
            "subpackages_per_domain": subs,
            "regular_scale_modules": regular_count,
            "fanin_cap": effective_fanin,
            "fanout_cap": effective_fanout,
        },
    )
    return raw_files, shadow_raw, manifest


def _git(repo: Path, args: list[str], *, date_iso: str = "2026-01-01T00:00:00+00:00") -> str:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_DATE": date_iso,
        "GIT_COMMITTER_DATE": date_iso,
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def materialize_workload(
    dest: Path,
    *,
    file_count: int = 120,
    seed: int = 42,
    project_key: str = "bench",
    with_git_history: bool = True,
    fanin_cap: int = 40,
    fanout_cap: int = 40,
) -> WorkloadManifest:
    """Write generated project, companion shadow project, manifest, and optional Git history."""
    ensure_empty_destination(dest)
    raw_files, shadow_raw, manifest = build_workload_spec(
        file_count=file_count,
        seed=seed,
        project_key=project_key,
        fanin_cap=fanin_cap,
        fanout_cap=fanout_cap,
    )

    main_dir = dest / "project"
    shadow_dir = dest / "shadow"
    main_dir.mkdir(parents=True, exist_ok=True)
    shadow_dir.mkdir(parents=True, exist_ok=True)

    for rel, content in raw_files.items():
        path = main_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    for rel, content in shadow_raw.items():
        path = shadow_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    if with_git_history:
        _git(main_dir, ["init", "-b", "main"])
        _git(main_dir, ["config", "user.name", "NeuroCode Bench"])
        _git(main_dir, ["config", "user.email", "bench@neurocode.local"])
        _git(main_dir, ["config", "commit.gpgsign", "false"])
        _git(main_dir, ["add", "-A"])
        _git(main_dir, ["commit", "-m", "Base generated workload"], date_iso="2026-01-01T00:00:01+00:00")
        base_sha = _git(main_dir, ["rev-parse", "HEAD"])

        # Commit 2 (small): comment + leaf body edit
        leaf_path = main_dir / "probes/pkg_a/leaf.py"
        leaf_orig = leaf_path.read_text(encoding="utf-8")
        leaf_path.write_text(
            "# benchmark small change\n" + leaf_orig.replace("return x + LEAF_VERSION", "return x + LEAF_VERSION + 1"),
            encoding="utf-8",
        )
        _git(main_dir, ["add", "probes/pkg_a/leaf.py"])
        _git(main_dir, ["commit", "-m", "Small leaf change"], date_iso="2026-01-01T00:00:02+00:00")
        small_sha = _git(main_dir, ["rev-parse", "HEAD"])

        # Commit 3 (broad): edit 20 scale modules + rename isolated/alone.py
        broad_paths: list[str] = []
        scale_candidates = sorted(
            rel for rel in raw_files if rel.startswith("scale_pkg/") and not rel.endswith("__init__.py")
        )[:20]
        for rel in scale_candidates:
            p = main_dir / rel
            p.write_text(p.read_text(encoding="utf-8").replace("return x + 1", "return x + 2"), encoding="utf-8")
            broad_paths.append(rel)
        alone_src = main_dir / "probes/isolated/alone.py"
        alone_dst = main_dir / "probes/isolated/relocated_alone.py"
        shutil.move(str(alone_src), str(alone_dst))
        broad_paths.extend(["probes/isolated/alone.py", "probes/isolated/relocated_alone.py"])
        _git(main_dir, ["add", "-A"])
        _git(main_dir, ["commit", "-m", "Broad change across scale modules and move"], date_iso="2026-01-01T00:00:03+00:00")
        broad_sha = _git(main_dir, ["rev-parse", "HEAD"])

        # Commit 4 (high_degree): modify hub_target and fanout_dispatcher
        hub_p = main_dir / "probes/hub/hub_core.py"
        hub_p.write_text("def hub_target(x: int) -> int:\n    return x * 5\n", encoding="utf-8")
        fan_p = main_dir / "probes/hub/fanout.py"
        fan_p.write_text(
            fan_p.read_text(encoding="utf-8").replace("def fanout_dispatcher(x: int) -> int:\n    return ", "def fanout_dispatcher(x: int) -> int:\n    return 1 + "),
            encoding="utf-8",
        )
        _git(main_dir, ["add", "probes/hub/hub_core.py", "probes/hub/fanout.py"])
        _git(main_dir, ["commit", "-m", "High degree hub and fanout change"], date_iso="2026-01-01T00:00:04+00:00")
        high_sha = _git(main_dir, ["rev-parse", "HEAD"])

        # Reset working tree to base commit so live indexing starts at the manifest baseline!
        _git(main_dir, ["checkout", "-B", "bench_history", high_sha])
        _git(main_dir, ["checkout", "-B", "main", base_sha])

        manifest.git_commits = [
            GitCommitSpec("base", base_sha, [], "Initial baseline workload"),
            GitCommitSpec("small", small_sha, ["probes/pkg_a/leaf.py"], "Small leaf edit"),
            GitCommitSpec("broad", broad_sha, broad_paths, "Broad 20-file edit + module move"),
            GitCommitSpec(
                "high_degree",
                high_sha,
                ["probes/hub/hub_core.py", "probes/hub/fanout.py"],
                "High fan-in and fan-out change",
            ),
        ]

    (dest / "manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2),
        encoding="utf-8",
    )
    return manifest
