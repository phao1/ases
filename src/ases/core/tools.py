"""Deterministic source inspection and visible test execution."""

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from ases import tokens
from ases.index.codegraph import CodeGraph


def read_symbol(graph: CodeGraph, sym_id: str, max_tokens: int = 1500) -> str:
    sym = graph.symbols.get(sym_id)
    if sym is None:
        suggestions = ", ".join(graph.resolve(sym_id)[:10])
        return tokens.truncate_to(f"Unknown symbol {sym_id!r}. Suggestions: {suggestions}", max_tokens)
    parts = [f"# {sym.id}  ({sym.file}:{sym.lineno}-{sym.end_lineno})", graph.source(sym.id)]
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


def run_tests(workdir: Path, args: tuple[str, ...] = ("tests",), timeout: int = 180) -> TestRun:
    # Isolate bytecode so same-length edits made within one second are visible.
    with TemporaryDirectory() as cache:
        env = {"PATH": os.defpath, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
               "PYTHONPYCACHEPREFIX": cache, "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p",
                                   "no:cacheprovider", *args], cwd=workdir, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace", timeout=timeout)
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
