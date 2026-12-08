"""The Writer: its context, its calls, and the parsing and assembly of test modules."""

from __future__ import annotations

import ast
import re
import threading
from collections.abc import Callable

import structlog

from testpulse.generate.job import TargetJob, function_node
from testpulse.kb.code_facts import collect_module_constants, collect_type_context
from testpulse.kb.graph.queries import behavioural_predecessors, behavioural_successors
from testpulse.kb.tools import PlannerToolbox, tool_schemas
from testpulse.llm.prompts import render
from testpulse.llm.registry import capabilities_for
from testpulse.models import GeneratedTest

logger = structlog.get_logger(__name__)

MAX_CONTEXT_CHARS = 14_000
_MIN_TRIMMED_BLOCK = 600
_MAX_CALLEE_LINES = 40
_MAX_CALLERS = 5
_OBSERVE_IMPORT = "from tp_helpers import observe"
# Local Qdrant cannot be opened twice at once and every target worker has the search tools.
_SEARCH_LOCK = threading.Lock()


# -- test modules ------------------------------------------------------------

def _segment(lines: list[str], node: ast.stmt) -> str:
    """Full source of a statement, decorators included."""
    decorators = getattr(node, "decorator_list", None)
    start = decorators[0].lineno if decorators else node.lineno
    return "\n".join(lines[start - 1 : node.end_lineno])


def _obligation_tags(node: ast.FunctionDef) -> list[str]:
    tags: list[str] = []
    for decorator in node.decorator_list:
        if (isinstance(decorator, ast.Call)
                and ast.unparse(decorator.func).endswith("mark.obligations")):
            tags += [a.value for a in decorator.args
                     if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    return tags


def parse_module(source: str, target: str,
                 kind: str = "protect") -> tuple[list[str], list[GeneratedTest]]:
    """(import lines, tests). Module-level helpers travel with the imports of every test."""
    tree = ast.parse(source)
    lines = source.splitlines()
    imports: list[str] = []
    preamble: list[str] = []
    functions: list[ast.FunctionDef] = []
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            if not (isinstance(node, ast.ImportFrom) and node.module == "__future__"):
                imports.append(ast.get_source_segment(source, node))
        elif isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            functions.append(node)
        elif isinstance(node, ast.FunctionDef | ast.Assign | ast.AnnAssign) or (
                isinstance(node, ast.ClassDef) and not node.name.startswith("Test")):
            preamble.append(_segment(lines, node))
    tests = [GeneratedTest(name=f.name, target=target, kind=kind, source=_segment(lines, f),
                           obligations=_obligation_tags(f), imports=[*imports, *preamble])
             for f in functions]
    return imports, tests


def assemble_module(tests: list[GeneratedTest]) -> str:
    entries = list(dict.fromkeys(i.strip() for t in tests for i in t.imports))
    imports = ["import pytest"]
    if any("observe(" in t.source for t in tests):
        imports.append(_OBSERVE_IMPORT)
    imports += [e for e in entries if e.startswith(("import ", "from ")) and e not in imports]
    helpers = [e for e in entries if not e.startswith(("import ", "from "))]
    blocks = ["\n".join(imports), *helpers, *(t.source.rstrip() for t in tests)]
    return "\n\n\n".join(blocks) + "\n"


def unique_name(name: str, existing: set[str]) -> str:
    candidate, n = name, 1
    while candidate in existing:
        n += 1
        candidate = f"{name}_{n}"
    return candidate


def rename(test: GeneratedTest, existing: set[str]) -> GeneratedTest:
    name = unique_name(test.name, existing)
    if name == test.name:
        return test
    source = re.sub(rf"\bdef {re.escape(test.name)}\(", f"def {name}(", test.source, count=1)
    return test.model_copy(update={"name": name, "source": source})


# -- context -----------------------------------------------------------------

def _read(job: TargetJob, rel: str) -> list[str]:
    return (job.snapshot_dir / rel).read_text(encoding="utf-8-sig", errors="replace").splitlines()


def _numbered(lines: list[str], start: int, end: int) -> str:
    return "\n".join(f"{n:>4}| {lines[n - 1]}" for n in range(start, min(end, len(lines)) + 1))


def _factory_defaults(node: ast.FunctionDef) -> str:
    """The values a factory fills in (its first dict literal), so tests can rely on them:
    for example which password a user factory hashes."""
    found = next((n for n in ast.walk(node) if isinstance(n, ast.Dict) and n.keys), None)
    if found is None:
        return ""
    pairs = [f"{ast.unparse(k)}: {ast.unparse(v)}" for k, v in zip(found.keys, found.values,
                                                                  strict=True) if k is not None]
    return ", ".join(pairs)[:400]


def _setup_block(job: TargetJob) -> str:
    out = ["## Setup helpers",
           "Factories are imported with `from tp_setup import ...`; fixtures are test arguments."]
    try:
        body = ast.parse(job.tp_setup).body
    except SyntaxError:
        body = []
    for node in body:
        if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
            continue
        if any("fixture" in ast.unparse(d) for d in node.decorator_list):
            out.append(f"fixture {node.name}")
            continue
        out.append(f"def {node.name}({ast.unparse(node.args)})")
        defaults = _factory_defaults(node)
        if defaults:
            out.append(f"  # defaults: {defaults}")
        if node.name == "auth_headers":
            out.append("  # request headers of an authenticated user: "
                       "client.get(url, headers=auth_headers(db_session, user))")
    return "\n".join(out)


def _rules_block(job: TargetJob) -> str:
    return "\n".join(["## Rules for this module",
                      *(f"{c.rule_id}: {c.statement}" for c in job.cards)])


def _import_line(job: TargetJob) -> str:
    """How a test reaches the target; functions nested in a function cannot be imported."""
    function = function_node(job)
    module = str(job.kb.graph.nodes.get(job.target.node_id, {}).get("module_path") or "")
    outer = [n for n in ast.walk(ast.parse(job.file_source))
             if isinstance(n, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
             and n.lineno < function.lineno and (n.end_lineno or 0) >= (function.end_lineno or 0)]
    outer.sort(key=lambda n: n.lineno)
    if any(not isinstance(n, ast.ClassDef) for n in outer):
        return f"import: none - defined inside {outer[0].name}(); reach it through `client`"
    name = outer[0].name if outer else function.name
    return f"import: from {module} import {name}"


def _target_block(job: TargetJob) -> str:
    target = job.target
    function = function_node(job)
    start = function.decorator_list[0].lineno if function.decorator_list else function.lineno
    head = ["## Target", f"node id: {target.node_id}", f"scope: {target.scope}"]
    if target.route:
        head.append(f"route: {target.route}")
    head += [f"file: {target.file}", _import_line(job)]
    return "\n".join([*head, _numbered(job.file_source.splitlines(), start, target.end_line)])


def _callee_block(job: TargetJob) -> str:
    graph = job.kb.graph
    out = ["## Functions it calls"]
    for node_id in sorted(behavioural_successors(graph, job.target.node_id)):
        attrs = graph.nodes[node_id]
        if attrs.get("node_type") not in ("function", "method"):
            continue
        start, end = int(attrs.get("line_start") or 0), int(attrs.get("line_end") or 0)
        if start and end - start < _MAX_CALLEE_LINES:
            lines = _read(job, str(attrs["source_file"]))
            out.append(f"# {node_id}\n{_numbered(lines, start, end)}")
        else:
            signature = " ".join(str(attrs.get("signature") or attrs.get("label")).split())
            docstring = str(attrs.get("docstring") or "").strip()
            out.append(f"# {node_id}\n{signature}\n{docstring}".rstrip())
    return "\n".join(out)


def _caller_block(job: TargetJob) -> str:
    graph = job.kb.graph
    label = str(graph.nodes.get(job.target.node_id, {}).get("label") or "")
    out = ["## How callers use it"]
    for node_id in sorted(behavioural_predecessors(graph, job.target.node_id))[:_MAX_CALLERS]:
        attrs = graph.nodes[node_id]
        start, end = int(attrs.get("line_start") or 0), int(attrs.get("line_end") or 0)
        if not start or not attrs.get("source_file"):
            continue
        lines = _read(job, str(attrs["source_file"]))
        called = [n for n in range(start, min(end, len(lines)) + 1)
                  if re.search(rf"\b{re.escape(label)}\(", lines[n - 1])]
        if not called:
            continue
        shown = sorted({m for n in called for m in (n - 1, n, n + 1) if start <= m <= len(lines)})
        out.append(f"# {node_id}\n" + "\n".join(f"{n:>4}| {lines[n - 1]}" for n in shown))
    return "\n".join(out)


def _facts_block(job: TargetJob) -> str:
    graph, node_id = job.kb.graph, job.target.node_id
    constants = collect_module_constants(
        graph, job.snapshot_dir, [node_id, *sorted(behavioural_successors(graph, node_id))])
    classes = collect_type_context(graph, job.snapshot_dir, node_id,
                                   include_orm_models=job.target.scope == "integration")
    return "\n".join(["## Constants and classes", *constants, *classes])


def build_context(job: TargetJob) -> str:
    blocks = [_setup_block(job), _rules_block(job), _target_block(job), _callee_block(job),
              _caller_block(job), _facts_block(job)]
    for _ in range(6):  # trim the neighbourhood, longest block first
        excess = sum(len(b) + 2 for b in blocks) - MAX_CONTEXT_CHARS
        if excess <= 0:
            break
        index = max((3, 4, 5), key=lambda i: len(blocks[i]))
        keep = max(len(blocks[index]) - excess - 20, _MIN_TRIMMED_BLOCK)
        if keep >= len(blocks[index]):
            break
        blocks[index] = blocks[index][:keep] + "\n... (trimmed)"
    return "\n\n".join(blocks)


# -- calls -------------------------------------------------------------------

def _tool_handler(job: TargetJob) -> Callable[[str, str], str]:
    toolbox = PlannerToolbox(
        job.kb.graph, job.snapshot_dir, qdrant_path=job.kb.qdrant_path,
        code_collection=job.kb.code_collection, docs_collection=job.kb.docs_collection,
        query_embedder=job.kb.query_embedder_fn)

    def call(name: str, arguments: str) -> str:
        if name.startswith("search_"):
            with _SEARCH_LOCK:
                return toolbox.call(name, arguments)
        return toolbox.call(name, arguments)

    return call


def write_tests(job: TargetJob, mode: str, task_text: str) -> list[GeneratedTest]:
    """One Writer call; returns the tests of its module, not yet checked."""
    if any(t.pinned and t.source in task_text for t in job.tests.values()):
        raise ValueError("a pinned test is never sent to the Writer")
    task = render(f"writer_{mode}").rstrip()
    messages = [
        {"role": "system", "content": render("writer_system")},
        {"role": "user", "content": f"{build_context(job)}\n\n{task}\n{task_text}"},
    ]
    kwargs = {}
    if capabilities_for(job.settings.models_for("writer")[0]).tool_calls:
        kwargs = {"tools": tool_schemas(), "tool_handler": _tool_handler(job)}
    source = job.router.complete_code("writer", messages, **kwargs)
    job.save_work(f"writer_{mode}", source)
    try:
        _, tests = parse_module(source, job.target.node_id)
    except SyntaxError as exc:
        job.notes.append(f"{mode}: the Writer's module does not parse (line {exc.lineno})")
        return []
    names = set(job.tests)
    renamed: list[GeneratedTest] = []
    for test in tests:
        test = rename(test, names)
        names.add(test.name)
        renamed.append(test)
    return renamed
