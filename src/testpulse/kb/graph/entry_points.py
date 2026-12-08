"""
TestPulse — FastAPI Entry Points Detector
Inspects decorated functions to discover API routes, HTTP methods, route paths,
router prefixes, and dependency injection references (Depends).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from testpulse.kb.graph.ast_extractor import SymbolNode

# Route decorators on ANY router/app variable name:
#   @app.get("/items"), @router.post("/orders"), @orders_router.delete("/{id}"),
#   @app.api_route("/x", methods=["GET"])
_ROUTE_DECORATOR_PATTERN = re.compile(
    r"^@\s*(?P<receiver>[A-Za-z_][\w]*)\.(?P<method>get|post|put|delete|patch|options|head|api_route)"
    r"\s*\(\s*(?:path\s*=\s*)?(?P<q>['\"])(?P<path>.*?)(?P=q)",
    re.IGNORECASE,
)

# Explicit methods list inside @x.api_route(..., methods=["GET", "POST"])
_API_ROUTE_METHODS_PATTERN = re.compile(r"methods\s*=\s*\[([^\]]*)\]")

# Depends(provider) / Depends(module.provider) / Security(provider)
_DEPENDS_PATTERN = re.compile(r"\b(?:Depends|Security)\s*\(\s*(?:dependency\s*=\s*)?([A-Za-z_][\w.]*)")

# router = APIRouter(prefix="/orders", ...)
_ROUTER_PREFIX_PATTERN = re.compile(
    r"^\s*([A-Za-z_]\w*)\s*(?::\s*[\w.]+\s*)?=\s*(?:fastapi\.)?APIRouter\s*\((?P<args>[^)]*)\)",
    re.MULTILINE,
)
_PREFIX_ARG_PATTERN = re.compile(r"prefix\s*=\s*(['\"])(.*?)\1")


def _join_route(prefix: str | None, path: str) -> str:
    """Mirrors FastAPI semantics: the effective path is the plain concatenation prefix + path."""
    if not prefix:
        return path or "/"
    return prefix.rstrip("/") + path


def detect_router_prefixes(file_source: str) -> dict[str, str]:
    """Returns {router_variable: prefix} for APIRouter(prefix=...) declarations in a file."""
    prefixes: dict[str, str] = {}
    for match in _ROUTER_PREFIX_PATTERN.finditer(file_source):
        prefix_match = _PREFIX_ARG_PATTERN.search(match.group("args"))
        if prefix_match:
            prefixes[match.group(1)] = prefix_match.group(2)
    return prefixes


def _signature_dependencies(node: SymbolNode) -> list[str]:
    """Extracts Depends(...) providers from the decorator list and the function signature only."""
    deps: list[str] = []
    haystacks = [*node.decorators, node.signature or ""]
    if not node.signature and node.body_source:
        # Fallback: header up to the first line ending with ':' at paren depth 0
        haystacks.append(node.body_source.split("\n\n", 1)[0])
    for text in haystacks:
        for dep_match in _DEPENDS_PATTERN.finditer(text):
            dep_name = dep_match.group(1).split(".")[-1]
            if dep_name not in deps:
                deps.append(dep_name)
    return deps


def detect_entry_point(
    node: SymbolNode,
    router_prefixes: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """
    Checks if a SymbolNode is a FastAPI entry point based on its decorators.
    Returns route metadata if matched, otherwise None.
    """
    if not node.decorators or node.node_type not in ("function", "method"):
        return None

    for dec in node.decorators:
        match = _ROUTE_DECORATOR_PATTERN.search(dec)
        if not match:
            continue

        method = match.group("method").lower()
        if method == "api_route":
            methods_match = _API_ROUTE_METHODS_PATTERN.search(dec)
            listed = re.findall(r"['\"](\w+)['\"]", methods_match.group(1)) if methods_match else []
            http_method = (listed[0] if listed else "GET").upper()
        else:
            http_method = method.upper()

        route_path = match.group("path")
        receiver = match.group("receiver")
        prefix = (router_prefixes or {}).get(receiver)

        return {
            "is_entry_point": True,
            "http_method": http_method,
            "route_path": route_path,
            "router_variable": receiver,
            "router_prefix": prefix,
            "full_route_path": _join_route(prefix, route_path),
            "dependencies": _signature_dependencies(node),
        }

    return None


def annotate_entry_points(nodes: list[SymbolNode]) -> dict[str, dict[str, Any]]:
    """
    Scans all nodes, mutates node route attributes in-place,
    and returns a mapping of node_id -> route_metadata for all discovered FastAPI entry points.
    """
    prefixes_by_file: dict[str, dict[str, str]] = {
        n.source_file: detect_router_prefixes(n.body_source)
        for n in nodes
        if n.node_type == "file" and n.language == "python"
    }

    entry_points: dict[str, dict[str, Any]] = {}
    for node in nodes:
        route_meta = detect_entry_point(node, prefixes_by_file.get(node.source_file))
        if route_meta:
            node.is_entry_point = True
            node.http_method = route_meta["http_method"]
            node.route_path = route_meta["route_path"]
            node.router_prefix = route_meta["router_prefix"]
            node.full_route_path = route_meta["full_route_path"]
            node.dependencies = list(route_meta["dependencies"])
            entry_points[node.id] = route_meta
        elif node.node_type in ("function", "method") and node.language == "python":
            # Sub-dependencies: a Depends() provider can itself declare Depends(...)
            # (e.g. require_admin -> get_current_user -> get_db).
            node.dependencies = _signature_dependencies(node)
    return entry_points
