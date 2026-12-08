"""Resolve virtual addresses to exact source spans, without prompt formatting."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from io import StringIO
from itertools import accumulate
from pathlib import Path

from ases.index.codegraph import CodeGraph
from ases.repository import MAX_SOURCE_BYTES

from .address import Address
from .headings import Span, sections
from .settings import CONFIG_SUFFIXES, config_keys
from .sources import has_headings, read_source, source_path


def merge_spans(spans: Iterable[Span]) -> tuple[Span, ...]:
    result: list[Span] = []
    for start, stop in sorted(spans):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], stop))
        else:
            result.append((start, stop))
    return tuple(result)


def covers(loaded: tuple[Span, ...], needed: tuple[Span, ...]) -> bool:
    return bool(needed) and all(any(lo <= start and end <= hi for lo, hi in loaded) for start, end in needed)


@dataclass(frozen=True, slots=True)
class SourceFile:
    name: str
    text: str
    offsets: list[int]
    original: str
    crlfs: list[int]

    @classmethod
    def from_text(cls, name: str, original: str) -> SourceFile:
        text = original.replace("\r\n", "\n").replace("\r", "\n")
        lines = StringIO(text) if name.endswith(".java") else text.splitlines(keepends=True)
        offsets = list(accumulate(map(len, lines), initial=0))
        crlfs = [match.start() - i for i, match in enumerate(re.finditer("\r\n", original))]
        return cls(name, text, offsets, original, crlfs)

    def exact(self, spans: tuple[Span, ...]) -> str:
        return "".join(self.original[start + bisect_left(self.crlfs, start):
                                     end + bisect_left(self.crlfs, end)] for start, end in spans)

    def numbered(self, spans: tuple[Span, ...]) -> str:
        rows = []
        for start, end in spans:
            text = self.text[start:end]
            lines = StringIO(text) if self.name.endswith(".java") else text.splitlines()
            for i, line in enumerate(lines, bisect_right(self.offsets, start)):
                rows.append(f"{i:4d}| " + line.removesuffix("\n"))
        return "\n".join(rows)


@dataclass(frozen=True, slots=True)
class SourceSpan:
    file: SourceFile
    spans: tuple[Span, ...]


class SourceReader:
    """Reuse decoded files during a read, handoff or invalidation batch."""

    def __init__(self, root: Path, graph: CodeGraph | None, *, omit: tuple[Path, ...] = (),
                 large_python: bool = False, strict_lines: bool = False) -> None:
        self.root, self.graph, self.omit = root.resolve(), graph, omit
        self.large_python, self.strict_lines = large_python, strict_lines
        self.files: dict[str, SourceFile | None] = {}

    def path(self, address: Address) -> str:
        if address.kind != "symbol":
            return address.path
        symbol = self.graph.definition(address.symbol) if self.graph is not None else None
        return symbol.file if symbol is not None else ""

    def _file(self, name: str) -> SourceFile:
        if name not in self.files:
            try:
                path = source_path(self.root, name, omit=self.omit)
            except OSError:
                path = None
            unlimited = (self.graph is not None and name in self.graph.files
                         and (self.large_python or name.endswith(".java")))
            text = read_source(path, max_bytes=None if unlimited else MAX_SOURCE_BYTES,
                               normalize_newlines=False) if path is not None else None
            self.files[name] = SourceFile.from_text(name, text) if text is not None else None
        file = self.files[name]
        if file is None:
            raise ValueError(f"No readable source file: {name!r}.")
        return file

    def read(self, address: Address) -> SourceSpan:
        symbol = None
        if address.kind == "symbol":
            symbol = self.graph.definition(address.symbol) if self.graph is not None else None
            if symbol is None:
                raise ValueError(f"Unknown symbol {address.symbol!r}.")
        name = symbol.file if symbol is not None else address.path
        file = self._file(name)
        offsets, text = file.offsets, file.text
        spans = [(0, len(text))]
        if symbol is not None or address.kind == "lines":
            start, end = (symbol.lineno, symbol.end_lineno) if symbol else (address.start, address.end)
            if start >= len(offsets) and (text or symbol is None):
                raise ValueError(f"Line {start} is outside {name!r}.")
            if self.strict_lines and symbol is None and end >= len(offsets):
                raise ValueError(f"Line {end} is outside {name!r}.")
            spans = [(offsets[min(start - 1, len(offsets) - 1)], offsets[min(end, len(offsets) - 1)])]
        elif address.kind == "heading":
            headers = sections(text, rst=Path(name).suffix.lower() == ".rst") if has_headings(name) else []
            spans = [section.span for section in headers if section.path == address.parts]
        elif address.kind == "key":
            suffix = Path(name).suffix.lower()
            spans = config_keys(suffix, text).locate(address.parts) if suffix in CONFIG_SUFFIXES else []
        if not spans:
            raise ValueError(f"No source at {str(address)!r}.")
        return SourceSpan(file, tuple(spans))
