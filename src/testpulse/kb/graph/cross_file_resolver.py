"""
TestPulse — Cross-File Edge Resolver
Adapted from Graphify (Graphify-Labs/graphify: resolution.py & build.py).

Implements 2-pass symbol and call resolution between modules, classes, and functions:

PASS 1 (EXTRACTED structure):
  - contains:      file -> top-level symbol, class -> method
  - imports_from:  file -> file (package-aware Python module resolution)
  - depends_on:    FastAPI route / dependency -> Depends(...) provider (incl. sub-dependencies)
  - inherits:      class -> base class

PASS 2 (calls):
  - EXTRACTED when the callee is provable from scope: same-file symbols, explicit imports
    (following package re-exports), `self.method()`, typed parameters / local variables
    (`svc: DiscountService` or `svc = get_service()` with an annotated return type),
    and imported module aliases (`mod.func()`).
  - INFERRED (weight < 1) only when a call name maps to exactly one symbol repo-wide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from testpulse.kb.graph.ast_extractor import SymbolNode

# Relations that represent behavioural coupling (used by traversals & blast radius)
CALL_RELATIONS: frozenset[str] = frozenset({"calls", "depends_on"})
STRUCTURAL_RELATIONS: frozenset[str] = frozenset({"contains", "imports_from", "inherits"})

# Identifiers inside type annotations that never name a user class
_TYPE_NOISE: frozenset[str] = frozenset({
    "Optional", "Union", "Annotated", "None", "Any", "list", "dict", "set", "tuple",
    "List", "Dict", "Set", "Tuple", "type", "Type", "Callable", "Iterable", "Iterator",
    "Sequence", "Mapping", "str", "int", "float", "bool", "bytes", "object", "Depends",
    "AsyncGenerator", "Generator", "Awaitable", "Coroutine",
})
_IDENT = re.compile(r"[A-Za-z_][\w]*")

_JS_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")


@dataclass
class ResolvedEdge:
    """Represents a directed relationship between two graph nodes."""

    source: str
    target: str
    relation: str  # "contains" | "imports_from" | "calls" | "inherits" | "depends_on"
    confidence: str  # "EXTRACTED" | "INFERRED"
    weight: float = 1.0
    source_file: str = ""
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "confidence": self.confidence,
            "weight": self.weight,
            "source_file": self.source_file,
            "line": self.line,
        }


class CrossFileResolver:
    """
    Resolves multi-file symbol relationships using explicit imports,
    containment hierarchies, type hints, and cross-module call invocations.
    """

    def __init__(self, nodes: list[SymbolNode], entry_points: dict[str, dict[str, Any]] | None = None) -> None:
        self.nodes = nodes
        self.nodes_by_id: dict[str, SymbolNode] = {n.id: n for n in nodes}
        self.entry_points = entry_points or {}

        # file_path -> File SymbolNode
        self.file_nodes: dict[str, SymbolNode] = {n.source_file: n for n in nodes if n.node_type == "file"}

        # dotted python module -> file path ('services.discount_service' -> 'services/discount_service.py')
        self.module_to_file: dict[str, str] = {}
        for fpath, fnode in self.file_nodes.items():
            if fnode.language == "python" and fnode.module_path:
                # Prefer a real module file over a same-named package __init__ only if no clash
                self.module_to_file.setdefault(fnode.module_path, fpath)

        # symbol_name -> list of nodes declaring this symbol (repo-wide)
        self.symbols_by_name: dict[str, list[SymbolNode]] = {}
        # file_path -> {label: node} for TOP-LEVEL symbols only (importable names)
        self.file_symbols: dict[str, dict[str, SymbolNode]] = {}
        # class_id -> {label: member node}
        self.class_members: dict[str, dict[str, SymbolNode]] = {}

        for n in nodes:
            if n.node_type not in ("function", "method", "class"):
                continue
            self.symbols_by_name.setdefault(n.label, []).append(n)
            parent = self.nodes_by_id.get(n.parent_id or "")
            if parent is None or parent.node_type == "file":
                self.file_symbols.setdefault(n.source_file, {}).setdefault(n.label, n)
            elif parent.node_type == "class":
                self.class_members.setdefault(parent.id, {}).setdefault(n.label, n)

        # class_id -> resolved base class ids (filled during pass 1)
        self.class_bases: dict[str, list[str]] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve(self) -> list[ResolvedEdge]:
        """Runs the two-pass edge resolution and returns all directed edges."""
        edges: dict[tuple[str, str, str], ResolvedEdge] = {}

        def add_edge(
            src: str,
            tgt: str,
            rel: str,
            conf: str,
            weight: float = 1.0,
            src_file: str = "",
            line: int | None = None,
        ) -> None:
            if src == tgt:
                return
            key = (src, tgt, rel)
            existing = edges.get(key)
            if existing is None:
                edges[key] = ResolvedEdge(src, tgt, rel, conf, weight, src_file, line)
            elif existing.confidence == "INFERRED" and conf == "EXTRACTED":
                # Upgrade confidence when a provable path is found later
                existing.confidence = "EXTRACTED"
                existing.weight = max(existing.weight, weight)

        # -------------------------------------------------------------
        # PASS 1: EXTRACTED structural edges
        # -------------------------------------------------------------
        for node in self.nodes:
            if node.parent_id and node.parent_id in self.nodes_by_id:
                add_edge(node.parent_id, node.id, "contains", "EXTRACTED",
                         src_file=node.source_file, line=node.line_start)

            if node.node_type == "file" and node.imports:
                for imp in node.imports:
                    for target_file in self._files_for_import(imp, node.source_file):
                        if target_file in self.file_nodes:
                            add_edge(node.id, self.file_nodes[target_file].id, "imports_from", "EXTRACTED",
                                     src_file=node.source_file, line=imp.get("line"))

            route_deps: list[str] = [str(d) for d in self.entry_points.get(node.id, {}).get("dependencies", [])]
            dep_names: list[str] = list(dict.fromkeys([*route_deps, *(node.dependencies or [])]))
            for dep_name in dep_names:
                target_sym = self._resolve_symbol_in_scope(dep_name, node.source_file)
                if target_sym:
                    add_edge(node.id, target_sym.id, "depends_on", "EXTRACTED",
                             src_file=node.source_file, line=node.line_start)

            if node.node_type == "class" and node.bases:
                resolved_bases: list[str] = []
                for base in node.bases:
                    base_sym = self._resolve_symbol_in_scope(base.split(".")[-1], node.source_file)
                    if base_sym is not None and base_sym.node_type == "class":
                        resolved_bases.append(base_sym.id)
                        add_edge(node.id, base_sym.id, "inherits", "EXTRACTED",
                                 src_file=node.source_file, line=node.line_start)
                self.class_bases[node.id] = resolved_bases

        # -------------------------------------------------------------
        # PASS 2: Call resolution
        # -------------------------------------------------------------
        for node in self.nodes:
            if node.node_type not in ("function", "method") or not node.calls:
                continue

            resolved_names: set[str] = set()
            for qualified in node.qualified_calls:
                target, conf, weight = self._resolve_call(node, qualified)
                if target is not None:
                    resolved_names.add(qualified.split(".")[-1])
                    add_edge(node.id, target.id, "calls", conf, weight=weight,
                             src_file=node.source_file, line=node.line_start)

            # Calls with complex receivers (e.g. `get_x().run()`) only have a bare name
            for call_name in node.calls:
                if call_name in resolved_names or any(q.split(".")[-1] == call_name for q in node.qualified_calls):
                    continue
                target = self._unique_global(call_name, node)
                if target is not None:
                    add_edge(node.id, target.id, "calls", "INFERRED", weight=0.5,
                             src_file=node.source_file, line=node.line_start)

        return list(edges.values())

    # ------------------------------------------------------------------
    # Module resolution
    # ------------------------------------------------------------------

    def _resolve_python_module(self, module_str: str, from_file: str) -> str | None:
        """
        Resolves a Python module reference to a workspace file path.
        Supports relative imports ('.', '..pkg.mod') and absolute imports whose package
        prefix differs from the scanned root (dot-boundary suffix matching).
        """
        if not module_str:
            return None

        level = len(module_str) - len(module_str.lstrip("."))
        rest = module_str[level:]

        if level > 0:
            base_parts = list(PurePosixPath(from_file).parent.parts)
            if level - 1 > len(base_parts):
                return None
            if level > 1:
                base_parts = base_parts[: len(base_parts) - (level - 1)]
            parts = base_parts + (rest.split(".") if rest else [])
            return self.module_to_file.get(".".join(parts))

        if rest in self.module_to_file:
            return self.module_to_file[rest]

        # Dot-boundary suffix matching (longest match wins):
        #   import 'tests.fixtures.app.models.order' when scanned root is 'app' -> 'models.order'
        #   import 'app.models' when files live under 'src/app/models.py'      -> 'src.app.models'
        best: tuple[int, str] | None = None
        multi_segment = "." in rest
        for mod, fpath in self.module_to_file.items():
            if not mod:
                continue
            score = 0
            if rest.endswith("." + mod):
                score = len(mod)
            elif multi_segment and mod.endswith("." + rest):
                score = len(rest)
            if score and (best is None or score > best[0]):
                best = (score, fpath)
        return best[1] if best else None

    def _resolve_js_module(self, module_str: str, from_file: str) -> str | None:
        if not module_str.startswith("."):
            return None
        base = PurePosixPath(from_file).parent
        parts: list[str] = []
        for part in (base / module_str).parts:
            if part == "..":
                if parts:
                    parts.pop()
            elif part != ".":
                parts.append(part)
        target = "/".join(parts)
        candidates = [target] + [target + ext for ext in _JS_EXTENSIONS] + [f"{target}/index{ext}" for ext in _JS_EXTENSIONS]
        return next((c for c in candidates if c in self.file_nodes), None)

    def _resolve_module_to_file(self, module_str: str, from_file: str) -> str | None:
        """Translates a Python dotted/relative import or JS relative path into a workspace file path."""
        from_node = self.file_nodes.get(from_file)
        if from_node is not None and from_node.language != "python":
            return self._resolve_js_module(module_str, from_file)
        return self._resolve_python_module(module_str, from_file)

    def _files_for_import(self, imp: dict[str, Any], from_file: str) -> list[str]:
        """All workspace files an import record pulls in (module and/or imported submodule)."""
        mod = str(imp.get("module", ""))
        name = str(imp.get("name", ""))
        if imp.get("kind") == "from" and name and name != "*":
            # `from pkg import submodule` -> edge to the submodule file itself
            sub = self._resolve_module_to_file(self._join_module(mod, name), from_file)
            if sub:
                return [sub]
        base = self._resolve_module_to_file(mod, from_file)
        return [base] if base else []

    @staticmethod
    def _join_module(module: str, name: str) -> str:
        if not module or module.endswith("."):
            return f"{module}{name}"
        return f"{module}.{name}"

    # ------------------------------------------------------------------
    # Symbol resolution
    # ------------------------------------------------------------------

    def _resolve_imported_symbol(
        self,
        symbol_name: str,
        from_file: str,
        _depth: int = 0,
    ) -> SymbolNode | None:
        """Finds whether from_file imported symbol_name and returns its definition (following re-exports)."""
        if _depth > 4:
            return None
        file_node = self.file_nodes.get(from_file)
        if not file_node or not file_node.imports:
            return None

        for imp in file_node.imports:
            if imp.get("kind") == "import":
                continue  # `import a.b` binds a module, not a symbol
            imp_name = str(imp.get("name") or "")
            if not imp_name or imp_name == "*":
                continue
            local_name = str(imp.get("alias") or imp_name)
            if local_name != symbol_name:
                continue

            mod = str(imp.get("module", ""))
            # `from pkg import submodule` binds a module, not a symbol
            if self._resolve_module_to_file(self._join_module(mod, imp_name), from_file):
                return None
            target_file = self._resolve_module_to_file(mod, from_file)
            if not target_file:
                return None
            target_sym = self.file_symbols.get(target_file, {}).get(imp_name)
            if target_sym is not None:
                return target_sym
            # Follow re-exports (e.g. services/__init__.py: from .discount import DiscountService)
            return self._resolve_imported_symbol(imp_name, target_file, _depth + 1)

        # Wildcard imports: from x import *
        for imp in file_node.imports:
            if imp.get("name") == "*":
                target_file = self._resolve_module_to_file(str(imp.get("module", "")), from_file)
                if target_file:
                    sym = self.file_symbols.get(target_file, {}).get(symbol_name)
                    if sym is not None:
                        return sym
        return None

    def _resolve_symbol_in_scope(self, symbol_name: str, from_file: str) -> SymbolNode | None:
        """Looks up a symbol in local file scope or through imports."""
        local = self.file_symbols.get(from_file, {}).get(symbol_name)
        if local:
            return local
        return self._resolve_imported_symbol(symbol_name, from_file)

    def _imported_module_file(self, alias: str, from_file: str) -> str | None:
        """If `alias` names an imported module in from_file, returns that module's file."""
        file_node = self.file_nodes.get(from_file)
        if not file_node:
            return None
        for imp in file_node.imports:
            mod = str(imp.get("module", ""))
            name = str(imp.get("name") or "")
            local = imp.get("alias")
            if imp.get("kind") == "import":
                bound = str(local) if local else mod.split(".")[0]
                if bound == alias:
                    return self._resolve_module_to_file(mod if local else mod.split(".")[0], from_file)
            elif str(local or name) == alias:
                sub = self._resolve_module_to_file(self._join_module(mod, name), from_file)
                if sub:
                    return sub
        return None

    def _class_member(self, class_id: str, member: str, _seen: set[str] | None = None) -> SymbolNode | None:
        """Finds a member on a class, walking resolved base classes (MRO approximation)."""
        seen = _seen or set()
        if class_id in seen:
            return None
        seen.add(class_id)
        found = self.class_members.get(class_id, {}).get(member)
        if found is not None:
            return found
        for base_id in self.class_bases.get(class_id, []):
            found = self._class_member(base_id, member, seen)
            if found is not None:
                return found
        return None

    def _class_from_type_expr(self, type_expr: str, from_file: str, _depth: int = 0) -> SymbolNode | None:
        """
        Resolves a type annotation or factory call target to a class node.
        'DiscountService' / 'Optional[DiscountService]' / 'get_discount_service' (factory
        whose return annotation is DiscountService) -> DiscountService class node.
        """
        if _depth > 3:
            return None
        for ident in _IDENT.findall(type_expr.split("=")[0]):
            if ident in _TYPE_NOISE:
                continue
            sym = self._resolve_symbol_in_scope(ident, from_file)
            if sym is None:
                continue
            if sym.node_type == "class":
                return sym
            if sym.node_type == "function" and sym.return_type:
                return self._class_from_type_expr(sym.return_type, sym.source_file, _depth + 1)
        return None

    def _unique_global(self, name: str, caller: SymbolNode) -> SymbolNode | None:
        candidates = self.symbols_by_name.get(name, [])
        if not caller.is_test:
            non_test = [c for c in candidates if not c.is_test]
            candidates = non_test or candidates
        candidates = [c for c in candidates if c.id != caller.id]
        return candidates[0] if len(candidates) == 1 else None

    def _resolve_call(self, node: SymbolNode, qualified: str) -> tuple[SymbolNode | None, str, float]:
        """Resolves one receiver-qualified call. Returns (target, confidence, weight)."""
        parts = qualified.split(".")
        name = parts[-1]

        if len(parts) == 1:
            local = self.file_symbols.get(node.source_file, {}).get(name)
            if local is not None and local.id != node.id:
                return local, "EXTRACTED", 1.0
            imported = self._resolve_imported_symbol(name, node.source_file)
            if imported is not None:
                return imported, "EXTRACTED", 1.0
            fallback = self._unique_global(name, node)
            return (fallback, "INFERRED", 0.7) if fallback else (None, "", 0.0)

        receiver = parts[0]

        # self.method() / cls.method() inside a class
        if receiver in ("self", "cls") and len(parts) == 2 and node.node_type == "method" and node.parent_id:
            member = self._class_member(node.parent_id, name)
            if member is not None:
                return member, "EXTRACTED", 1.0

        if len(parts) == 2:
            # Typed parameter or local variable: svc.calculate_discount()
            type_expr = node.local_types.get(receiver) or node.param_types.get(receiver)
            if type_expr:
                cls_node = self._class_from_type_expr(type_expr, node.source_file)
                if cls_node is not None:
                    member = self._class_member(cls_node.id, name)
                    if member is not None:
                        return member, "EXTRACTED", 1.0

            # Imported module alias: discount_service.calculate()
            mod_file = self._imported_module_file(receiver, node.source_file)
            if mod_file:
                sym = self.file_symbols.get(mod_file, {}).get(name)
                if sym is not None:
                    return sym, "EXTRACTED", 1.0

            # Class attribute access: DiscountService.create()
            cls_sym = self._resolve_symbol_in_scope(receiver, node.source_file)
            if cls_sym is not None and cls_sym.node_type == "class":
                member = self._class_member(cls_sym.id, name)
                if member is not None:
                    return member, "EXTRACTED", 1.0

        fallback = self._unique_global(name, node)
        if fallback is not None and fallback.node_type in ("method", "function"):
            return fallback, "INFERRED", 0.5
        return None, "", 0.0
