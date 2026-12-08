"""
TestPulse — In-House Multi-Language AST Extractor
Adapted from Graphify (Graphify-Labs/graphify: detect.py & extract.py).
Specialized strictly for Python (Phase 1 primary target) and JavaScript/TypeScript
(structural discovery only; JS/TS test generation is deferred).

Each extracted ``SymbolNode`` carries everything downstream consumers need:
- graph builder: ids, containment (parent_id), imports, calls, class bases
- cross-file resolver: receiver-qualified calls and local/parameter type hints
- RAG chunker: exact line spans, signature, docstring
- target selection: cyclomatic complexity, test-file flag, entry-point metadata
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import tree_sitter_javascript as ts_javascript
import tree_sitter_python as ts_python
import tree_sitter_typescript as ts_typescript
from tree_sitter import Language, Node, Parser

from testpulse.kb.graph.entry_points import _ROUTE_DECORATOR_PATTERN

# Initialize Language grammars once
PY_LANGUAGE = Language(ts_python.language())
JS_LANGUAGE = Language(ts_javascript.language())
TS_LANGUAGE = Language(ts_typescript.language_typescript())
TSX_LANGUAGE = Language(ts_typescript.language_tsx())

# Default directories and files to ignore during codebase scanning
DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".testpulse",
    ".vendor",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".turbo",
    "coverage",
    "htmlcov",
    ".idea",
    ".vscode",
    "site-packages",
})

DEFAULT_IGNORE_FILES: frozenset[str] = frozenset({
    ".DS_Store",
    "Thumbs.db",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
})

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({
    ".py",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
})

# Directory names that mark client test code. Client tests are kept in the graph as
# read-only behavioral evidence (`test_evidence`) but are never selected as targets.
TEST_DIR_NAMES: frozenset[str] = frozenset({"tests", "test", "testing", "__tests__"})

# Standard built-in identifiers to filter out from function calls
BUILTIN_CALL_FILTER: frozenset[str] = frozenset({
    # Python built-ins
    "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes",
    "callable", "chr", "classmethod", "compile", "complex", "delattr",
    "dict", "dir", "divmod", "enumerate", "eval", "exec", "filter",
    "float", "format", "frozenset", "getattr", "globals", "hasattr",
    "hash", "help", "hex", "id", "input", "int", "isinstance",
    "issubclass", "iter", "len", "list", "locals", "map", "max",
    "memoryview", "min", "next", "object", "oct", "open", "ord",
    "pow", "print", "property", "range", "repr", "reversed", "round",
    "set", "setattr", "slice", "sorted", "staticmethod", "str",
    "sum", "super", "tuple", "type", "vars", "zip", "__import__",
    "Exception", "ValueError", "TypeError", "KeyError", "IndexError",
    "RuntimeError", "AttributeError", "NotImplementedError",
    # JS/TS common built-ins
    "console.log", "console.error", "console.warn", "console.info",
    "parseInt", "parseFloat", "isNaN", "isFinite", "encodeURI", "decodeURI",
    "String", "Number", "Boolean", "Array", "Object", "Function", "Symbol",
    "Error", "Promise", "RegExp", "Map", "Set", "WeakMap", "WeakSet",
    "JSON.stringify", "JSON.parse", "Math.floor", "Math.ceil", "Math.round",
    "Math.max", "Math.min", "Math.abs",
})

# Python decision points counted by cyclomatic complexity (McCabe-style).
_PY_BRANCH_TYPES: frozenset[str] = frozenset({
    "if_statement",
    "elif_clause",
    "for_statement",
    "while_statement",
    "except_clause",
    "conditional_expression",
    "case_clause",
    "if_clause",        # comprehension filter: [x for x in y if cond]
    "for_in_clause",    # comprehension loop
})

# Compound statements whose bodies may legally contain declarations
# (e.g. `if TYPE_CHECKING:`, `try: ... except ImportError:` at module/class level).
_PY_DECL_CONTAINERS: frozenset[str] = frozenset({
    "if_statement",
    "elif_clause",
    "else_clause",
    "try_statement",
    "except_clause",
    "finally_clause",
    "with_statement",
    "block",
})

_SIMPLE_DOTTED = re.compile(r"^[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*$")


@dataclass
class SymbolNode:
    """Represents a code symbol extracted from the AST."""

    id: str
    label: str
    node_type: str  # "file" | "class" | "function" | "method"
    source_file: str
    line_start: int
    line_end: int
    docstring: str | None = None
    parameters: list[str] = field(default_factory=list)
    return_type: str | None = None
    cyclomatic_complexity: int = 1
    calls: list[str] = field(default_factory=list)
    imports: list[dict[str, Any]] = field(default_factory=list)
    decorators: list[str] = field(default_factory=list)
    parent_id: str | None = None
    body_source: str = ""
    is_entry_point: bool = False
    http_method: str | None = None
    route_path: str | None = None
    dependencies: list[str] = field(default_factory=list)
    # --- Knowledge-base enrichment (M1 hardening) ---
    signature: str = ""
    qualified_name: str = ""
    module_path: str = ""
    language: str = "python"
    is_test: bool = False
    bases: list[str] = field(default_factory=list)
    qualified_calls: list[str] = field(default_factory=list)
    param_types: dict[str, str] = field(default_factory=dict)
    local_types: dict[str, str] = field(default_factory=dict)
    router_prefix: str | None = None
    full_route_path: str | None = None

    @property
    def name(self) -> str:
        """Alias for label for convenient symbol naming."""
        return self.label

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "node_type": self.node_type,
            "source_file": self.source_file,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "docstring": self.docstring,
            "parameters": self.parameters,
            "return_type": self.return_type,
            "cyclomatic_complexity": self.cyclomatic_complexity,
            "calls": self.calls,
            "imports": self.imports,
            "decorators": self.decorators,
            "parent_id": self.parent_id,
            "is_entry_point": self.is_entry_point,
            "http_method": self.http_method,
            "route_path": self.route_path,
            "dependencies": self.dependencies,
            "signature": self.signature,
            "qualified_name": self.qualified_name,
            "module_path": self.module_path,
            "language": self.language,
            "is_test": self.is_test,
            "bases": self.bases,
            "router_prefix": self.router_prefix,
            "full_route_path": self.full_route_path,
        }


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def is_test_path(rel_path: str) -> bool:
    """True if a workspace-relative POSIX path points at client test code."""
    p = PurePosixPath(rel_path)
    name = p.name
    if name == "conftest.py" or name.startswith("test_") or p.stem.endswith("_test"):
        return True
    if re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name):
        return True
    return any(part in TEST_DIR_NAMES for part in p.parts[:-1])


def module_path_from_rel(rel_path: str) -> str:
    """
    Converts a workspace-relative file path into a dotted module path.
    'services/discount_service.py' -> 'services.discount_service'
    'models/__init__.py'           -> 'models'
    """
    p = PurePosixPath(rel_path)
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] in ("__init__", "index"):
        parts = parts[:-1]
    return ".".join(parts)


def scan_source_files(root_dir: str | Path) -> list[Path]:
    """
    Recursively scans the root directory and returns a sorted list of supported
    source files, excluding ignored directories and vendor libraries.
    """
    root = Path(root_dir).resolve()
    discovered: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(root):
        # In-place filter directories to avoid recursing into ignored trees
        dirnames[:] = [
            d for d in dirnames
            if d not in DEFAULT_IGNORE_DIRS and not d.endswith(".egg-info")
        ]

        for fname in filenames:
            if fname in DEFAULT_IGNORE_FILES:
                continue
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() in SUPPORTED_EXTENSIONS:
                discovered.append(fpath)

    discovered.sort()
    return discovered


def _get_parser_for_file(path: Path) -> Parser | None:
    """Returns the appropriate tree-sitter Parser for the given file extension."""
    suffix = path.suffix.lower()
    if suffix == ".py":
        return Parser(PY_LANGUAGE)
    elif suffix in (".js", ".jsx", ".mjs", ".cjs"):
        return Parser(JS_LANGUAGE)
    elif suffix == ".ts":
        return Parser(TS_LANGUAGE)
    elif suffix == ".tsx":
        return Parser(TSX_LANGUAGE)
    return None


def _text(node: Node | None, source: bytes) -> str:
    if node is None:
        return ""
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Complexity
# ---------------------------------------------------------------------------

def _calculate_complexity_python(node: Node) -> int:
    """
    Calculates cyclomatic complexity for a Python function/method AST.
    Base complexity is 1. Increments for every decision point: if/elif, loops,
    except handlers, ternaries, match cases, comprehension clauses, and each
    boolean operator (`and` / `or`). Assertions are NOT decision points.
    """
    complexity = 1

    def walk(n: Node) -> None:
        nonlocal complexity
        if n.type in _PY_BRANCH_TYPES or n.type == "boolean_operator":
            complexity += 1
        for child in n.children:
            walk(child)

    walk(node)
    return complexity


def _calculate_complexity_js(node: Node) -> int:
    """Calculates cyclomatic complexity for a JS/TS function/method AST."""
    complexity = 1
    branch_types = {
        "if_statement",
        "for_statement",
        "for_in_statement",
        "while_statement",
        "do_statement",
        "catch_clause",
        "ternary_expression",
        "switch_case",
    }

    def walk(n: Node) -> None:
        nonlocal complexity
        if n.type in branch_types:
            complexity += 1
        elif n.type == "binary_expression":
            op_node = n.child_by_field_name("operator")
            if op_node and op_node.text in (b"&&", b"||", b"??"):
                complexity += 1
        for child in n.children:
            walk(child)

    walk(node)
    return complexity


def _extract_docstring_python(body_node: Node | None, source_bytes: bytes) -> str | None:
    """Extracts docstring from the first statement of a Python body if present."""
    if not body_node:
        return None
    for child in body_node.children:
        if child.type == "comment":
            continue
        if child.type == "expression_statement":
            for sub in child.children:
                if sub.type in ("string", "concatenated_string"):
                    raw = _text(sub, source_bytes)
                    clean = raw.strip()
                    # Strip string prefixes (r, u, b, f) before quote removal
                    clean = re.sub(r"^[rRuUbBfF]{1,2}(?=['\"])", "", clean)
                    for quote in ('"""', "'''", '"', "'"):
                        if clean.startswith(quote) and clean.endswith(quote) and len(clean) >= 2 * len(quote):
                            clean = clean[len(quote):-len(quote)].strip()
                            break
                    return clean if clean else None
        break
    return None


def _parse_python_parameters(params_node: Node | None, source: bytes) -> tuple[list[str], dict[str, str]]:
    """
    Returns (parameter_names, {name: annotation_text}) for a Python `parameters` node.
    Handles plain, typed, defaulted, typed+defaulted, *args and **kwargs parameters.
    """
    names: list[str] = []
    types: dict[str, str] = {}
    if params_node is None:
        return names, types

    for p in params_node.children:
        if not p.is_named:
            continue
        name: str | None = None
        annotation = p.child_by_field_name("type")

        if p.type == "identifier":
            name = _text(p, source)
        elif p.type in ("default_parameter", "typed_default_parameter"):
            name = _text(p.child_by_field_name("name"), source) or None
        elif p.type == "typed_parameter":
            # typed_parameter has no `name` field: first named child is the identifier
            # or a splat pattern (*args: int / **kw: str)
            first = next((c for c in p.children if c.is_named), None)
            if first is not None:
                if first.type == "identifier":
                    name = _text(first, source)
                elif first.type in ("list_splat_pattern", "dictionary_splat_pattern"):
                    inner = next((c for c in first.children if c.type == "identifier"), None)
                    prefix = "*" if first.type == "list_splat_pattern" else "**"
                    name = prefix + _text(inner, source) if inner else None
        elif p.type in ("list_splat_pattern", "dictionary_splat_pattern"):
            inner = next((c for c in p.children if c.type == "identifier"), None)
            prefix = "*" if p.type == "list_splat_pattern" else "**"
            name = prefix + _text(inner, source) if inner else None

        if name:
            names.append(name)
            if annotation is not None:
                types[name.lstrip("*")] = _text(annotation, source).strip()

    return names, types


def _iter_py_declarations(container: Node) -> Iterator[Node]:
    """
    Yields function/class/decorated declarations inside a module or class body,
    descending through compound statements (if/try/with) but never into function bodies.
    """
    for child in container.children:
        if child.type in ("function_definition", "class_definition", "decorated_definition"):
            yield child
        elif child.type in _PY_DECL_CONTAINERS:
            yield from _iter_py_declarations(child)


class CodeASTExtractor:
    """Extracts symbols, calls, imports, and metadata from Python and JS/TS ASTs."""

    def __init__(self, root_dir: str | Path) -> None:
        self.root_dir = Path(root_dir).resolve()

    def _rel_path(self, path: Path) -> str:
        """Returns normalized POSIX relative path from root directory."""
        try:
            return path.resolve().relative_to(self.root_dir).as_posix()
        except ValueError:
            return path.as_posix()

    def extract_all(self) -> list[SymbolNode]:
        """Scans root_dir and extracts all symbols from all discoverable source files."""
        files = scan_source_files(self.root_dir)
        nodes: list[SymbolNode] = []
        for f in files:
            nodes.extend(self.extract_file(f))
        return nodes

    def extract_file(self, file_path: Path) -> list[SymbolNode]:
        """Parses a single file and extracts its symbol nodes."""
        parser = _get_parser_for_file(file_path)
        if not parser:
            return []

        try:
            source_bytes = file_path.read_bytes()
        except OSError:
            return []

        tree = parser.parse(source_bytes)
        rel_path = self._rel_path(file_path)
        is_python = file_path.suffix.lower() == ".py"
        language = "python" if is_python else "javascript"
        is_test = is_test_path(rel_path)

        # Create the top-level File Node
        line_count = len(source_bytes.splitlines()) or 1
        file_node = SymbolNode(
            id=rel_path,
            label=file_path.name,
            node_type="file",
            source_file=rel_path,
            line_start=1,
            line_end=line_count,
            body_source=source_bytes.decode("utf-8", errors="replace"),
            module_path=module_path_from_rel(rel_path),
            qualified_name=module_path_from_rel(rel_path),
            language=language,
            is_test=is_test,
        )

        nodes: list[SymbolNode] = [file_node]

        if is_python:
            self._extract_python_symbols(tree.root_node, source_bytes, rel_path, file_node, nodes)
        else:
            self._extract_js_symbols(tree.root_node, source_bytes, rel_path, file_node, nodes)

        # Guarantee unique node IDs within the file (e.g. @property getter + @x.setter
        # share a name). Later duplicates are disambiguated by their start line.
        seen_ids: set[str] = set()
        for n in nodes:
            n.is_test = is_test
            n.language = language
            n.module_path = file_node.module_path
            if n.id in seen_ids:
                n.id = f"{n.id}@L{n.line_start}"
            seen_ids.add(n.id)

        return nodes

    # ------------------------------------------------------------------
    # Python
    # ------------------------------------------------------------------

    def _extract_python_symbols(
        self,
        root: Node,
        source: bytes,
        rel_path: str,
        file_node: SymbolNode,
        out_nodes: list[SymbolNode],
    ) -> None:
        """Walks Python AST extracting imports, classes, functions, and methods."""
        file_node.imports = self._collect_python_imports(root, source)

        def walk_declarations(
            n: Node,
            scope: list[str],
            parent_id: str | None,
            in_class: bool,
        ) -> None:
            decorators: list[str] = []
            target_def: Node = n

            if n.type == "decorated_definition":
                for child in n.children:
                    if child.type == "decorator":
                        decorators.append(_text(child, source).strip())
                definition = n.child_by_field_name("definition")
                if definition is not None:
                    target_def = definition

            if target_def.type == "function_definition":
                name_node = target_def.child_by_field_name("name")
                if not name_node:
                    return
                func_name = _text(name_node, source)
                body_node = target_def.child_by_field_name("body")

                params, param_types = _parse_python_parameters(
                    target_def.child_by_field_name("parameters"), source
                )
                ret_node = target_def.child_by_field_name("return_type")
                ret_type = _text(ret_node, source).strip() if ret_node else None

                sig_end = body_node.start_byte if body_node else target_def.end_byte
                signature = source[target_def.start_byte:sig_end].decode("utf-8", errors="replace").strip()

                scoped = [*scope, func_name]
                node_id = f"{rel_path}::{'::'.join(scoped)}"
                calls, qualified_calls = self._extract_python_calls(target_def, source)

                out_nodes.append(SymbolNode(
                    id=node_id,
                    label=func_name,
                    node_type="method" if in_class else "function",
                    source_file=rel_path,
                    line_start=target_def.start_point[0] + 1,
                    line_end=target_def.end_point[0] + 1,
                    docstring=_extract_docstring_python(body_node, source),
                    parameters=params,
                    return_type=ret_type,
                    cyclomatic_complexity=_calculate_complexity_python(target_def),
                    calls=calls,
                    decorators=decorators,
                    parent_id=parent_id or file_node.id,
                    body_source=_text(target_def, source),
                    signature=signature,
                    qualified_name=".".join(scoped),
                    qualified_calls=qualified_calls,
                    param_types=param_types,
                    local_types=self._extract_python_local_types(body_node, source),
                ))

                # Routes declared inside an app factory (`def create_app(): @app.get(...)`)
                # are real entry points; other nested functions stay out of the graph.
                if body_node is not None and not in_class:
                    for child in _iter_py_declarations(body_node):
                        if child.type == "decorated_definition" and any(
                            _ROUTE_DECORATOR_PATTERN.search(_text(d, source).strip())
                            for d in child.children if d.type == "decorator"
                        ):
                            walk_declarations(child, scoped, node_id, in_class=False)

            elif target_def.type == "class_definition":
                name_node = target_def.child_by_field_name("name")
                if not name_node:
                    return
                class_name = _text(name_node, source)
                body_node = target_def.child_by_field_name("body")

                bases: list[str] = []
                supers = target_def.child_by_field_name("superclasses")
                if supers is not None:
                    for b in supers.children:
                        if b.type in ("identifier", "attribute"):
                            bases.append(_text(b, source))

                sig_end = body_node.start_byte if body_node else target_def.end_byte
                signature = source[target_def.start_byte:sig_end].decode("utf-8", errors="replace").strip()

                scoped = [*scope, class_name]
                node_id = f"{rel_path}::{'::'.join(scoped)}"
                out_nodes.append(SymbolNode(
                    id=node_id,
                    label=class_name,
                    node_type="class",
                    source_file=rel_path,
                    line_start=target_def.start_point[0] + 1,
                    line_end=target_def.end_point[0] + 1,
                    docstring=_extract_docstring_python(body_node, source),
                    decorators=decorators,
                    parent_id=parent_id or file_node.id,
                    body_source=_text(target_def, source),
                    signature=signature,
                    qualified_name=".".join(scoped),
                    bases=bases,
                ))

                if body_node is not None:
                    for child in _iter_py_declarations(body_node):
                        walk_declarations(child, scoped, node_id, in_class=True)

        for decl in _iter_py_declarations(root):
            walk_declarations(decl, [], None, in_class=False)

    @staticmethod
    def _collect_python_imports(root: Node, source: bytes) -> list[dict[str, Any]]:
        """
        Collects module-level imports (including those nested in if/try blocks).
        Each record: {module, name, alias, line, kind}. Relative modules keep their
        leading dots (e.g. '..services.discount') for later package-aware resolution.
        """
        imports: list[dict[str, Any]] = []

        def visit(n: Node) -> None:
            line = n.start_point[0] + 1
            if n.type == "import_statement":
                for child in n.children:
                    if child.type == "dotted_name":
                        mod = _text(child, source)
                        imports.append({"module": mod, "name": mod, "alias": None, "line": line, "kind": "import"})
                    elif child.type == "aliased_import":
                        mod = _text(child.child_by_field_name("name"), source)
                        alias = _text(child.child_by_field_name("alias"), source) or None
                        imports.append({"module": mod, "name": mod, "alias": alias, "line": line, "kind": "import"})
            elif n.type == "import_from_statement":
                module_name = _text(n.child_by_field_name("module_name"), source)
                for child in n.children_by_field_name("name"):
                    if child.type == "dotted_name":
                        imports.append({
                            "module": module_name,
                            "name": _text(child, source),
                            "alias": None,
                            "line": line,
                            "kind": "from",
                        })
                    elif child.type == "aliased_import":
                        imports.append({
                            "module": module_name,
                            "name": _text(child.child_by_field_name("name"), source),
                            "alias": _text(child.child_by_field_name("alias"), source) or None,
                            "line": line,
                            "kind": "from",
                        })
                if any(c.type == "wildcard_import" for c in n.children):
                    imports.append({"module": module_name, "name": "*", "alias": None, "line": line, "kind": "from"})
            elif n.type in _PY_DECL_CONTAINERS:
                for c in n.children:
                    visit(c)

        for child in root.children:
            visit(child)
        return imports

    def _extract_python_calls(self, node: Node, source: bytes) -> tuple[list[str], list[str]]:
        """
        Extracts call identifiers from a Python node.
        Returns (call_names, qualified_calls):
          - call_names: bare callee names ('calculate_discount') — used by name lookups
          - qualified_calls: receiver-qualified forms ('self.helper', 'svc.calculate_discount',
            'DiscountService') — used for precise method resolution
        """
        calls: list[str] = []
        qualified: list[str] = []
        seen: set[str] = set()
        seen_q: set[str] = set()

        def walk(n: Node) -> None:
            if n.type == "call":
                func_node = n.child_by_field_name("function")
                if func_node is not None:
                    call_name: str | None = None
                    if func_node.type == "identifier":
                        call_name = _text(func_node, source)
                    elif func_node.type == "attribute":
                        call_name = _text(func_node.child_by_field_name("attribute"), source) or None

                    if call_name and call_name not in BUILTIN_CALL_FILTER:
                        if call_name not in seen:
                            seen.add(call_name)
                            calls.append(call_name)
                        full = _text(func_node, source)
                        if _SIMPLE_DOTTED.match(full) and full not in seen_q:
                            seen_q.add(full)
                            qualified.append(full)

            for child in n.children:
                walk(child)

        walk(node)
        return calls, qualified

    @staticmethod
    def _extract_python_local_types(body: Node | None, source: bytes) -> dict[str, str]:
        """
        Infers local variable "types" from simple assignments inside a function body:
          svc = DiscountService()          -> {'svc': 'DiscountService'}
          svc = get_discount_service()     -> {'svc': 'get_discount_service'} (resolved via return type)
          svc: DiscountService = make()    -> {'svc': 'DiscountService'}
        The resolver later decides whether the callee is a class or a factory function.
        """
        types: dict[str, str] = {}
        if body is None:
            return types

        def walk(n: Node) -> None:
            if n.type in ("function_definition", "class_definition", "lambda"):
                return
            if n.type == "assignment":
                left = n.child_by_field_name("left")
                right = n.child_by_field_name("right")
                annotation = n.child_by_field_name("type")
                if left is not None and left.type == "identifier":
                    var = _text(left, source)
                    if annotation is not None:
                        types[var] = _text(annotation, source).strip()
                    elif right is not None and right.type == "call":
                        fn = right.child_by_field_name("function")
                        fn_text = _text(fn, source)
                        if fn is not None and _SIMPLE_DOTTED.match(fn_text):
                            types[var] = fn_text
            for c in n.children:
                walk(c)

        for child in body.children:
            walk(child)
        return types

    # ------------------------------------------------------------------
    # JavaScript / TypeScript (structural discovery only — Phase 1 is Python)
    # ------------------------------------------------------------------

    def _extract_js_symbols(
        self,
        root: Node,
        source: bytes,
        rel_path: str,
        file_node: SymbolNode,
        out_nodes: list[SymbolNode],
    ) -> None:
        """Walks JavaScript/TypeScript AST extracting imports, classes, and functions."""
        file_imports: list[dict[str, Any]] = []

        for n in root.children:
            if n.type == "import_statement":
                source_node = n.child_by_field_name("source")
                mod_name = _text(source_node, source).strip("\"'") if source_node else ""
                file_imports.append({"module": mod_name, "name": mod_name, "alias": None, "line": n.start_point[0] + 1, "kind": "import"})
        file_node.imports = file_imports

        def walk_declarations(n: Node) -> None:
            target_node = n
            if n.type == "export_statement":
                decl = n.child_by_field_name("declaration")
                if decl:
                    target_node = decl

            if target_node.type in ("function_declaration", "generator_function_declaration"):
                name_node = target_node.child_by_field_name("name")
                if not name_node:
                    return
                func_name = _text(name_node, source)
                calls = self._extract_js_calls(target_node, source)
                out_nodes.append(SymbolNode(
                    id=f"{rel_path}::{func_name}",
                    label=func_name,
                    node_type="function",
                    source_file=rel_path,
                    line_start=target_node.start_point[0] + 1,
                    line_end=target_node.end_point[0] + 1,
                    cyclomatic_complexity=_calculate_complexity_js(target_node),
                    calls=calls,
                    parent_id=file_node.id,
                    body_source=_text(target_node, source),
                    qualified_name=func_name,
                ))

            elif target_node.type == "class_declaration":
                name_node = target_node.child_by_field_name("name")
                if not name_node:
                    return
                class_name = _text(name_node, source)
                node_id = f"{rel_path}::{class_name}"
                out_nodes.append(SymbolNode(
                    id=node_id,
                    label=class_name,
                    node_type="class",
                    source_file=rel_path,
                    line_start=target_node.start_point[0] + 1,
                    line_end=target_node.end_point[0] + 1,
                    parent_id=file_node.id,
                    body_source=_text(target_node, source),
                    qualified_name=class_name,
                ))

                body_node = target_node.child_by_field_name("body")
                if body_node:
                    for child in body_node.children:
                        if child.type != "method_definition":
                            continue
                        m_name_node = child.child_by_field_name("name")
                        if not m_name_node:
                            continue
                        m_name = _text(m_name_node, source)
                        out_nodes.append(SymbolNode(
                            id=f"{rel_path}::{class_name}::{m_name}",
                            label=m_name,
                            node_type="method",
                            source_file=rel_path,
                            line_start=child.start_point[0] + 1,
                            line_end=child.end_point[0] + 1,
                            cyclomatic_complexity=_calculate_complexity_js(child),
                            calls=self._extract_js_calls(child, source),
                            parent_id=node_id,
                            body_source=_text(child, source),
                            qualified_name=f"{class_name}.{m_name}",
                        ))

        for child in root.children:
            walk_declarations(child)

    def _extract_js_calls(self, node: Node, source: bytes) -> list[str]:
        """Extracts unique function/method call names from a JS/TS node."""
        calls: list[str] = []
        seen: set[str] = set()

        def walk(n: Node) -> None:
            if n.type == "call_expression":
                func_node = n.child_by_field_name("function")
                if func_node:
                    call_name: str | None = None
                    if func_node.type == "identifier":
                        call_name = _text(func_node, source)
                    elif func_node.type == "member_expression":
                        call_name = _text(func_node.child_by_field_name("property"), source) or None

                    if call_name and call_name not in BUILTIN_CALL_FILTER and call_name not in seen:
                        seen.add(call_name)
                        calls.append(call_name)

            for child in n.children:
                walk(child)

        walk(node)
        return calls
