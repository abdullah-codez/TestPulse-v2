"""`observe(expr)` statements: find them and turn them into asserts on the recorded values."""

from __future__ import annotations

import ast

from testpulse.models import GeneratedTest

MAX_VALUE_CHARS = 1500
# Expressions that bind looser than `==` and so must be parenthesised before comparing.
_NEEDS_PARENS = (ast.BoolOp, ast.Compare, ast.IfExp, ast.Lambda, ast.NamedExpr, ast.UnaryOp,
                 ast.Yield, ast.Await)


def is_observe(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "observe")


def observe_calls(source: str) -> list[ast.Expr]:
    """The top-level `observe(...)` statements of the test function, in order."""
    function = next((n for n in ast.parse(source).body
                     if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)), None)
    if function is None:
        return []
    return [s for s in function.body if isinstance(s, ast.Expr) and is_observe(s.value)]


def _offset(line_starts: list[int], lineno: int, col: int) -> int:
    return line_starts[lineno - 1] + col  # ast columns are UTF-8 byte offsets


MASK = "<VALUE TO PREDICT>"


def _drop_prose(tree: ast.AST) -> None:
    """Remove docstrings and other bare string statements (the Writer's words after reading
    the code) from every function and class body; string arguments stay, they are inputs."""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module):
            body = [s for s in node.body
                    if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                            and isinstance(s.value.value, str))]
            node.body = body or [ast.Pass()]


def mask_observe(test: GeneratedTest) -> str:
    """The test as the oracle sees it: the value is hidden, the observed expression is named.

    Comments, docstrings (of the test and of its helpers), the decorators and the test's name
    are the Writer's words after reading the code, so they are left out.
    """
    module = ast.parse(test.source)
    function = next(n for n in module.body if isinstance(n, ast.FunctionDef))
    function.name, function.decorator_list = "test_case", []
    _drop_prose(function)
    observed = ""
    for statement in function.body:
        if isinstance(statement, ast.Expr) and is_observe(statement.value):
            observed = ast.unparse(statement.value.args[0])
            statement.value.args = [ast.Name(id="__TP_MASK__")]
    helpers = [e for e in test.imports if not e.startswith(("import ", "from "))]
    imports = [e for e in test.imports if e.startswith(("import ", "from "))]
    text = "\n".join(imports)
    for helper in helpers:
        tree = ast.parse(helper)
        _drop_prose(tree)
        text += "\n\n" + ast.unparse(tree)
    text += "\n\n" + ast.unparse(function)
    return text.replace("observe(__TP_MASK__)",
                        f"observe({MASK})  # the value of: {observed}").strip()


def rewrite_observes(test: GeneratedTest, values: list[str]) -> str:
    calls = observe_calls(test.source)
    if len(values) != len(calls):
        raise ValueError(f"{test.name}: {len(values)} values for {len(calls)} observe() calls")
    data = test.source.encode("utf-8")
    line_starts = [0]
    for line in data.splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))
    # back to front, so earlier offsets stay valid; comments around a statement are untouched
    for statement, value in reversed(list(zip(calls, values, strict=True))):
        argument = statement.value.args[0]
        text = ast.get_source_segment(test.source, argument)
        indent = " " * statement.col_offset
        if "\n" in text:
            text = f"(\n{indent}    {text}\n{indent})"
        elif isinstance(argument, _NEEDS_PARENS):
            text = f"({text})"
        start = _offset(line_starts, statement.lineno, statement.col_offset)
        end = _offset(line_starts, statement.end_lineno, statement.end_col_offset)
        data = data[:start] + f"assert {text} == {value}".encode() + data[end:]
    return data.decode("utf-8")


def unrewrite_asserts(test: GeneratedTest) -> tuple[str, list[tuple[str, str]]]:
    """The reverse of `rewrite_observes`, for re-reading a protect test's values on new code:
    every `assert <expr> == <literal>` statement becomes `observe(<expr>)`. Returns the new
    source and (expression, recorded literal) per observe() call, in order."""
    if test.pinned:
        raise ValueError("a pinned test is never edited")
    function = next((n for n in ast.parse(test.source).body
                     if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)), None)
    found: list[tuple[ast.Assert, str, str]] = []
    for node in function.body if function else []:
        if not (isinstance(node, ast.Assert) and node.msg is None
                and isinstance(node.test, ast.Compare) and len(node.test.ops) == 1
                and isinstance(node.test.ops[0], ast.Eq)):
            continue
        literal = ast.get_source_segment(test.source, node.test.comparators[0])
        try:
            ast.literal_eval(literal)
        except (ValueError, SyntaxError):
            continue
        found.append((node, ast.get_source_segment(test.source, node.test.left), literal))
    data = test.source.encode("utf-8")
    line_starts = [0]
    for line in data.splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))
    for node, expression, _ in reversed(found):
        start = _offset(line_starts, node.lineno, node.col_offset)
        end = _offset(line_starts, node.end_lineno, node.end_col_offset)
        data = data[:start] + f"observe({expression})".encode() + data[end:]
    return data.decode("utf-8"), [(expression, literal) for _, expression, literal in found]
