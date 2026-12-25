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
from .definitions import Declaration
from .headings import Span, sections
from .interfaces import interface_declarations
from .logs import LogRange, is_log, summarize_log
from .settings import CONFIG_SUFFIXES, config_keys
from .sources import has_headings, read_source, source_path
from .sql import sql_declarations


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
    virtual: str = ""

    @classmethod
    def from_text(cls, name: str, original: str, *, virtual: str = "") -> SourceFile:
        text = original.replace("\r\n", "\n").replace("\r", "\n")
        lines = StringIO(text) if name.endswith(".java") else text.splitlines(keepends=True)
        offsets = list(accumulate(map(len, lines), initial=0))
        crlfs = [match.start() - i for i, match in enumerate(re.finditer("\r\n", original))]
        return cls(name, text, offsets, original, crlfs, virtual)

    @property
    def coverage_key(self) -> str:
        return self.virtual or self.name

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


ReadableSource = SourceSpan | LogRange


class SourceReader:
    """Reuse decoded files during a read, handoff or invalidation batch."""

    def __init__(self, root: Path, graph: CodeGraph | None, *, omit: tuple[Path, ...] = (),
                 large_python: bool = False, strict_lines: bool = False, extended: bool = True) -> None:
        self.root, self.graph, self.omit = root.resolve(), graph, omit
        self.large_python, self.strict_lines = large_python, strict_lines
        self.extended = extended
        self.files: dict[str, SourceFile | None] = {}
        self.declarations: dict[tuple[str, str], dict[tuple[str, ...], Declaration]] = {}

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
            oversized = False
            if path is not None and path.suffix != ".java":
                try:
                    oversized = path.stat().st_size > MAX_SOURCE_BYTES
                except OSError:
                    oversized = False
            text = read_source(path, max_bytes=None if (unlimited or oversized) else MAX_SOURCE_BYTES,
                               normalize_newlines=False) if path is not None else None
            self.files[name] = SourceFile.from_text(name, text) if text is not None else None
        file = self.files[name]
        if file is None:
            raise ValueError(f"No readable source file: {name!r}.")
        return file

    def coverage_key(self, address: Address) -> str:
        if address.kind == "log" and address.parts:
            return str(Address("log", address.path, ("summary",)))
        return self.path(address)

    def covered(self, address: Address, loaded: tuple[Span, ...]) -> bool:
        if not loaded:
            return False
        try:
            source = self.read(address)
            if isinstance(source, LogRange):
                return all(covers(loaded, ((chunk.start, chunk.start + len(chunk.text)),))
                           for chunk in source.chunks())
            return covers(loaded, source.spans)
        except ValueError:
            return False

    def _log(self, address: Address) -> ReadableSource:
        name = address.path
        try:
            path = source_path(self.root, name, omit=self.omit)
        except OSError:
            path = None
        if path is None:
            raise ValueError(f"No readable source file: {name!r}.")
        if address.kind == "file" or address.kind in {"log", "lines"} and address.start:
            return LogRange(name, path, address.start or 1, address.end or None, self.strict_lines)
        if address.kind != "log":
            raise ValueError(f"No source at {str(address)!r}.")
        if name not in self.files:
            summary = summarize_log(path)
            self.files[name] = SourceFile.from_text(name, summary.text, virtual=self.coverage_key(address))
        file = self.files[name]
        assert file is not None
        if address.parts == ("summary",):
            return SourceSpan(file, ((0, len(file.text)),))
        template = int(address.parts[1])
        if template + 1 >= len(file.offsets):
            raise ValueError(f"No source at {str(address)!r}.")
        return SourceSpan(file, ((file.offsets[template], file.offsets[template + 1]),))

    def read(self, address: Address) -> ReadableSource:
        if not self.extended and address.kind in {"api", "table", "log"}:
            raise ValueError(f"No source at {str(address)!r}.")
        symbol = None
        if address.kind == "symbol":
            symbol = self.graph.definition(address.symbol) if self.graph is not None else None
            if symbol is None:
                raise ValueError(f"Unknown symbol {address.symbol!r}.")
        name = symbol.file if symbol is not None else address.path
        if self.extended and is_log(name):
            return self._log(address)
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
        elif address.kind in {"api", "table"}:
            cache = (name, address.kind)
            if cache not in self.declarations:
                if address.kind == "api":
                    declarations = interface_declarations(name, text) or []
                else:
                    declarations = sql_declarations(text) if Path(name).suffix.lower() == ".sql" else []
                self.declarations[cache] = {entry.parts: entry for entry in declarations}
            entry = self.declarations[cache].get(address.parts)
            spans = list(entry.spans) if entry is not None else []
        elif address.kind == "log":
            spans = []
        if not spans:
            raise ValueError(f"No source at {str(address)!r}.")
        return SourceSpan(file, tuple(spans))
