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
