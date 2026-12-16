"""
NeuroCode Canonical Project Parser.

Single canonical parsing pipeline used by the CLI, the REST API, the deep
parser, incremental indexing and the streaming parser.

Pipeline stages (responsibilities are deliberately separated):

1. File discovery        ``_discover_files``
2. Package discovery     ``discover_packages``
3. Source parsing        ``parse_source`` (pure: reads one file, returns a
                         ModuleInfo, mutates no shared state)
4. Symbol registration   ``register_module`` (symbol table + import registry)
5. Linking               ``link`` (import resolution, call resolution,
                         inheritance, CONTAINS/DEFINES edges)
6. Graph validation      ``validate_graph`` (no dangling edge endpoints)

Resolution rules (documented behavior):

- Bare names resolve against the enclosing function's nested definitions,
  then module scope, then imports. They never match same-named symbols in
  other modules (no global bare-name matching).
- Local definitions shadow imports (Python: the later binding wins for the
  common def-after-import layout; documented approximation).
- Dotted calls resolve only through ``self``/``cls`` on the enclosing class
  or through an explicitly imported module/class alias.
- Wildcard imports create the module IMPORTS edge only; no speculative
  symbol edges.
- Unresolved calls and imports are tracked in ``unresolved_references`` /
  ``unresolved_imports`` with locations; no edges are created for them.

Requires Python 3.11+.
"""

import asyncio
import hashlib
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_python as tspython
from tree_sitter import Language, Node, Parser, Query

from parser.models import (
    ClassInfo,
    DecoratorInfo,
    FunctionInfo,
    ImportInfo,
    ModuleInfo,
    PackageInfo,
    ParameterInfo,
    ProjectInfo,
    Relationship,
    RelationshipType,
    SourceLocation,
    SymbolReference,
    VariableInfo,
)
from parser.project_identity import INDEX_VERSION, detect_project
from utils.logger import LoggerMixin


@dataclass
class SymbolEntry:
    """Entry in the project-wide symbol table."""
    id: str                      # Hierarchical ID
    name: str                    # Simple name
    kind: str                    # package, module, class, function, method, variable
    file_path: Path
    qualified_name: str          # Python dotted name (e.g., vaak.core.math_engine)
    parent_id: str | None = None
    location: SourceLocation | None = None


@dataclass
class ImportEntry:
    """Resolved import mapping."""
    alias: str                   # Name used in code
    qualified_name: str          # Full Python dotted name
    target_id: str               # Resolved hierarchical ID
    imported_names: list[str] = field(default_factory=list)


@dataclass
class UnresolvedImport:
    """An import whose target module is not part of the project."""
    file_id: str
    module_name: str
    location: SourceLocation | None


class ProjectParser(LoggerMixin):
    """
    Canonical multi-pass parser for deep symbol resolution.

    Parses an entire project directory, builds a symbol table,
    and resolves cross-file references to create direct edges.
    """

    PYTHON_LANG = Language(tspython.language())

    # Maximum symbol table size to prevent memory exhaustion
    MAX_SYMBOL_TABLE_SIZE = 100000

    # Tree-sitter queries for extracting code structure
    DEFINITION_QUERY_STR = """
    ; Function definitions
    (function_definition
      name: (identifier) @func.name
      parameters: (parameters) @func.params
      return_type: (type)? @func.return_type
      body: (block) @func.body) @func.def

    ; Class definitions
    (class_definition
      name: (identifier) @class.name
      superclasses: (argument_list)? @class.bases
      body: (block) @class.body) @class.def

    ; Module-level assignments (variables/constants)
    (module
      (expression_statement
        (assignment
          left: (identifier) @var.name
          right: (_) @var.value))) @var.def

    ; Decorated definitions
    (decorated_definition
      (decorator)+ @dec.list
      definition: (_) @dec.target)
    """

    IMPORT_QUERY_STR = """
    ; import x, y, z
    (import_statement
      name: (dotted_name) @import.module) @import.stmt

    ; import x as y
    (import_statement
      name: (aliased_import
        name: (dotted_name) @import.module
        alias: (identifier) @import.alias)) @import.alias_stmt

    ; from x import y, z
    (import_from_statement
      module_name: (dotted_name)? @from.module
      module_name: (relative_import)? @from.relative
      name: (dotted_name) @from.name) @from.stmt

    ; from x import y as z
    (import_from_statement
      module_name: (dotted_name)? @from.module
      module_name: (relative_import)? @from.relative
      name: (aliased_import
        name: (dotted_name) @from.name
        alias: (identifier) @from.alias)) @from.alias_stmt
    """

    REFERENCE_QUERY_STR = """
    ; Function/method calls
    (call
      function: (identifier) @call.name) @call.simple

    ; Method calls: obj.method()
    (call
      function: (attribute
        object: (_) @call.object
        attribute: (identifier) @call.method)) @call.method

    ; Attribute access: obj.attr
    (attribute
      object: (identifier) @attr.object
      attribute: (identifier) @attr.name) @attr.access

    ; Name references
    (identifier) @ref.name
    """

    # Patterns to ignore during file discovery
    IGNORE_PATTERNS = [
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        "build",
        "dist",
        ".egg-info",
        ".tox",
    ]

    # Set of directory names to ignore for O(1) lookup
    _IGNORE_DIRS = frozenset({
        "__pycache__", ".git", ".venv", "venv", "node_modules",
        ".pytest_cache", ".mypy_cache", ".ruff_cache", "build", "dist",
        ".egg-info", ".tox",
    })

    # Extensions to ignore
    _IGNORE_EXTENSIONS = frozenset({".pyc", ".pyo", ".so", ".pyd"})

    # Kinds that may be the target of a CALLS edge
    _CALLABLE_KINDS = frozenset({"function", "method", "class"})
    # Kinds that may be the target of an INHERITS edge
    _CLASS_KINDS = frozenset({"class"})

    def __init__(self, root_path: Path, project_key: str | None = None):
        """
        Initialize the project parser.

        Args:
            root_path: Root directory of the Python project
            project_key: Optional explicit project key. When omitted, the
                key is detected from the git origin remote (normalized) or
                falls back to the root directory name. All node IDs are
                prefixed with this key, so two projects sharing a relative
                path stay isolated and two checkouts of the same repository
                produce identical IDs.
        """
        self.root = root_path.resolve()
        self.parser = Parser(self.PYTHON_LANG)

        detected_key, remote_url = detect_project(self.root, project_key)
        self.project_key = detected_key
        self.project = ProjectInfo(
            id=detected_key,
            name=self.root.name,
            root_path=self.root,
            remote_url=remote_url,
            index_version=INDEX_VERSION,
        )

        # Compile queries
        self._def_query = Query(self.PYTHON_LANG, self.DEFINITION_QUERY_STR)
        self._import_query = Query(self.PYTHON_LANG, self.IMPORT_QUERY_STR)
        self._ref_query = Query(self.PYTHON_LANG, self.REFERENCE_QUERY_STR)

        # Project-wide symbol table: id -> SymbolEntry
        self.symbols: dict[str, SymbolEntry] = {}

        # Qualified name to ID mapping for resolution
        self.qualified_to_id: dict[str, str] = {}

        # Per-file import mappings: file_id -> {alias -> ImportEntry}
        self.file_imports: dict[str, dict[str, ImportEntry]] = defaultdict(dict)

        # Collected packages (directories with __init__.py)
        self.packages: list[PackageInfo] = []

        # Collected modules
        self.modules: list[ModuleInfo] = []

        # Collected relationships
        self.relationships: list[Relationship] = []

        # Parse errors
        self.errors: list[str] = []

        # Graph validation problems (dangling edge endpoints, etc.)
        self.validation_errors: list[str] = []

        # Calls that could not be resolved statically
        self.unresolved_references: list[SymbolReference] = []

        # Imports whose target module is not part of the project
        self.unresolved_imports: list[UnresolvedImport] = []

        # Package ID mapping: relative path -> PackageInfo
        self._package_map: dict[str, PackageInfo] = {}

        # Memory tracking
        self._symbol_count_at_warning = 0

        # Symbol resolution cache to avoid O(N^2) lookups
        self._symbol_resolution_cache: dict[str, str | None] = {}

        # Cached path to relative path conversion
        self._relative_path_cache: dict[str, str] = {}

    def _check_symbol_table_size(self) -> bool:
        """
        Check if symbol table has reached warning threshold.

        Returns:
            True if within limits, False if limit exceeded
        """
        current_count = len(self.symbols)

        if current_count > self.MAX_SYMBOL_TABLE_SIZE:
            self.log.error(
                "symbol_table_exceeded_limit",
                count=current_count,
                limit=self.MAX_SYMBOL_TABLE_SIZE,
            )
            return False

        if current_count > self._symbol_count_at_warning + 10000:
            self.log.warning(
                "symbol_table_growing",
                count=current_count,
                limit=self.MAX_SYMBOL_TABLE_SIZE,
            )
            self._symbol_count_at_warning = current_count

        return True

    # =========================================================================
    # Public pipeline entry points
    # =========================================================================

    def parse_project(
        self, *, files: list[Path] | None = None
    ) -> tuple[list[PackageInfo], list[ModuleInfo], list[Relationship]]:
        """
        Execute the canonical pipeline on the entire project.

        Args:
            files: Optional explicit file list (paths under the project root)

        Returns:
            Tuple of (packages, modules, relationships)
        """
        if not self._check_symbol_table_size():
            self.log.error("aborting_parse_symbol_table_full")
            return [], [], []

        if files is None:
            files = self._discover_files()
        files = sorted(files, key=lambda p: str(p))
        self.log.info("discovered_files", count=len(files), root=str(self.root))

        if not files:
            self.log.warning("no_python_files_found", root=str(self.root))
            return [], [], []

        self.discover_packages(files)
        self.log.info("packages_discovered", packages=len(self.packages))

        for file_path in files:
            try:
                module = self.parse_source(file_path)
                self.register_module(module)
            except Exception as e:
                error_msg = f"{file_path}: {e}"
                self.errors.append(error_msg)
                self.log.warning("parse_error", path=str(file_path), error=str(e))

        if not self._check_symbol_table_size():
            return [], [], []

        self.log.info("modules_registered", modules=len(self.modules))

        result = self.link()
        self.log.info("link_complete", relationships=len(self.relationships))
        return result

    async def parse_project_async(
        self,
    ) -> tuple[list[PackageInfo], list[ModuleInfo], list[Relationship]]:
        """Run the same pipeline off the event loop, once per project."""
        return await asyncio.to_thread(self.parse_project)

    def ingest(
        self, modules: list[ModuleInfo]
    ) -> tuple[list[PackageInfo], list[ModuleInfo], list[Relationship]]:
        """
        Link pre-parsed canonical modules without re-reading their sources.

        Used by incremental indexing: unchanged modules come from the change
        detector cache, changed modules are re-parsed with ``parse_source``.
        Modules must carry canonical IDs (project-relative paths).

        Args:
            modules: Canonical ModuleInfo objects for the full project state

        Returns:
            Tuple of (packages, modules, relationships)
        """
        ordered = sorted(modules, key=lambda m: str(m.path))
        file_paths = [m.path for m in ordered]
        self.discover_packages(file_paths)
        for module in ordered:
            self.register_module(module)
        return self.link()

    # =========================================================================
    # Stage 1: File discovery
    # =========================================================================

    def discover_files(self) -> list[Path]:
        """Public file discovery: sorted Python files under the project root."""
        return self._discover_files()

    def _discover_files(self) -> list[Path]:
        """
        Find all Python files under the project root (sync).

        Security: rejects symlink targets outside ``self.root``, re-applies
        ignore rules on the resolved path, and keeps original ``file_path``
        entries (relative to project root) for stable module IDs.

        Returns:
            Sorted list of Python file paths
        """
        files: list[Path] = []
        visited: set[str] = set()
        root_resolved = self.root.resolve(strict=False)

        for file_path in self.root.rglob("*.py"):
            if self._should_ignore(file_path):
                continue
            try:
                resolved = file_path.resolve(strict=False)
            except (OSError, RuntimeError) as e:
                self.log.warning(
                    "path_resolution_failed",
                    path=str(file_path),
                    error=str(e),
                )
                continue
            canonical = str(resolved)
            if canonical in visited:
                self.log.warning("skipping_symlink_cycle", path=canonical)
                continue
            visited.add(canonical)

            if self._should_ignore(resolved):
                continue

            try:
                resolved.relative_to(root_resolved)
            except ValueError:
                self.log.warning(
                    "skipping_external_symlink",
                    path=str(file_path),
                    target=str(resolved),
                )
                continue

            files.append(file_path)

        files.sort(key=lambda p: str(p))
        return files

    def _should_ignore(self, path: Path) -> bool:
        """Check if a path should be ignored using O(1) directory name lookup."""
        # Check directory names for O(1) lookup
        for part in path.parts:
            if part in self._IGNORE_DIRS:
                return True
            if part.endswith(".egg-info"):
                return True

        # Check file extension
        if path.suffix in self._IGNORE_EXTENSIONS:
            return True

        return False

    def _get_relative_path(self, file_path: Path) -> str:
        """Get path relative to project root, as POSIX path."""
        cached = self._relative_path_cache.get(str(file_path))
        if cached is not None:
            return cached
        try:
            rel = file_path.relative_to(self.root).as_posix()
        except ValueError:
            rel = str(file_path)
        self._relative_path_cache[str(file_path)] = rel
        return rel

    def _scoped_id(self, relative_path: str) -> str:
        """Build a project-scoped node ID: ``project_key::relative_path``."""
        return f"{self.project_key}::{relative_path}"

    def _path_to_module_name(self, file_path: Path) -> tuple[str, str]:
        """
        Convert file path to Python module name and package.

        Returns:
            Tuple of (module_name, package_name)
        """
        rel_path = self._get_relative_path(file_path)

        # Remove .py extension
        if rel_path.endswith(".py"):
            rel_path = rel_path[:-3]

        # Convert path separators to dots
        parts = rel_path.replace("/", ".").replace("\\", ".").split(".")

        # Handle __init__.py - use parent package name
        if parts[-1] == "__init__":
            parts = parts[:-1]
            if not parts:
                parts = ["__init__"]

        module_name = parts[-1] if parts else ""
        package_name = ".".join(parts[:-1]) if len(parts) > 1 else ""

        return module_name, package_name

    # =========================================================================
    # Stage 2: Package discovery
    # =========================================================================

    def discover_packages(self, files: list[Path]) -> None:
        """
        Discover package directories (those containing __init__.py).

        Builds a hierarchical package structure. Requires only file paths
        and ``__init__.py`` existence checks; no file contents are read.

        Packages are discovered from BOTH the ``__init__.py`` files in
        the given set AND the ancestor directories of every given file —
        a newly added module inside an existing package must attach to
        that package even though the package's ``__init__.py`` is not
        part of the changed set.
        """
        package_dirs: set[Path] = set()
        try:
            for file_path in files:
                if file_path.name == "__init__.py":
                    package_dirs.add(file_path.parent)
                else:
                    # Ancestor packages of any file in the set.
                    for parent in file_path.parents:
                        if parent == self.root or not parent.is_relative_to(self.root):
                            break
                        if (parent / "__init__.py").exists():
                            package_dirs.add(parent)
        except OSError:
            pass

        # Also add parent directories that are packages
        for pkg_dir in list(package_dirs):
            parent = pkg_dir.parent
            while parent.is_relative_to(self.root) and parent != parent.parent:
                if (parent / "__init__.py").exists():
                    package_dirs.add(parent)
                parent = parent.parent

        # Sort by depth (shallowest first) to build hierarchy correctly
        sorted_dirs = sorted(package_dirs, key=lambda p: len(p.parts))

        for pkg_dir in sorted_dirs:
            rel_path = self._get_relative_path(pkg_dir)
            pkg_name = pkg_dir.name

            # Calculate qualified name
            if rel_path == ".":
                qualified_name = pkg_name
            else:
                qualified_name = rel_path.replace("/", ".").replace("\\", ".")

            # Find parent package
            parent_dir = pkg_dir.parent
            parent_pkg: PackageInfo | None = None
            if parent_dir.is_relative_to(self.root) and parent_dir != self.root:
                parent_rel = self._get_relative_path(parent_dir)
                parent_pkg = self._package_map.get(parent_rel)
            parent_id = parent_pkg.id if parent_pkg else ""

            # Extract docstring from __init__.py if it exists
            init_path = pkg_dir / "__init__.py"
            docstring = None
            if init_path.exists():
                try:
                    content = init_path.read_bytes()
                    tree = self.parser.parse(content)
                    docstring = self._extract_docstring(tree.root_node, content)
                except Exception:
                    pass

            pkg_id = self._scoped_id(pkg_name if rel_path == "." else rel_path)
            package = PackageInfo(
                id=pkg_id,
                path=pkg_dir,
                name=pkg_name,
                qualified_name=qualified_name,
                parent_id=parent_id,
                docstring=docstring,
            )

            self.packages.append(package)
            self._package_map[rel_path if rel_path != "." else pkg_name] = package

            # Register in symbol table
            self.symbols[package.id] = SymbolEntry(
                id=package.id,
                name=pkg_name,
                kind="package",
                file_path=pkg_dir,
                qualified_name=qualified_name,
            )
            # The package owns its dotted name; ``__init__.py`` modules do
            # not overwrite this mapping (see register_module).
            self.qualified_to_id[qualified_name] = package.id

            # Update parent's child list
            if parent_pkg is not None:
                parent_pkg.child_packages.append(package.id)

    # =========================================================================
    # Stage 3: Source parsing (pure)
    # =========================================================================

    def _get_text(self, node: Node, content: bytes) -> str:
        """Extract text from a node."""
        return content[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _get_location(self, node: Node) -> SourceLocation:
        """Extract location from a node."""
        return SourceLocation(
            line=node.start_point[0] + 1,
            column=node.start_point[1],
            end_line=node.end_point[0] + 1,
            end_column=node.end_point[1],
            start_byte=node.start_byte,
            end_byte=node.end_byte,
        )

    def parse_source(self, file_path: Path) -> ModuleInfo:
        """
        Parse one file into a ModuleInfo without touching shared state.

        Args:
            file_path: Path to a Python file under the project root

        Returns:
            ModuleInfo with canonical IDs, imports, definitions and
            per-function call references
        """
        content = file_path.read_bytes()
        tree = self.parser.parse(content)

        relative_path = self._get_relative_path(file_path)
        file_id = self._scoped_id(relative_path)
        module_name, package = self._path_to_module_name(file_path)

        module = ModuleInfo(
            id=file_id,
            path=file_path,
            name=module_name,
            package=package,
            lines_of_code=content.count(b"\n") + 1,
            content_hash=hashlib.sha256(content).hexdigest(),
            relative_path=relative_path,
            location=self._get_location(tree.root_node),
        )
        module.docstring = self._extract_docstring(tree.root_node, content)

        self._collect_imports(tree.root_node, content, module)
        self._collect_scope(
            tree.root_node,
            content,
            module,
            class_stack=[],
            func_stack=[],
            scope_path=[],
        )
        return module

    def _extract_docstring(self, root: Node, content: bytes) -> str | None:
        """Extract module-level docstring if present."""
        for child in root.children:
            if child.type == "expression_statement":
                expr = child.children[0] if child.children else None
                if expr and expr.type == "string":
                    text = self._get_text(expr, content)
                    # Remove quotes
                    if text.startswith('"""') or text.startswith("'''"):
                        return text[3:-3].strip()
                    elif text.startswith('"') or text.startswith("'"):
                        return text[1:-1].strip()
            elif child.type not in ("comment",):
                break
        return None

    # -- imports ---------------------------------------------------------

    def _collect_imports(self, root: Node, content: bytes, module: ModuleInfo) -> None:
        """Collect all import statements in the file."""
        for child in root.children:
            if child.type == "import_statement":
                self._collect_plain_import(child, content, module)
            elif child.type == "import_from_statement":
                self._collect_from_import(child, content, module)

    def _collect_plain_import(
        self, node: Node, content: bytes, module: ModuleInfo
    ) -> None:
        """Parse 'import x, y as z' statement."""
        for child in node.children:
            if child.type == "dotted_name":
                module_name = self._get_text(child, content)
                module.imports.append(ImportInfo(
                    id=f"{module.id}::import::{module_name}",
                    module_name=module_name,
                    location=self._get_location(child),
                ))

            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                alias_node = child.child_by_field_name("alias")

                if name_node:
                    module_name = self._get_text(name_node, content)
                    aliases: dict[str, str] = {}
                    if alias_node:
                        aliases[module_name] = self._get_text(alias_node, content)

                    module.imports.append(ImportInfo(
                        id=f"{module.id}::import::{module_name}",
                        module_name=module_name,
                        aliases=aliases,
                        location=self._get_location(child),
                    ))

    def _collect_from_import(
        self, node: Node, content: bytes, module: ModuleInfo
    ) -> None:
        """Parse 'from x import y, z' statement (including relative forms)."""
        source = node.child_by_field_name("module_name")
        raw = self._get_text(source, content) if source else ""
        module_name = raw.lstrip(".")
        relative_level = len(raw) - len(module_name)
        imported_names: list[str] = []
        aliases: dict[str, str] = {}
        for child in node.children_by_field_name("name"):
            name_node = child.child_by_field_name("name") or child
            name = self._get_text(name_node, content)
            imported_names.append(name)
            alias_node = child.child_by_field_name("alias")
            if alias_node:
                aliases[name] = self._get_text(alias_node, content)

        # Handle wildcard import
        for child in node.children:
            if child.type == "wildcard_import":
                imported_names.append("*")

        # Resolve relative imports
        resolved_module = module_name
        if relative_level > 0:
            resolved_module = self._resolve_relative_import(
                module.qualified_name if module.path.name == "__init__.py" else module.package,
                module_name, relative_level
            )

        module.imports.append(ImportInfo(
            id=f"{module.id}::import::{resolved_module or module_name}",
            module_name=module_name,
            imported_names=imported_names,
            aliases=aliases,
            is_relative=relative_level > 0,
            relative_level=relative_level,
            resolved_module=resolved_module,
            location=self._get_location(node),
        ))

    def _resolve_relative_import(
        self, current_package: str, module_name: str, relative_level: int
    ) -> str:
        """
        Resolve a relative import to absolute module path.

        For example:
        - `.module` (level=1) from `pkg.subpkg` -> `pkg.subpkg.module`
        - `..module` (level=2) from `pkg.subpkg.subsub` -> `pkg.subpkg.module`
        - `...module` (level=3) from `pkg.a.b.c` -> `pkg.module`
        """
        if not current_package:
            return module_name

        parts = current_package.split(".")

        # Validate we can go up that many levels
        if relative_level - 1 >= len(parts):
            return module_name

        # Go up (relative_level - 1) levels from current package
        base_parts = parts[: len(parts) - (relative_level - 1)]
        base = ".".join(base_parts)

        if module_name:
            return f"{base}.{module_name}"
        return base

    # -- definitions and scoped references --------------------------------

    def _collect_scope(
        self,
        block: Node,
        content: bytes,
        module: ModuleInfo,
        *,
        class_stack: list[ClassInfo],
        func_stack: list[FunctionInfo],
        scope_path: list[str],
    ) -> None:
        """
        Walk one block, collecting definitions and call references.

        ``class_stack``/``func_stack`` track enclosing definitions so that:
        - definitions nest into the right parent (methods, nested classes,
          nested functions)
        - calls are attributed to the innermost enclosing function
        - IDs are built from the full scope path (file::A::B::name)
        """
        for child in block.children:
            ctype = child.type
            if ctype == "decorated_definition":
                decorators, target = self._split_decorated(child, content)
                if target is not None:
                    self._process_definition(
                        target, content, module,
                        class_stack, func_stack, scope_path, decorators,
                        span_node=child,
                    )
            elif ctype in ("function_definition", "class_definition"):
                self._process_definition(
                    child, content, module,
                    class_stack, func_stack, scope_path, [],
                )
            elif ctype == "expression_statement":
                self._collect_statement(
                    child, content, module, class_stack, func_stack, scope_path
                )
            elif func_stack and ctype not in ("comment", "newline", "pass_statement"):
                self._scan_calls(child, content, func_stack[-1])
            else:
                self._scan_calls(child, content, None)

    def _collect_statement(
        self,
        node: Node,
        content: bytes,
        module: ModuleInfo,
        class_stack: list[ClassInfo],
        func_stack: list[FunctionInfo],
        scope_path: list[str],
    ) -> None:
        """Handle a plain statement: variable extraction (module/class scope) and call scan."""
        if func_stack:
            # Inside a function: locals are not graph nodes; scan calls only.
            self._scan_calls(node, content, func_stack[-1])
            return

        if class_stack:
            for sub in node.children:
                if sub.type == "assignment":
                    var = self._build_variable(sub, content, module, scope_path)
                    if var:
                        var.scope = "class"
                        class_stack[-1].class_variables.append(var)
            self._scan_calls(node, content, None)
            return

        for sub in node.children:
            if sub.type == "assignment":
                var = self._build_variable(sub, content, module, scope_path)
                if var:
                    var.scope = "module"
                    module.variables.append(var)
        self._scan_calls(node, content, None)

    def _scan_calls(self, node: Node, content: bytes, func: FunctionInfo | None) -> None:
        """
        Record every call inside a statement subtree as a reference of ``func``.

        When ``func`` is None (module-level code), calls are observed but not
        attributed: module-level call edges are intentionally not created.
        """
        def walk(current: Node) -> None:
            if current.type == "call":
                func_node = current.child_by_field_name("function")
                if func_node is not None and func is not None:
                    func.references.append(SymbolReference(
                        name=self._get_text(func_node, content),
                        ref_type="call",
                        location=self._get_location(func_node),
                        context_id=func.id,
                    ))
            for child in current.children:
                walk(child)

        walk(node)

    def _split_decorated(
        self, node: Node, content: bytes
    ) -> tuple[list[DecoratorInfo], Node | None]:
        """Split a decorated_definition into decorators and target definition."""
        decorators: list[DecoratorInfo] = []
        target: Node | None = None
        for sub in node.children:
            if sub.type == "decorator":
                dec = self._parse_decorator(sub, content)
                if dec:
                    decorators.append(dec)
            else:
                target = sub
        return decorators, target

    def _process_definition(
        self,
        node: Node,
        content: bytes,
        module: ModuleInfo,
        class_stack: list[ClassInfo],
        func_stack: list[FunctionInfo],
        scope_path: list[str],
        decorators: list[DecoratorInfo],
        span_node: Node | None = None,
    ) -> None:
        """Process a function or class definition in the current scope."""
        if node.type == "function_definition":
            func = self._build_function(
                node, content, module,
                scope_path=scope_path,
                is_method=bool(class_stack) and not func_stack,
                decorators=decorators,
            )
            if span_node is not None:
                func.span = self._get_location(span_node)
            # Innermost scope wins: a def inside a function body is a nested
            # function even when that function is a method.
            if func_stack:
                func_stack[-1].nested_functions.append(func)
            elif class_stack:
                class_stack[-1].methods.append(func)
            else:
                module.functions.append(func)

            body = node.child_by_field_name("body")
            if body is not None:
                self._collect_scope(
                    body, content, module,
                    class_stack=class_stack,
                    func_stack=[*func_stack, func],
                    scope_path=[*scope_path, func.name],
                )

        elif node.type == "class_definition":
            cls = self._build_class(node, content, module, scope_path, decorators)
            if span_node is not None:
                cls.span = self._get_location(span_node)
            if class_stack:
                class_stack[-1].nested_classes.append(cls)
            else:
                module.classes.append(cls)

            body = node.child_by_field_name("body")
            if body is not None:
                self._collect_scope(
                    body, content, module,
                    class_stack=[*class_stack, cls],
                    func_stack=func_stack,
                    scope_path=[*scope_path, cls.name],
                )

    def _parse_decorator(self, node: Node, content: bytes) -> DecoratorInfo | None:
        """Parse a decorator node."""
        for child in node.children:
            if child.type == "identifier":
                return DecoratorInfo(
                    name=self._get_text(child, content),
                    location=self._get_location(node),
                )
            elif child.type == "call":
                # @decorator(args)
                func = child.child_by_field_name("function")
                if func:
                    args: list[str] = []
                    args_node = child.child_by_field_name("arguments")
                    if args_node:
                        for arg in args_node.children:
                            if arg.type not in ("(", ")", ","):
                                args.append(self._get_text(arg, content))
                    return DecoratorInfo(
                        name=self._get_text(func, content),
                        arguments=args,
                        location=self._get_location(node),
                    )
            elif child.type == "attribute":
                # @module.decorator
                return DecoratorInfo(
                    name=self._get_text(child, content),
                    location=self._get_location(node),
                )
        return None

    def _build_function(
        self,
        node: Node,
        content: bytes,
        module: ModuleInfo,
        *,
        scope_path: list[str],
        is_method: bool,
        decorators: list[DecoratorInfo],
    ) -> FunctionInfo:
        """Build a FunctionInfo with canonical ID and qualified name."""
        name_node = node.child_by_field_name("name")
        name = self._get_text(name_node, content) if name_node else "<anonymous>"

        qualified_name = ".".join(
            [module.qualified_name, *scope_path, name]
        )
        func_id = "::".join([module.id, *scope_path, name])

        params: list[ParameterInfo] = []
        params_node = node.child_by_field_name("parameters")
        if params_node:
            params = self._parse_parameters(params_node, content)

        return_type = None
        return_node = node.child_by_field_name("return_type")
        if return_node:
            return_type = self._get_text(return_node, content)

        is_async = any(c.type == "async" for c in node.children)

        docstring = None
        body_node = node.child_by_field_name("body")
        if body_node:
            docstring = self._extract_block_docstring(body_node, content)

        is_classmethod = False
        is_staticmethod = False
        is_property = False
        for dec in decorators:
            if dec.name == "classmethod":
                is_classmethod = True
            elif dec.name == "staticmethod":
                is_staticmethod = True
            elif dec.name == "property":
                is_property = True

        body_hash = ""
        if body_node:
            body_text = self._get_text(body_node, content)
            body_hash = hashlib.sha256(body_text.encode("utf-8")).hexdigest()

        return FunctionInfo(
            id=func_id,
            name=name,
            qualified_name=qualified_name,
            parameters=params,
            return_type=return_type,
            decorators=decorators,
            docstring=docstring,
            is_async=is_async,
            is_method=is_method,
            is_classmethod=is_classmethod,
            is_staticmethod=is_staticmethod,
            is_property=is_property,
            location=self._get_location(node),
            module_id=module.id,
            relative_path=module.relative_path,
            complexity=self._calculate_complexity(body_node) if body_node else 1,
            body_hash=body_hash,
        )

    def _parse_parameters(self, node: Node, content: bytes) -> list[ParameterInfo]:
        """Parse function parameters."""
        params = []

        for child in node.children:
            if child.type in ("identifier", "typed_parameter", "default_parameter",
                             "typed_default_parameter", "list_splat_pattern",
                             "dictionary_splat_pattern"):
                param = self._parse_single_parameter(child, content)
                if param:
                    params.append(param)

        return params

    def _parse_single_parameter(self, node: Node, content: bytes) -> ParameterInfo | None:
        """Parse a single parameter."""
        name = ""
        type_hint = None
        default_value = None
        is_args = False
        is_kwargs = False

        if node.type == "identifier":
            name = self._get_text(node, content)
        elif node.type == "typed_parameter":
            name_node = node.child_by_field_name("name") or node.children[0]
            name = self._get_text(name_node, content)
            type_node = node.child_by_field_name("type")
            if type_node:
                type_hint = self._get_text(type_node, content)
        elif node.type == "default_parameter":
            name_node = node.child_by_field_name("name") or node.children[0]
            name = self._get_text(name_node, content)
            value_node = node.child_by_field_name("value")
            if value_node:
                default_value = self._get_text(value_node, content)
        elif node.type == "typed_default_parameter":
            name_node = node.child_by_field_name("name") or node.children[0]
            name = self._get_text(name_node, content)
            type_node = node.child_by_field_name("type")
            if type_node:
                type_hint = self._get_text(type_node, content)
            value_node = node.child_by_field_name("value")
            if value_node:
                default_value = self._get_text(value_node, content)
        elif node.type == "list_splat_pattern":
            for child in node.children:
                if child.type == "identifier":
                    name = self._get_text(child, content)
                    is_args = True
                    break
        elif node.type == "dictionary_splat_pattern":
            for child in node.children:
                if child.type == "identifier":
                    name = self._get_text(child, content)
                    is_kwargs = True
                    break

        if not name or name in ("self", "cls"):
            return None

        return ParameterInfo(
            name=name,
            type_hint=type_hint,
            default_value=default_value,
            is_args=is_args,
            is_kwargs=is_kwargs,
        )

    def _build_class(
        self,
        node: Node,
        content: bytes,
        module: ModuleInfo,
        scope_path: list[str],
        decorators: list[DecoratorInfo],
    ) -> ClassInfo:
        """Build a ClassInfo with canonical ID and qualified name."""
        name_node = node.child_by_field_name("name")
        name = self._get_text(name_node, content) if name_node else "<anonymous>"

        qualified_name = ".".join([module.qualified_name, *scope_path, name])
        class_id = "::".join([module.id, *scope_path, name])

        bases: list[str] = []
        bases_node = node.child_by_field_name("superclasses")
        if bases_node:
            for child in bases_node.children:
                if child.type in ("identifier", "attribute"):
                    bases.append(self._get_text(child, content))

        is_abstract = any(
            d.name in ("abstractmethod", "ABC", "ABCMeta")
            for d in decorators
        ) or any(b in ("ABC", "ABCMeta") for b in bases)

        cls = ClassInfo(
            id=class_id,
            name=name,
            qualified_name=qualified_name,
            bases=bases,
            decorators=decorators,
            is_abstract=is_abstract,
            location=self._get_location(node),
            module_id=module.id,
            relative_path=module.relative_path,
        )

        body_node = node.child_by_field_name("body")
        if body_node:
            cls.docstring = self._extract_block_docstring(body_node, content)

        return cls

    def _build_variable(
        self, node: Node, content: bytes, module: ModuleInfo, scope_path: list[str]
    ) -> VariableInfo | None:
        """Build a VariableInfo with canonical ID."""
        left_node = node.child_by_field_name("left")
        if not left_node or left_node.type != "identifier":
            return None

        name = self._get_text(left_node, content)

        right_node = node.child_by_field_name("right")
        initial_value = self._get_text(right_node, content)[:100] if right_node else None

        type_node = node.child_by_field_name("type")
        type_hint = self._get_text(type_node, content) if type_node else None

        var_id = "::".join([module.id, *scope_path, name])

        return VariableInfo(
            id=var_id,
            name=name,
            type_hint=type_hint,
            initial_value=initial_value,
            is_constant=name.isupper(),
            location=self._get_location(node),
            module_id=module.id,
            relative_path=module.relative_path,
        )

    def _extract_block_docstring(self, block: Node, content: bytes) -> str | None:
        """Extract docstring from a block."""
        for child in block.children:
            if child.type == "expression_statement":
                expr = child.children[0] if child.children else None
                if expr and expr.type == "string":
                    text = self._get_text(expr, content)
                    if text.startswith('"""') or text.startswith("'''"):
                        return text[3:-3].strip()
                    elif text.startswith('"') or text.startswith("'"):
                        return text[1:-1].strip()
            elif child.type not in ("comment", "pass_statement"):
                break
        return None

    def _calculate_complexity(self, block: Node) -> int:
        """Calculate cyclomatic complexity of a block."""
        complexity = 1
        decision_types = {
            "if_statement", "elif_clause", "for_statement",
            "while_statement", "except_clause", "with_statement",
            "and", "or", "conditional_expression",
        }

        def walk(node: Node) -> None:
            nonlocal complexity
            if node.type in decision_types:
                complexity += 1
            for child in node.children:
                walk(child)

        walk(block)
        return complexity

    # =========================================================================
    # Stage 4: Symbol registration
    # =========================================================================

    def register_module(self, module: ModuleInfo) -> None:
        """
        Register a parsed module and all its symbols.

        Pure registration: consumes a canonical ModuleInfo (produced by
        ``parse_source`` or loaded from an incremental cache) and fills the
        symbol table, qualified-name mapping and per-file import registry.
        """
        file_id = self._scoped_id(self._get_relative_path(module.path))
        module.id = file_id

        self.symbols[file_id] = SymbolEntry(
            id=file_id,
            name=module.name,
            kind="module",
            file_path=module.path,
            qualified_name=module.qualified_name,
        )
        if module.path.name != "__init__.py":
            # The package node owns the dotted name of an __init__ module.
            self.qualified_to_id[module.qualified_name] = file_id

        # Link module to its parent package (including __init__.py modules,
        # which are children of the package they implement).
        parent_rel = self._get_relative_path(module.path.parent)
        if parent_rel in self._package_map:
            self._package_map[parent_rel].child_modules.append(file_id)

        # Import registry
        for imp in module.imports:
            self._register_import_entries(module, imp)

        # Variables
        for var in module.variables:
            self._register_symbol(
                var.id, var.name, "variable", module,
                qualified_name=f"{module.qualified_name}.{var.name}",
                location=var.location,
            )

        # Classes (recursively registers methods, variables, nested classes)
        for cls in module.classes:
            self._register_class(cls, module)

        # Module-level functions (recursively registers nested functions)
        for func in module.functions:
            self._register_function(func, module)

        self.modules.append(module)

    def _register_import_entries(self, module: ModuleInfo, imp: ImportInfo) -> None:
        """Build the alias -> qualified-name registry for one import statement."""
        file_id = module.id

        if imp.imported_names:
            # from-import: one entry per imported name
            target = imp.resolved_module or imp.module_name
            for name in imp.imported_names:
                if name == "*":
                    # Wildcard imports bind no tracked alias; no speculative
                    # entries are created.
                    continue
                alias = imp.aliases.get(name, name)
                self.file_imports[file_id][alias] = ImportEntry(
                    alias=alias,
                    qualified_name=f"{target}.{name}",
                    target_id="",
                    imported_names=[name],
                )
        else:
            # plain import: binds the alias (or the first dotted part)
            module_name = imp.module_name
            if not module_name:
                return
            if imp.aliases.get(module_name):
                bound = imp.aliases[module_name]
            else:
                bound = module_name.split(".")[0]
            self.file_imports[file_id][bound] = ImportEntry(
                alias=bound,
                qualified_name=module_name,
                target_id="",
            )

    def _register_symbol(
        self,
        symbol_id: str,
        name: str,
        kind: str,
        module: ModuleInfo,
        *,
        qualified_name: str,
        location: SourceLocation | None,
        parent_id: str | None = None,
    ) -> None:
        """Add one entry to the symbol table."""
        self.symbols[symbol_id] = SymbolEntry(
            id=symbol_id,
            name=name,
            kind=kind,
            file_path=module.path,
            qualified_name=qualified_name,
            parent_id=parent_id,
            location=location,
        )

    def _register_class(
        self, cls: ClassInfo, module: ModuleInfo, *, parent_id: str | None = None
    ) -> None:
        """Register a class and all its members (recursively)."""
        self._register_symbol(
            cls.id, cls.name, "class", module,
            qualified_name=cls.qualified_name,
            location=cls.location,
            parent_id=parent_id,
        )
        self.qualified_to_id[cls.qualified_name] = cls.id

        for method in cls.methods:
            self._register_function(method, module, parent_class=cls)

        for var in cls.class_variables:
            self._register_symbol(
                var.id, var.name, "variable", module,
                qualified_name=f"{cls.qualified_name}.{var.name}",
                location=var.location,
                parent_id=cls.id,
            )

        for nested in cls.nested_classes:
            self._register_class(nested, module, parent_id=cls.id)

    def _register_function(
        self,
        func: FunctionInfo,
        module: ModuleInfo,
        *,
        parent_class: ClassInfo | None = None,
        parent_func: FunctionInfo | None = None,
    ) -> None:
        """Register a function/method and its nested functions."""
        if parent_class is not None:
            parent_id = parent_class.id
            kind = "method"
        elif parent_func is not None:
            parent_id = parent_func.id
            kind = "function"
        else:
            parent_id = module.id
            kind = "function"

        self._register_symbol(
            func.id, func.name, kind, module,
            qualified_name=func.qualified_name,
            location=func.location,
            parent_id=parent_id,
        )
        self.qualified_to_id[func.qualified_name] = func.id

        for nested in func.nested_functions:
            self._register_function(nested, module, parent_func=func)

    # =========================================================================
    # Stage 5: Linking
    # =========================================================================

    def link(
        self,
    ) -> tuple[list[PackageInfo], list[ModuleInfo], list[Relationship]]:
        """
        Resolve cross-file references and produce canonical relationships.

        Returns:
            Tuple of (packages, modules, relationships)
        """
        self.relationships = []

        self._create_package_relationships()

        for module in self.modules:
            file_id = module.id
            self._create_contains_relationships(module, file_id)
            self._resolve_imports(module, file_id)
            self._resolve_calls(module, file_id)
            self._resolve_inheritance(module, file_id)
            self._collect_declared_imports(module)

        self._dedupe_relationships()
        self.validate_graph()
        self.relationships.sort(
            key=lambda r: (r.relationship_type.value, r.source_id, r.target_id)
        )
        return self.packages, self.modules, self.relationships

    def _create_package_relationships(self) -> None:
        """Create CONTAINS relationships for package hierarchy."""
        for package in self.packages:
            for child_pkg_id in sorted(set(package.child_packages)):
                self.relationships.append(Relationship(
                    source_id=package.id,
                    target_id=child_pkg_id,
                    relationship_type=RelationshipType.CONTAINS,
                ))

            for child_mod_id in sorted(set(package.child_modules)):
                self.relationships.append(Relationship(
                    source_id=package.id,
                    target_id=child_mod_id,
                    relationship_type=RelationshipType.CONTAINS,
                ))

    def _create_contains_relationships(self, module: ModuleInfo, file_id: str) -> None:
        """Create CONTAINS/DEFINES relationships for module structure."""

        def function_edges(func: FunctionInfo) -> None:
            for nested in func.nested_functions:
                self.relationships.append(Relationship(
                    source_id=func.id,
                    target_id=nested.id,
                    relationship_type=RelationshipType.CONTAINS,
                ))
                function_edges(nested)

        def class_edges(cls: ClassInfo, parent_id: str) -> None:
            self.relationships.append(Relationship(
                source_id=parent_id,
                target_id=cls.id,
                relationship_type=RelationshipType.CONTAINS,
            ))
            for method in cls.methods:
                self.relationships.append(Relationship(
                    source_id=cls.id,
                    target_id=method.id,
                    relationship_type=RelationshipType.CONTAINS,
                ))
                function_edges(method)
            for var in cls.class_variables:
                self.relationships.append(Relationship(
                    source_id=cls.id,
                    target_id=var.id,
                    relationship_type=RelationshipType.DEFINES,
                ))
            for nested in cls.nested_classes:
                class_edges(nested, cls.id)

        for cls in module.classes:
            class_edges(cls, file_id)

        for func in module.functions:
            self.relationships.append(Relationship(
                source_id=file_id,
                target_id=func.id,
                relationship_type=RelationshipType.CONTAINS,
            ))
            function_edges(func)

        for var in module.variables:
            self.relationships.append(Relationship(
                source_id=file_id,
                target_id=var.id,
                relationship_type=RelationshipType.DEFINES,
            ))

    def _resolve_imports(self, module: ModuleInfo, file_id: str) -> None:
        """Resolve and create import relationships."""
        for imp in module.imports:
            target_module = imp.resolved_module or imp.module_name
            target_id = self.qualified_to_id.get(target_module)

            if not target_id:
                self.unresolved_imports.append(UnresolvedImport(
                    file_id=file_id,
                    module_name=target_module,
                    location=imp.location,
                ))
                continue

            self.relationships.append(Relationship(
                source_id=file_id,
                target_id=target_id,
                relationship_type=RelationshipType.IMPORTS,
                properties={
                    "imported_names": list(imp.imported_names),
                    "is_relative": imp.is_relative,
                },
            ))

            # Update import entries with the resolved module ID
            for entry in self.file_imports[file_id].values():
                if entry.qualified_name.startswith(target_module):
                    entry.target_id = target_id

            # Create edges for specific imported symbols
            for name in imp.imported_names:
                if name == "*":
                    continue

                symbol_qualified = f"{target_module}.{name}"
                symbol_id = self.qualified_to_id.get(symbol_qualified)

                if symbol_id:
                    self.relationships.append(Relationship(
                        source_id=file_id,
                        target_id=symbol_id,
                        relationship_type=RelationshipType.IMPORTS,
                        properties={"symbol_name": name},
                    ))

    def _iter_functions_with_class(
        self, module: ModuleInfo
    ) -> list[tuple[FunctionInfo, ClassInfo | None]]:
        """Yield every function in the module with its enclosing class."""

        def walk_func(
            func: FunctionInfo, cls: ClassInfo | None
        ) -> Iterator[tuple[FunctionInfo, ClassInfo | None]]:
            yield func, cls
            for nested in func.nested_functions:
                yield from walk_func(nested, cls)

        def walk_class(cls: ClassInfo) -> Iterator[tuple[FunctionInfo, ClassInfo | None]]:
            for method in cls.methods:
                yield from walk_func(method, cls)
            for nested in cls.nested_classes:
                yield from walk_class(nested)

        result: list[tuple[FunctionInfo, ClassInfo | None]] = []
        for cls in module.classes:
            result.extend(walk_class(cls))
        for func in module.functions:
            result.extend(walk_func(func, None))
        return result

    def _resolve_calls(self, module: ModuleInfo, file_id: str) -> None:
        """Resolve function calls to their definitions."""
        imports = self.file_imports.get(file_id, {})

        for func, parent_class in self._iter_functions_with_class(module):
            call_counts: dict[str, int] = defaultdict(int)

            for ref in func.references:
                if ref.ref_type != "call":
                    continue
                target_id = self._resolve_symbol(
                    ref.name, file_id, imports, module,
                    parent_class=parent_class, enclosing_func=func,
                )
                if target_id:
                    ref.resolved_id = target_id
                    call_counts[target_id] += 1
                else:
                    ref.resolved_id = ""
                    self.unresolved_references.append(ref)

            for target_id in sorted(call_counts):
                self.relationships.append(Relationship(
                    source_id=func.id,
                    target_id=target_id,
                    relationship_type=RelationshipType.CALLS,
                    properties={"call_count": call_counts[target_id]},
                ))

    def _resolve_symbol(
        self,
        name: str,
        file_id: str,
        imports: dict[str, ImportEntry],
        module: ModuleInfo,
        parent_class: ClassInfo | None = None,
        enclosing_func: FunctionInfo | None = None,
    ) -> str | None:
        """
        Resolve a symbol name to its definition ID.

        Resolution order (matching Python scoping closely enough for
        static analysis; see module docstring for documented deviations):

        1. Dotted names:
           a. ``self.x``/``cls.x`` -> method of the enclosing class
           b. first part is an import alias -> qualified name + rest
        2. Bare names:
           a. nested functions of the enclosing function (closure scope)
           b. module scope (functions, classes)
           c. import aliases
        3. Dotted names rooted in an explicit plain import of a module.

        Uses caching to avoid O(N^2) lookups.
        """
        cache_key = (
            f"{file_id}:{parent_class.id if parent_class else ''}:"
            f"{enclosing_func.id if enclosing_func else ''}:{name}"
        )
        if cache_key in self._symbol_resolution_cache:
            return self._symbol_resolution_cache[cache_key]

        result = self._resolve_symbol_uncached(
            name, file_id, imports, module, parent_class, enclosing_func
        )

        self._symbol_resolution_cache[cache_key] = result
        return result

    def _kind_of(self, symbol_id: str) -> str:
        entry = self.symbols.get(symbol_id)
        return entry.kind if entry else ""

    def _resolve_symbol_uncached(
        self,
        name: str,
        file_id: str,
        imports: dict[str, ImportEntry],
        module: ModuleInfo,
        parent_class: ClassInfo | None = None,
        enclosing_func: FunctionInfo | None = None,
    ) -> str | None:
        """Internal uncached symbol resolution."""
        # Handle attribute access (x.y.z)
        if "." in name:
            parts = name.split(".")
            first_part = parts[0]

            # Check if first part is self/cls
            if first_part in ("self", "cls") and parent_class:
                method_name = parts[1] if len(parts) > 1 else None
                if method_name:
                    target_id = f"{parent_class.id}::{method_name}"
                    if target_id in self.symbols and \
                            self._kind_of(target_id) in self._CALLABLE_KINDS:
                        return target_id

            # Check if first part is an import alias
            if first_part in imports:
                import_entry = imports[first_part]
                rest = ".".join(parts[1:])
                full_qualified = f"{import_entry.qualified_name}.{rest}"
                resolved = self.qualified_to_id.get(full_qualified)
                if resolved and self._kind_of(resolved) in self._CALLABLE_KINDS:
                    return resolved
                return None

            # Only resolve dotted names rooted in an explicit import.
            if any(
                imp.module_name and name.startswith(imp.module_name + ".")
                for imp in module.imports if not imp.imported_names
            ):
                resolved = self.qualified_to_id.get(name)
                if resolved and self._kind_of(resolved) in self._CALLABLE_KINDS:
                    return resolved
            return None

        # Bare names -- closure scope first (nested functions)
        if enclosing_func is not None:
            for nested in enclosing_func.nested_functions:
                if nested.name == name:
                    return nested.id

        # Module scope (functions and classes; bare names never match other
        # modules' symbols)
        scoped_id = f"{file_id}::{name}"
        if scoped_id in self.symbols and self._kind_of(scoped_id) in self._CALLABLE_KINDS:
            return scoped_id

        # Imports
        if name in imports:
            import_entry = imports[name]
            resolved = self.qualified_to_id.get(import_entry.qualified_name)
            if resolved and self._kind_of(resolved) in self._CALLABLE_KINDS:
                return resolved

        return None

    def _resolve_inheritance(self, module: ModuleInfo, file_id: str) -> None:
        """Resolve class inheritance relationships."""
        imports = self.file_imports.get(file_id, {})

        def resolve_class(cls: ClassInfo) -> None:
            for base in cls.bases:
                target_id = self._resolve_symbol(base, file_id, imports, module)
                if target_id and self._kind_of(target_id) in self._CLASS_KINDS:
                    cls.resolved_bases.append(target_id)
                    self.relationships.append(Relationship(
                        source_id=cls.id,
                        target_id=target_id,
                        relationship_type=RelationshipType.INHERITS,
                        properties={"base_name": base},
                    ))
            for nested in cls.nested_classes:
                resolve_class(nested)

        for cls in module.classes:
            resolve_class(cls)

    def _collect_declared_imports(self, module: ModuleInfo) -> None:
        """
        Record every dotted import target this module declares.

        Both resolved and unresolved declarations are recorded so importers
        can be discovered when a previously missing dependency (module or
        symbol) becomes available later. ``from x import y`` records
        ``x`` and ``x.y``; ``import x`` records ``x``.
        """
        targets: set[str] = set()
        for imp in module.imports:
            base = imp.resolved_module or imp.module_name
            if base:
                targets.add(base)
            for name in imp.imported_names:
                if name == "*":
                    continue
                full = f"{base}.{name}" if base else name
                targets.add(full)
        module.declared_imports = sorted(targets)

    # =========================================================================
    # Stage 6: Validation and normalization
    # =========================================================================

    def _dedupe_relationships(self) -> None:
        """Collapse duplicate edges, merging their properties."""
        merged: dict[
            tuple[RelationshipType, str, str], Relationship
        ] = {}

        for rel in self.relationships:
            key = (rel.relationship_type, rel.source_id, rel.target_id)
            existing = merged.get(key)
            if existing is None:
                merged[key] = rel
                continue
            # Merge list-valued properties (e.g. imported_names of two
            # from-imports of the same module).
            for prop_key, value in rel.properties.items():
                current = existing.properties.get(prop_key)
                if isinstance(current, list) and isinstance(value, list):
                    combined = list(current)
                    for item in value:
                        if item not in combined:
                            combined.append(item)
                    existing.properties[prop_key] = combined

        self.relationships = list(merged.values())

    def validate_graph(self) -> None:
        """
        Validate that every relationship endpoint exists in the symbol table.

        Problems are collected in ``validation_errors``; the parse still
        succeeds so partial projects remain explorable.
        """
        self.validation_errors = []
        known = set(self.symbols)
        for rel in self.relationships:
            if rel.source_id not in known:
                self.validation_errors.append(
                    f"dangling source: {rel.source_id} -> {rel.target_id} "
                    f"({rel.relationship_type.value})"
                )
            if rel.target_id not in known:
                self.validation_errors.append(
                    f"dangling target: {rel.source_id} -> {rel.target_id} "
                    f"({rel.relationship_type.value})"
                )
        if self.validation_errors:
            self.log.error(
                "graph_validation_failed",
                problems=len(self.validation_errors),
                first=self.validation_errors[0],
            )
