"""Check 0: static checks on a generated test, before it is ever run (stdlib `ast` only)."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

from testpulse.generate.observe import is_observe
from testpulse.models import GeneratedTest, Target

_HTTPX_CALLS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream",
                "Client", "AsyncClient"}
_PATCHERS = ("patch", "patch.object", "mock.patch", "mock.patch.object", "mocker.patch",
             "mocker.patch.object", "monkeypatch.setattr", "monkeypatch.delattr")
_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def repo_modules(snapshot_dir: Path) -> set[str]:
    """Top-level module names of the snapshot's Python code."""
    names: set[str] = set()
    for path in Path(snapshot_dir).rglob("*.py"):
        parts = path.relative_to(snapshot_dir).parts
        if parts[0] in ("src", "backend") and len(parts) > 1:
            parts = parts[1:]
        names.add(parts[0].removesuffix(".py"))
    return names - {"__init__", "conftest", "setup"}


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([node.id, *reversed(parts)])


def _aliases(sources: list[str], function: ast.AST) -> dict[str, str]:
    """local name -> what it was imported as ("sleep" -> "time.sleep")."""
    found: dict[str, str] = {}
    trees: list[ast.AST] = [function]
    for source in sources:
        try:
            trees.append(ast.parse(source))
        except SyntaxError:
            continue
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    found[local] = alias.name if alias.asname else local
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    found[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return found


def _with_helpers(function: ast.FunctionDef, preamble: list[str]) -> list[ast.AST]:
    """The test plus the module-level helpers it refers to."""
    helpers: dict[str, ast.AST] = {}
    for source in preamble:
        try:
            for node in ast.parse(source).body:
                if isinstance(node, ast.FunctionDef):
                    helpers[node.name] = node
        except SyntaxError:
            continue
    used, queue = [function], [function]
    while queue:
        for node in ast.walk(queue.pop()):
            name = node.id if isinstance(node, ast.Name) else (
                node.arg if isinstance(node, ast.arg) else None)  # a helper fixture
            if name in helpers:
                helper = helpers.pop(name)
                used.append(helper)
                queue.append(helper)
    return used


def _calls(nodes: list[ast.AST]) -> Iterator[ast.Call]:
    for root in nodes:
        for node in ast.walk(root):
            if isinstance(node, ast.Call):
                yield node


def _is_raises(call: ast.Call, aliases: dict[str, str]) -> bool:
    name = _dotted(call.func)
    return name == "pytest.raises" or aliases.get(name) == "pytest.raises"


def _is_weak(expr: ast.expr) -> bool:
    """`x is not None`, `x != None` or `isinstance(...)`: true for almost any behaviour."""
    if isinstance(expr, ast.Call):
        return _dotted(expr.func) == "isinstance"
    return (isinstance(expr, ast.Compare) and len(expr.ops) == 1
            and isinstance(expr.ops[0], ast.IsNot | ast.NotEq)
            and isinstance(expr.comparators[0], ast.Constant)
            and expr.comparators[0].value is None)


def _cannot_fail(function: ast.FunctionDef, has_raises: bool) -> bool:
    checks: list[ast.expr] = []
    for node in ast.walk(function):
        if isinstance(node, ast.Assert):
            test = node.test
            if isinstance(test, ast.Constant):
                return True
            if (isinstance(test, ast.Compare) and len(test.ops) == 1
                    and isinstance(test.ops[0], ast.Eq | ast.Is)
                    and ast.dump(test.left) == ast.dump(test.comparators[0])):
                return True
            checks.append(test)
        elif is_observe(node) and node.args:
            if isinstance(node.args[0], ast.Constant):
                return True
            checks.append(node.args[0])
    return bool(checks) and not has_raises and all(_is_weak(c) for c in checks)


def _swallows(function: ast.FunctionDef) -> bool:
    def empty(statement: ast.stmt) -> bool:
        return isinstance(statement, ast.Pass) or (
            isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))

    return any(all(empty(s) for s in handler.body)
               for node in ast.walk(function) if isinstance(node, ast.Try)
               for handler in node.handlers)


def _exercises_unit(nodes: list[ast.AST], target: Target, label: str) -> bool:
    parts = target.node_id.split("::")[1:]
    if label == "__init__" and len(parts) > 1:
        label = parts[-2]
    elif label.startswith("__"):
        return True  # dunder methods run implicitly
    if any(_dotted(c.func).split(".")[-1] == label for c in _calls(nodes)):
        return True
    if any(isinstance(c.func, ast.Attribute) and c.func.attr == label for c in _calls(nodes)):
        return True
    # a property of a class is read, not called
    return len(parts) > 1 and any(isinstance(n, ast.Attribute) and n.attr == label
                                  for root in nodes for n in ast.walk(root))


def _exercises_route(nodes: list[ast.AST], route: str) -> bool:
    method, _, path = route.partition(" ")
    segments = [p for p in path.split("/") if p and "{" not in p]
    for call in _calls(nodes):
        name = _dotted(call.func)
        args = list(call.args)
        if name == "client.request" and args:
            first = args.pop(0)
            if not (isinstance(first, ast.Constant) and str(first.value).upper() == method):
                continue
        elif name != f"client.{method.lower()}" or method.lower() not in _HTTP_METHODS:
            continue
        url = args[0] if args else next((k.value for k in call.keywords if k.arg == "url"), None)
        if url is None:
            continue
        text = "".join(n.value for n in ast.walk(url)
                       if isinstance(n, ast.Constant) and isinstance(n.value, str))
        if (all(s in text for s in segments)
                or not isinstance(url, ast.Constant | ast.JoinedStr | ast.BinOp)):
            return True  # a URL built in a variable cannot be read statically
    return False


def _mocks_app(nodes: list[ast.AST], aliases: dict[str, str], in_repo: set[str]) -> bool:
    for call in _calls(nodes):
        if _dotted(call.func) not in _PATCHERS or not call.args:
            continue
        first = call.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if first.value.split(".")[0] in in_repo:
                return True
            continue
        root = _dotted(first).split(".")[0]
        if aliases.get(root, "").split(".")[0] in in_repo:
            return True
    return False


def _forbidden(nodes: list[ast.AST], aliases: dict[str, str]) -> str | None:
    names: list[str] = []
    for call in _calls(nodes):
        dotted = _dotted(call.func)
        root, _, rest = dotted.partition(".")
        if root not in aliases:
            continue
        names.append(f"{aliases[root]}.{rest}" if rest else aliases[root])
    seeded = "random.seed" in names
    for name in names:
        root, _, member = name.partition(".")
        if (name == "time.sleep" or root in ("requests", "socket")
                or (root == "httpx" and member in _HTTPX_CALLS)):
            return name
        if root == "random" and member not in ("seed", "Random") and not seeded:
            return name
    return None


def check_test(test: GeneratedTest, target: Target, in_repo_modules: set[str]) -> str | None:
    """None if ok, else a one-line reason shown to the Writer."""
    try:
        function = next(n for n in ast.parse(test.source).body if isinstance(n, ast.FunctionDef))
    except (SyntaxError, StopIteration):
        return "not a plain test function"
    if any(re.search(r"\bparametrize\b", ast.unparse(d)) for d in function.decorator_list):
        return "parametrize is not supported; write separate tests"

    preamble = [s for s in test.imports if not s.startswith(("import ", "from "))]
    aliases = _aliases([s for s in test.imports if s.startswith(("import ", "from "))], function)
    nodes = _with_helpers(function, preamble)
    observes = [n for n in ast.walk(function) if is_observe(n)]
    has_assert = any(isinstance(n, ast.Assert) for n in ast.walk(function))
    has_raises = any(_is_raises(c, aliases) for c in _calls([function]))

    if not (has_assert or observes or has_raises):
        return "no assertion, observe() or pytest.raises"
    if _cannot_fail(function, has_raises):
        return "assertion cannot fail"
    for block in ast.walk(function):
        if isinstance(block, ast.If | ast.For | ast.AsyncFor | ast.While | ast.Try) and any(
                isinstance(n, ast.Assert) or is_observe(n) for n in ast.walk(block)):
            return "conditional assertion"
    direct = [s.value for s in function.body if isinstance(s, ast.Expr)]
    if any(call not in direct for call in observes):
        return "observe() must be a top-level statement"
    if any(len(c.args) != 1 or c.keywords or isinstance(c.args[0], ast.Starred) for c in observes):
        return "observe() takes exactly one argument"
    if _swallows(function):
        return "swallowed exception"

    label = target.node_id.split("::")[-1].split("@")[0]
    if target.scope == "unit" and not _exercises_unit(nodes, target, label):
        return f"target {label} is never called"
    if target.scope == "integration" and target.route and not _exercises_route(nodes, target.route):
        return f"route {target.route} is never requested"
    if _mocks_app(nodes, aliases, in_repo_modules):
        return "mocks application code"
    banned = _forbidden(nodes, aliases)
    if banned:
        return f"non-deterministic or network call: {banned}"
    return None
