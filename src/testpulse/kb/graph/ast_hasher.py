"""
TestPulse — AST Body Hasher
Calculates deterministic SHA-256 "logic fingerprints" for function, method, and class
bodies using a Tree-sitter canonical form.

Canonicalization rules:
- Comments are dropped.
- Docstrings (first string statement of a module/class/function body) are dropped.
- Formatting whitespace is irrelevant (tokens are emitted, not raw text).
- Block STRUCTURE is preserved (Python indentation is semantic: moving a statement
  out of an `if` block changes the fingerprint).
- Every operator and literal token is preserved verbatim (`a // 2` != `a // 3`,
  string contents such as URLs containing `//` or `#` are kept intact).

For class nodes the fingerprint covers the class's own body only (attributes,
decorators, bases) — nested method bodies are fingerprinted separately, so editing
one method does not mark the whole class as modified.
"""

from __future__ import annotations

import hashlib
import textwrap
from typing import TYPE_CHECKING

import tree_sitter_javascript as ts_javascript
import tree_sitter_python as ts_python
import tree_sitter_typescript as ts_typescript
from tree_sitter import Language, Node, Parser

if TYPE_CHECKING:
    from testpulse.kb.graph.ast_extractor import SymbolNode

_PY_PARSER = Parser(Language(ts_python.language()))
_JS_PARSER = Parser(Language(ts_javascript.language()))
_TS_PARSER = Parser(Language(ts_typescript.language_typescript()))

_COMMENT_TYPES: frozenset[str] = frozenset({"comment", "line_comment", "block_comment"})
_PY_BODY_OWNERS: frozenset[str] = frozenset({"module", "function_definition", "class_definition"})
_NESTED_DEF_TYPES: frozenset[str] = frozenset({
    "function_definition",
    "decorated_definition",
    "method_definition",
})


def _parser_for(language: str) -> Parser:
    lang = language.lower()
    if lang in ("javascript", "js", "jsx"):
        return _JS_PARSER
    if lang in ("typescript", "ts", "tsx"):
        return _TS_PARSER
    return _PY_PARSER


def _is_docstring(node: Node) -> bool:
    """True if node is a Python docstring statement (first statement of a body)."""
    if node.type != "expression_statement" or node.named_child_count != 1:
        return False
    child = node.named_children[0]
    if child.type not in ("string", "concatenated_string"):
        return False
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "block":
        owner = parent.parent
        if owner is None or owner.type not in _PY_BODY_OWNERS:
            return False
        container = parent
    elif parent.type == "module":
        container = parent
    else:
        return False
    first_stmt = next((c for c in container.named_children if c.type not in _COMMENT_TYPES), None)
    return first_stmt is not None and first_stmt == node


def _canonical_tokens(node: Node, src: bytes, out: list[str], skip_nested_defs: bool, depth: int) -> None:
    if node.type in _COMMENT_TYPES or _is_docstring(node):
        return
    if skip_nested_defs and depth > 0 and node.type in _NESTED_DEF_TYPES:
        out.append("<def>")
        return

    if node.child_count == 0:
        # Slice the caller-owned buffer; Node.text may read a freed temporary (segfault risk)
        text = src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
        out.append(text if text else node.type)
        return

    # Leaf-like string literals: keep their exact text (escape sequences, content).
    if node.type in ("string", "template_string"):
        text = src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
        out.append(text)
        return

    is_block = node.type in ("block", "statement_block")
    if is_block:
        out.append("{")
    for child in node.children:
        _canonical_tokens(child, src, out, skip_nested_defs, depth + 1)
    if is_block:
        out.append("}")


def normalize_code_body(raw_code: str, language: str = "python", skip_nested_defs: bool = False) -> str:
    """
    Returns the canonical, formatting-independent token form of a code block.
    Comments and docstrings are removed; block structure and all literal/operator
    tokens are preserved.
    """
    if not raw_code or not raw_code.strip():
        return ""

    code = raw_code.strip("\n")
    # Snippets extracted from an indented scope may start indented; dedent so the
    # parser sees a valid top-level statement. (Method bodies keep their relative indent.)
    if code[:1] in (" ", "\t"):
        code = textwrap.dedent(code)

    src = code.encode("utf-8")  # must outlive every node access below
    tree = _parser_for(language).parse(src)
    tokens: list[str] = []
    _canonical_tokens(tree.root_node, src, tokens, skip_nested_defs, depth=0)
    return " ".join(tokens)


def calculate_ast_body_hash(raw_code: str, language: str = "python", skip_nested_defs: bool = False) -> str:
    """
    Computes a deterministic SHA-256 hash of the canonical code body.
    Internal logic edits (operators, constants, control-flow structure) alter the hash,
    while comment, docstring, and formatting edits do not.
    """
    normalized = normalize_code_body(raw_code, language=language, skip_nested_defs=skip_nested_defs)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_hashes_for_nodes(nodes: list[SymbolNode]) -> dict[str, str]:
    """
    Computes a mapping of node_id -> sha256 logic fingerprint for all nodes.
    - functions/methods: full canonical body
    - classes: class-level body only (method bodies excluded, see module docstring)
    - files: full canonical content
    """
    hashes: dict[str, str] = {}
    for node in nodes:
        if not node.body_source:
            continue
        language = "javascript" if node.language != "python" else "python"
        if node.source_file.endswith((".ts", ".tsx")):
            language = "typescript"
        hashes[node.id] = calculate_ast_body_hash(
            node.body_source,
            language=language,
            skip_nested_defs=(node.node_type == "class"),
        )
    return hashes
