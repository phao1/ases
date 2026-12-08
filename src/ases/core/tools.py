"""Deterministic source inspection and visible test execution."""

import ast
import operator
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from ases import tokens
from ases.agents.isolation import Isolation, test_launch
from ases.index.codegraph import CodeGraph, Symbol


def symbol_header(sym: Symbol) -> str:
    return f"# {sym.id}  ({sym.file}:{sym.lineno}-{sym.end_lineno})"


def read_symbol(graph: CodeGraph, sym_id: str, max_tokens: int = 1500, *, source: str | None = None) -> str:
    sym = graph.symbols.get(sym_id)
    if sym is None:
        suggestions = ", ".join(graph.resolve(sym_id)[:10])
        return tokens.truncate_to(f"Unknown symbol {sym_id!r}. Suggestions: {suggestions}", max_tokens)
    parts = [symbol_header(sym), graph.source(sym.id) if source is None else source]
    parts.append("Constants used:")
    for const in graph.consts_used(sym.id):
        parts.append(f"{const.id.split('.')[-1]} = {const.value}   [{const.id} @ {const.file}:{const.lineno}]")
    parts.append("Calls:")
    for name in graph.callees(sym.id):
        target = graph.symbols[name]
        parts.append(f"{name} @ {target.file}:{target.lineno} — {target.signature}")
    return tokens.truncate_to("\n".join(parts), max_tokens)


def grep(root: Path, pattern: str, max_hits: int = 30, glob: str = "*.py") -> str:
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"Invalid regular expression: {exc}"
    hits = []
    total = 0
    for path in sorted(root.rglob(glob)):
        rel = path.relative_to(root)
        if any(part.startswith(".") for part in rel.parts) or path.is_symlink() or not path.is_file():
            continue
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if regex.search(line):
                total += 1
                if len(hits) < max_hits:
                    hits.append(f"{rel}:{number}: {line.strip()[:160]}")
    if total > len(hits):
        hits.append(f"({total - len(hits)} more hits)")
    return "\n".join(hits)


@dataclass
class TestRun:
    ok: bool
    summary: str
    raw_tail: str


def run_tests(workdir: Path, args: tuple[str, ...] = ("tests",), timeout: int = 180, *,
              isolation: Isolation | None = None) -> TestRun:
    # Isolate bytecode so same-length edits made within one second are visible.
    with TemporaryDirectory() as cache:
        env = {"PATH": os.defpath, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
               "PYTHONPYCACHEPREFIX": cache, "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            command = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *args]
            with test_launch(command, workdir, env, isolation) as (argv, child_env):
                proc = subprocess.run(argv, cwd=workdir, env=child_env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, errors="replace", timeout=timeout)
            output = proc.stdout
            ok = proc.returncode == 0
        except subprocess.TimeoutExpired as exc:
            output = (exc.stdout or b"").decode(errors="replace") + f"\npytest timed out after {timeout}s"
            ok = False
    tail = output[-8000:].strip()
    # Keep the end: pytest prints the exception, location and failed node id last.
    summary = tokens.truncate_to(tail[::-1], 1500, marker="")[::-1]
    return TestRun(ok, summary, tail)


def list_files(graph: CodeGraph) -> str:
    return "\n".join(f"{path} ({size} tokens)" for path, size in sorted(graph.files.items()))


_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"max": max, "min": min, "abs": abs}


def calc(expr: str) -> str:
    """Exact integer arithmetic with Python semantics (`//` floors), for the model's working.

    Supports + - * // % unary minus, parentheses and max/min/abs. No names, no floats.
    """
    def ev(node: ast.AST) -> int:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            right = ev(node.right)
            if isinstance(node.op, (ast.FloorDiv, ast.Mod)) and right == 0:
                raise ValueError("division by zero")
            return _BINOPS[type(node.op)](ev(node.left), right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return _UNARY[type(node.op)](ev(node.operand))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _FUNCS and not node.keywords and node.args):
            return _FUNCS[node.func.id](*(ev(a) for a in node.args))
        raise ValueError(f"unsupported element {ast.dump(node)[:60]}")

    text = str(expr).strip()
    if len(text) > 500:
        return "calc error: expression too long"
    try:
        value = ev(ast.parse(text, mode="eval"))
    except (SyntaxError, ValueError, TypeError, RecursionError) as exc:
        return f"calc error: {exc}"
    if abs(value) > 10 ** 30:
        return "calc error: result too large"
    return f"{text} = {value}"
