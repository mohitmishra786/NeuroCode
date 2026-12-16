"""
Canonical graph golden tests.

Compares ProjectParser output against a hand-derived expected graph for the
canonical_pkg fixture (backend/tests/fixtures/). The expectations were
written by reading the fixture sources directly -- they are NOT generated
from parser output.

Covers the Phase 1 requirements:
- absolute and relative imports (levels 1-3), across packages
- aliased imports and multiple aliases for the same target
- package re-exports through ``__init__.py``
- identical filenames in different packages
- two modules defining identically named functions (save/work)
- local definitions shadowing imports
- imported class constructors
- self-method calls
- nested classes and nested functions
- static/class methods, async and decorated functions
- circular imports
- wildcard imports (must not create speculative symbol edges)
- dynamic attribute access (must stay unresolved and be tracked)
- files with syntax errors (must not crash the pipeline)
- deterministic, validated output (no dangling edge endpoints)
"""

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from parser.models import (
    ClassInfo,
    FunctionInfo,
    ModuleInfo,
    PackageInfo,
    Relationship,
    VariableInfo,
)
from parser.project_parser import ProjectParser

FIXTURE_TEMPLATE = Path(__file__).parent / "fixtures" / "canonical_pkg"
# Explicit project key keeps expected IDs deterministic in the fixture data.
PROJECT_KEY = "canonical"
EXPECTED_PATH = Path(__file__).parent / "fixtures" / "canonical_expected_graph.json"

# (parser, (packages, modules, relationships)) tuple produced by the
# module-scoped ``parsed`` fixture.
ParsedTuple = tuple[
    ProjectParser,
    tuple[list[PackageInfo], list[ModuleInfo], list[Relationship]],
]

# Source locations pinned by hand from canonical_pkg/app/models.py
MODELS_LOCATIONS = {
    "canonical::canonical_pkg/app/models.py::User": 4,
    "canonical::canonical_pkg/app/models.py::User::__init__": 7,
    "canonical::canonical_pkg/app/models.py::User::display_name": 10,
    "canonical::canonical_pkg/app/models.py::Admin": 14,
    "canonical::canonical_pkg/app/models.py::Admin::can_manage": 17,
    "canonical::canonical_pkg/app/models.py::Outer": 21,
    "canonical::canonical_pkg/app/models.py::Outer::Inner": 24,
    "canonical::canonical_pkg/app/models.py::Outer::Inner::run": 25,
    "canonical::canonical_pkg/app/models.py::Outer::helper": 28,
}


@pytest.fixture(scope="module")
def expected() -> dict[str, Any]:
    with EXPECTED_PATH.open() as f:
        data: dict[str, Any] = json.load(f)
        return data


@pytest.fixture(scope="module")
def fixture_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Materialize the intentionally invalid Python file only in the test project."""
    root = tmp_path_factory.mktemp("canonical") / FIXTURE_TEMPLATE.name
    shutil.copytree(FIXTURE_TEMPLATE, root, ignore=shutil.ignore_patterns("__pycache__"))
    broken = root / "canonical_pkg/app/broken.py.txt"
    broken.rename(broken.with_suffix(""))
    return root


@pytest.fixture(scope="module")
def parsed(fixture_root: Path) -> ParsedTuple:
    parser = ProjectParser(fixture_root, project_key=PROJECT_KEY)
    result = parser.parse_project()
    return parser, result


def _edge_set(relationships: list[Relationship]) -> set[tuple[str, str, str]]:
    return {
        (r.relationship_type.value, r.source_id, r.target_id)
        for r in relationships
    }


def _expected_edges(expected: dict[str, Any]) -> set[tuple[str, str, str]]:
    return {
        (e["type"], e["source"], e["target"])
        for e in expected["edges"]
    }


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

class TestNodes:
    def test_packages(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        _, (packages, _, _) = parsed
        assert {p.id for p in packages} == {p["id"] for p in expected["packages"]}
        by_id = {p.id: p for p in packages}
        for exp in expected["packages"]:
            assert by_id[exp["id"]].qualified_name == exp["qualified_name"]

    def test_modules(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        _, (_, modules, _) = parsed
        assert {m.id for m in modules} == {m["id"] for m in expected["modules"]}
        by_id = {m.id: m for m in modules}
        for exp in expected["modules"]:
            assert by_id[exp["id"]].qualified_name == exp["qualified_name"]

    def test_classes(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        parser, (_, modules, _) = parsed
        actual = {
            cls.id: cls
            for module in modules
            for cls in _all_classes(module)
        }
        assert set(actual) == {c["id"] for c in expected["classes"]}
        for exp in expected["classes"]:
            assert actual[exp["id"]].qualified_name == exp["qualified_name"]

    def test_functions(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        _, (_, modules, _) = parsed
        actual = {
            func.id: func
            for module in modules
            for func in _all_functions(module)
        }
        assert set(actual) == {f["id"] for f in expected["functions"]}
        for exp in expected["functions"]:
            func = actual[exp["id"]]
            assert func.qualified_name == exp["qualified_name"]
            if "is_async" in exp:
                assert func.is_async is exp["is_async"]
            if "is_staticmethod" in exp:
                assert func.is_staticmethod is exp["is_staticmethod"]
            if "is_classmethod" in exp:
                assert func.is_classmethod is exp["is_classmethod"]

    def test_variables(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        _, (_, modules, _) = parsed
        actual = {
            var.id: var
            for module in modules
            for var in [*module.variables, *_class_variables(module)]
        }
        assert set(actual) == {v["id"] for v in expected["variables"]}

    def test_symbol_table_covers_all_nodes(self, parsed: ParsedTuple) -> None:
        parser, (packages, modules, _) = parsed
        for package in packages:
            assert package.id in parser.symbols
        for module in modules:
            assert module.id in parser.symbols
            for func in _all_functions(module):
                assert func.id in parser.symbols
            for cls in _all_classes(module):
                assert cls.id in parser.symbols


# ---------------------------------------------------------------------------
# Edges
# ---------------------------------------------------------------------------

class TestEdges:
    def test_edge_set_matches_expected_exactly(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        _, (_, _, relationships) = parsed
        actual = _edge_set(relationships)
        assert actual == _expected_edges(expected)

    def test_no_duplicate_edges(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        keys = [(r.relationship_type.value, r.source_id, r.target_id) for r in relationships]
        assert len(keys) == len(set(keys))

    def test_no_dangling_endpoints(self, parsed: ParsedTuple) -> None:
        parser, (_, _, relationships) = parsed
        known = set(parser.symbols)
        for rel in relationships:
            assert rel.source_id in known, f"dangling source {rel.source_id}"
            assert rel.target_id in known, f"dangling target {rel.target_id}"

    def test_validation_reports_no_errors(self, parsed: ParsedTuple) -> None:
        parser, _ = parsed
        assert parser.validation_errors == []

    def test_same_named_functions_resolve_separately(self, parsed: ParsedTuple) -> None:
        """worker.work -> cache.save; tasks.work -> persistence.save."""
        _, (_, _, relationships) = parsed
        edges = _edge_set(relationships)
        assert ("calls", "canonical::canonical_pkg/app/workers/worker.py::work",
                "canonical::canonical_pkg/store/cache.py::save") in edges
        assert ("calls", "canonical::canonical_pkg/app/tasks.py::work",
                "canonical::canonical_pkg/store/persistence.py::save") in edges
        # The two saves must never be conflated.
        assert ("calls", "canonical::canonical_pkg/app/workers/worker.py::work",
                "canonical::canonical_pkg/store/persistence.py::save") not in edges
        assert ("calls", "canonical::canonical_pkg/app/tasks.py::work",
                "canonical::canonical_pkg/store/cache.py::save") not in edges

    def test_local_definition_shadows_import(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        edges = _edge_set(relationships)
        assert ("calls", "canonical::canonical_pkg/app/shadow.py::run",
                "canonical::canonical_pkg/app/shadow.py::save") in edges
        assert ("calls", "canonical::canonical_pkg/app/shadow.py::run",
                "canonical::canonical_pkg/store/persistence.py::save") not in edges

    def test_imported_class_constructor_calls(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        edges = _edge_set(relationships)
        assert ("calls", "canonical::canonical_pkg/app/services.py::Service::register",
                "canonical::canonical_pkg/app/models.py::User") in edges
        assert ("calls", "canonical::canonical_pkg/app/services.py::report",
                "canonical::canonical_pkg/app/services.py::Service") in edges

    def test_self_method_call(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        edges = _edge_set(relationships)
        assert ("calls", "canonical::canonical_pkg/app/services.py::Service::register",
                "canonical::canonical_pkg/app/services.py::Service::publish") in edges

    def test_nested_function_call_resolves(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        edges = _edge_set(relationships)
        assert ("calls", "canonical::canonical_pkg/app/features.py::Registry::outer",
                "canonical::canonical_pkg/app/features.py::Registry::outer::inner") in edges

    def test_circular_calls_resolve(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        edges = _edge_set(relationships)
        assert ("calls", "canonical::canonical_pkg/app/circular_a.py::start",
                "canonical::canonical_pkg/app/circular_b.py::finish") in edges
        assert ("calls", "canonical::canonical_pkg/app/circular_b.py::finish",
                "canonical::canonical_pkg/app/circular_a.py::start") in edges

    def test_wildcard_import_has_no_symbol_edges(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        wildcard_imports = {
            (r.source_id, r.target_id)
            for r in relationships
            if r.relationship_type.value == "imports"
            and r.source_id == "canonical::canonical_pkg/app/wildcard.py"
        }
        assert wildcard_imports == {
            ("canonical::canonical_pkg/app/wildcard.py", "canonical::canonical_pkg/store/persistence.py")
        }

    def test_inheritance(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        edges = _edge_set(relationships)
        assert ("inherits", "canonical::canonical_pkg/app/models.py::Admin",
                "canonical::canonical_pkg/app/models.py::User") in edges

    def test_source_locations_preserved(self, parsed: ParsedTuple) -> None:
        parser, (_, modules, _) = parsed
        symbols = parser.symbols
        for node_id, line in MODELS_LOCATIONS.items():
            assert node_id in symbols, f"missing symbol {node_id}"
            location = symbols[node_id].location
            assert location is not None
            assert location.line == line, (
                f"{node_id}: expected line {line}, got {location.line}"
            )


# ---------------------------------------------------------------------------
# Unresolved references and imports
# ---------------------------------------------------------------------------

class TestUnresolved:
    def test_unresolved_references_tracked(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        parser, _ = parsed
        actual = {
            (ref.context_id, ref.name)
            for ref in parser.unresolved_references
        }
        expected_set = {
            (u["context"], u["name"]) for u in expected["unresolved_references"]
        }
        assert actual == expected_set

    def test_unresolved_references_have_locations(self, parsed: ParsedTuple) -> None:
        parser, _ = parsed
        assert parser.unresolved_references
        for ref in parser.unresolved_references:
            assert ref.location is not None
            assert ref.location.line >= 1

    def test_unresolved_imports_tracked(self, parsed: ParsedTuple, expected: dict[str, Any]) -> None:
        parser, _ = parsed
        actual = {
            (imp.file_id, imp.module_name)
            for imp in parser.unresolved_imports
        }
        expected_set = {
            (u["file"], u["module"]) for u in expected["unresolved_imports"]
        }
        assert actual == expected_set

    def test_no_speculative_edges_for_unresolved(self, parsed: ParsedTuple) -> None:
        _, (_, _, relationships) = parsed
        targets = {r.target_id for r in relationships}
        assert "print" not in targets
        assert not any(t.startswith("functools") for t in targets)


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------

class TestRobustness:
    def test_syntax_error_file_is_indexed_without_crash(
        self, parsed: ParsedTuple, fixture_root: Path
    ) -> None:
        source = fixture_root / "canonical_pkg/app/broken.py"
        with pytest.raises(SyntaxError):
            compile(source.read_bytes(), str(source), "exec")
        _, (_, modules, _) = parsed
        broken = [m for m in modules if m.id == "canonical::canonical_pkg/app/broken.py"]
        assert len(broken) == 1
        assert broken[0].functions == [] and broken[0].classes == []

    def test_deterministic_output(self, fixture_root: Path) -> None:
        parser1 = ProjectParser(fixture_root, project_key=PROJECT_KEY)
        result1 = parser1.parse_project()
        parser2 = ProjectParser(fixture_root, project_key=PROJECT_KEY)
        result2 = parser2.parse_project()
        edges1 = sorted(_edge_set(result1[2]))
        edges2 = sorted(_edge_set(result2[2]))
        assert edges1 == edges2
        assert [m.id for m in result1[1]] == [m.id for m in result2[1]]

    def test_parenthesized_imports(self, tmp_path: Path) -> None:
        pkg = tmp_path / "parens_pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "impl.py").write_text("def one(): pass\ndef two(): pass\n")
        (pkg / "main.py").write_text(
            "from parens_pkg.impl import (one, two)\n"
            "def run(): return one() + two()\n"
        )
        parser = ProjectParser(tmp_path, project_key="parens")
        _, modules, relationships = parser.parse_project()
        edges = _edge_set(relationships)
        assert ("imports", "parens::parens_pkg/main.py", "parens::parens_pkg/impl.py") in edges
        assert ("imports", "parens::parens_pkg/main.py", "parens::parens_pkg/impl.py::one") in edges
        assert ("imports", "parens::parens_pkg/main.py", "parens::parens_pkg/impl.py::two") in edges
        assert ("calls", "parens::parens_pkg/main.py::run", "parens::parens_pkg/impl.py::one") in edges
        assert ("calls", "parens::parens_pkg/main.py::run", "parens::parens_pkg/impl.py::two") in edges

    def test_encoding_declaration_file(self, tmp_path: Path) -> None:
        pkg = tmp_path / "encoded_pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "data.py").write_bytes(
            b"# -*- coding: latin-1 -*-\n"
            b"TITLE = 'caf\xe9'\n"
            b"def get_title(): return TITLE\n"
        )
        parser = ProjectParser(tmp_path, project_key="encoded")
        _, modules, relationships = parser.parse_project()
        module = next(m for m in modules if m.id == "encoded::encoded_pkg/data.py")
        assert any(v.name == "TITLE" for v in module.variables)
        assert any(f.name == "get_title" for f in module.functions)

    def test_identical_filenames_stay_distinct(self, parsed: ParsedTuple) -> None:
        _, (_, modules, _) = parsed
        ids = {m.id for m in modules}
        assert "canonical::canonical_pkg/app/workers/worker.py" in ids
        assert "canonical::canonical_pkg/app/tasks.py" in ids
        funcs = {m.id: [f.name for f in m.functions] for m in modules}
        assert "work" in funcs["canonical::canonical_pkg/app/workers/worker.py"]
        assert "work" in funcs["canonical::canonical_pkg/app/tasks.py"]


# ---------------------------------------------------------------------------
# Streaming equivalence
# ---------------------------------------------------------------------------

class TestStreamingEquivalence:
    def test_streaming_preserves_cross_chunk_references(
        self, fixture_root: Path, expected: dict[str, Any]
    ) -> None:
        """Chunked streaming must resolve references across chunk boundaries."""
        from parser.streaming_parser import StreamingProjectParser

        streamer = StreamingProjectParser(fixture_root, chunk_size=3, project_key=PROJECT_KEY)
        for _ in streamer.parse_project_streaming():
            pass
        _pkgs, modules, relationships, errors = streamer.get_final_results()

        assert errors == []
        assert {m.id for m in modules} == {m["id"] for m in expected["modules"]}
        assert _edge_set(relationships) == _expected_edges(expected)

    async def test_parallel_streaming_matches_single_pass(
        self, fixture_root: Path, expected: dict[str, Any]
    ) -> None:
        """Parallel chunked parsing equals the single-shot canonical parse."""
        from parser.streaming_parser import StreamingProjectParser

        streamer = StreamingProjectParser(fixture_root, chunk_size=4, project_key=PROJECT_KEY)
        _pkgs, modules, relationships, errors = await streamer.parse_project_parallel()

        assert errors == []
        assert {m.id for m in modules} == {m["id"] for m in expected["modules"]}
        assert _edge_set(relationships) == _expected_edges(expected)

    def test_ingest_matches_full_parse(self, fixture_root: Path) -> None:
        """Linking pre-parsed modules equals parsing from scratch."""
        parser1 = ProjectParser(fixture_root, project_key=PROJECT_KEY)
        result1 = parser1.parse_project()
        edges1 = _edge_set(result1[2])

        # Re-parse each file separately, then ingest the modules into a
        # fresh parser (the incremental indexing path).
        parser2 = ProjectParser(fixture_root, project_key=PROJECT_KEY)
        files = sorted(parser2.discover_files())
        modules = [parser2.parse_source(f) for f in files]
        _pkgs, _mods, relationships = parser2.ingest(modules)
        assert _edge_set(relationships) == edges1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _all_classes(module: ModuleInfo) -> Iterator[ClassInfo]:
    def walk(cls: ClassInfo) -> Iterator[ClassInfo]:
        yield cls
        for nested in cls.nested_classes:
            yield from walk(nested)
    for cls in module.classes:
        yield from walk(cls)


def _all_functions(module: ModuleInfo) -> Iterator[FunctionInfo]:
    def walk_func(func: FunctionInfo) -> Iterator[FunctionInfo]:
        yield func
        for nested in func.nested_functions:
            yield from walk_func(nested)
    for cls in _all_classes(module):
        for method in cls.methods:
            yield from walk_func(method)
    for func in module.functions:
        yield from walk_func(func)


def _class_variables(module: ModuleInfo) -> Iterator[VariableInfo]:
    for cls in _all_classes(module):
        yield from cls.class_variables
