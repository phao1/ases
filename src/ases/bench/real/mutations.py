"""Enumerate single-token mutations at named Python function definitions."""

from __future__ import annotations

import ast
import io
import tokenize
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import accumulate, pairwise
from pathlib import Path

from ases.index.codegraph import Function, scope_nodes

from .._patches import Patch

_COMPARE = {
    ast.Lt: ("<", "<="), ast.LtE: ("<=", "<"), ast.Gt: (">", ">="), ast.GtE: (">=", ">"),
    ast.Eq: ("==", "!="), ast.NotEq: ("!=", "=="),
}
_SMALL_INT = 10


@dataclass(frozen=True)
class Mutation:
    module: str
    function: str
    operator: str
    patch: Patch
    line: int

    def metadata(self) -> dict:
        return {"operator": self.operator, "function": self.function,
                "file": self.patch["file"], "line": self.line}


@dataclass(frozen=True)
class _Edit:
    token: tokenize.TokenInfo
    replacement: str
    operator: str


def _functions(body: list[ast.stmt], parent: str) -> Iterator[tuple[str, Function]]:
    for node in scope_nodes(body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = f"{parent}.{node.name}"
            if not isinstance(node, ast.ClassDef):
                yield name, node
            yield from _functions(node.body, name)


def _index_operands(node: ast.expr) -> Iterator[ast.expr]:
    if isinstance(node, ast.Slice):
        yield from (bound for bound in (node.lower, node.upper, node.step) if bound is not None)
    elif isinstance(node, ast.Tuple):
        for item in node.elts:
            yield from _index_operands(item)
    else:
        yield node


class _Source:
    def __init__(self, source: str) -> None:
        self.text = source
        self.lines = source.split("\n")
        self.offsets = list(accumulate((len(line) + 1 for line in self.lines), initial=0))
        self.tokens = [token for token in tokenize.generate_tokens(io.StringIO(source).readline)
                       if token.type in (tokenize.NAME, tokenize.NUMBER, tokenize.OP)]
        self.starts = [token.start for token in self.tokens]

    def position(self, node: ast.expr, *, end: bool = False) -> tuple[int, int]:
        line, col = (node.end_lineno, node.end_col_offset) if end else (node.lineno, node.col_offset)
        assert line is not None and col is not None
        # AST columns count UTF-8 bytes, whereas tokenize columns count characters.
        return line, len(self.lines[line - 1].encode("utf-8")[:col].decode("utf-8"))

    def token_at(self, node: ast.expr) -> tokenize.TokenInfo:
        return self.tokens[bisect_left(self.starts, self.position(node))]

    def between(self, left: ast.expr, right: ast.expr, old: str, new: str,
                operator: str) -> Iterator[_Edit]:
        lo = bisect_left(self.starts, self.position(left, end=True))
        hi = bisect_left(self.starts, self.position(right))
        for token in self.tokens[lo:hi]:
            if token.string == old:
                yield _Edit(token, new, operator)
                break

    def boolean(self, value: ast.expr | None) -> Iterator[_Edit]:
        if isinstance(value, ast.Constant) and type(value.value) is bool:
            yield _Edit(self.token_at(value), str(not value.value), "flip_boolean")

    def integer(self, node: ast.expr) -> Iterator[_Edit]:
        negative = isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
        value = node.operand if negative else node
        if isinstance(value, ast.Constant) and type(value.value) is int and value.value <= _SMALL_INT:
            token = self.token_at(value)
            for delta, operator in ((-1, "decrement_integer"), (1, "increment_integer")):
                replacement = value.value + (-delta if negative else delta)
                if not negative or replacement >= 0:
                    yield _Edit(token, str(replacement), operator)

    def edits(self, func: Function) -> Iterator[_Edit]:
        for value in (*func.args.defaults, *func.args.kw_defaults):
            yield from self.boolean(value)
        for node in scope_nodes(func.body):
            if isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                for op, (left, right) in zip(node.ops, pairwise(operands)):
                    if flip := _COMPARE.get(type(op)):
                        yield from self.between(left, right, *flip, "flip_comparison")
                for value in operands:
                    yield from self.integer(value)
            elif isinstance(node, ast.BoolOp):
                old, new = ("and", "or") if isinstance(node.op, ast.And) else ("or", "and")
                for left, right in pairwise(node.values):
                    yield from self.between(left, right, old, new, "flip_boolean_operator")
            elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                yield _Edit(self.token_at(node), "", "remove_not")
            elif isinstance(node, ast.Subscript):
                for value in _index_operands(node.slice):
                    yield from self.integer(value)
            elif isinstance(node, ast.Return):
                yield from self.boolean(node.value)
            elif (isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub))
                  and isinstance(node.right, ast.Constant) and type(node.right.value) is int
                  and node.right.value == 1):
                old, new = ("+", "-") if isinstance(node.op, ast.Add) else ("-", "+")
                yield from self.between(node.left, node.right, old, new, "flip_unit_step")

    def patch(self, edit: _Edit, file: str, func: Function) -> Patch | None:
        (line, col), (end_line, end_col) = edit.token.start, edit.token.end
        if line != end_line or not (func.lineno <= line <= (func.end_lineno or func.lineno)):
            return None
        if edit.operator == "remove_not":
            # Remove the separator following the unary operator on the same source line.
            tail = self.lines[line - 1][end_col:]
            end_col += len(tail) - len(tail.lstrip(" \t"))
        start = self.offsets[line - 1] + col
        end = self.offsets[line - 1] + end_col
        first = last = line
        while True:
            lo, hi = self.offsets[first - 1], self.offsets[last]
            old = self.text[lo:hi]
            new = self.text[lo:start] + edit.replacement + self.text[end:hi]
            # The inverse replacement must also have a unique match.
            if old != new and new and self.text.count(old) == 1:
                if (self.text[:lo] + new + self.text[hi:]).count(new) == 1:
                    return {"file": file, "old": old, "new": new}
            widened = max(func.lineno, first - 1), min(func.end_lineno or last, last + 1)
            if widened == (first, last):
                return None
            first, last = widened


def candidates(root: Path, package: str) -> list[Mutation]:
    mutations = []
    for path in sorted((root / package).rglob("*.py")):
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts or not path.is_file() or path.is_symlink():
            continue
        parts = rel.with_suffix("").parts
        module = ".".join(parts[:-1] if path.name == "__init__.py" else parts)
        source = _Source(path.read_text(encoding="utf-8"))
        tree = ast.parse(source.text, filename=rel.as_posix())
        for qualified, func in _functions(tree.body, module):
            for edit in source.edits(func):
                if patch := source.patch(edit, rel.as_posix(), func):
                    mutations.append(Mutation(module, qualified, edit.operator, patch, edit.token.start[0]))
    return mutations
