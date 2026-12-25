"""Plan contiguous, gap-free line fragments for oversized source files (docs/22 §2).

Fragments cover ``[1..N]`` without overlap so every line of a file larger than
``MAX_SOURCE_BYTES`` stays addressable. Python files fragment along top-level
definitions; everything else fragments into fixed line blocks.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BLOCK_LINES = 200
_PY_SUFFIXES = {".py", ".pyi"}


@dataclass(frozen=True, slots=True)
class Fragment:
    start: int  # 1-based, inclusive
    end: int  # 1-based, inclusive
    title: str


def _line_count(text: str) -> int:
    return max(1, len(text.splitlines()))


def _line_blocks(start: int, end: int, block_lines: int) -> list[Fragment]:
    blocks = []
    position = start
    while position <= end:
        stop = min(position + block_lines - 1, end)
        blocks.append(Fragment(position, stop, f"lines {position}-{stop}"))
        position = stop + 1
    return blocks


def _python_blocks(text: str, block_lines: int) -> list[Fragment] | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    line_count = _line_count(text)
    spans: list[tuple[int, int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            end = getattr(node, "end_lineno", None)
            if end is not None:
                spans.append((max(1, node.lineno), min(line_count, end),
                              f"{type(node).__name__} {node.name}"))
    if not spans:
        return None
    spans.sort()
    blocks: list[Fragment] = []
    cursor = 1
    for start, end, title in spans:
        if end < cursor:
            continue
        start = max(start, cursor)
        if start > cursor:
            blocks.extend(_line_blocks(cursor, start - 1, block_lines))
        blocks.append(Fragment(start, end, title))
        cursor = end + 1
    if cursor <= line_count:
        blocks.extend(_line_blocks(cursor, line_count, block_lines))
    return blocks


def plan(path: str, text: str, *, block_lines: int = DEFAULT_BLOCK_LINES) -> list[Fragment]:
    """Return contiguous, non-overlapping fragments covering every line of ``text``."""
    if block_lines < 1:
        raise ValueError("block_lines must be positive")
    line_count = _line_count(text)
    if Path(path).suffix.lower() in _PY_SUFFIXES:
        blocks = _python_blocks(text, block_lines)
        if blocks is not None:
            return blocks
    return _line_blocks(1, line_count, block_lines)
