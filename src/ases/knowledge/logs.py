"""Index log templates and read original log lines with bounded memory."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .headings import Span

_CHUNK = 16_384
_SAMPLE = 1024
_TEMPLATES = 32
_LEVEL = re.compile(r"\b(?:TRACE|DEBUG|INFO|NOTICE|WARN(?:ING)?|ERR(?:OR)?|CRITICAL|FATAL)\b", re.I)
_IDS = re.compile(
    r"""(\b(?:id|uuid|[\w.-]+[-_]id|requestId|traceId|spanId)\b["']?(?:\s*[:=]\s*|\s+)["']?)[\w.-]+""", re.I
)
_VARIABLE = re.compile(
    r"(?P<time>\b\d{4}[-/]\d\d[-/]\d\d(?:[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z| ?[+-]\d\d:?\d\d)?)?"
    r"|\b[A-Z][a-z]{2} +\d{1,2} \d{2}:\d{2}:\d{2}|\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)"
    r"|(?P<id>\b(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|0x[0-9a-f]+"
    r"|(?:\d{1,3}\.){3}\d{1,3}|(?=[0-9a-f]{12,}\b)(?=[0-9a-f]*\d)[0-9a-f]+)\b)"
    r"|(?P<n>(?<!\w)[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)",
    re.I,
)


def is_log(path: str | Path) -> bool:
    path = Path(path)
    suffix = path.suffix.lower()
    return suffix == ".log" or suffix == ".txt" and any(part.lower() == "logs" for part in path.parts[:-1])


@dataclass(frozen=True, slots=True)
class LogChunk:
    line: int
    start: int
    text: str
    first: bool
    last: bool


def _chunks(path: Path) -> Iterator[LogChunk]:
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            line, offset, first = 1, 0, True
            pending = ""
            while part := (pending if pending.endswith(("\r", "\n")) else
                           pending + stream.readline(_CHUNK - len(pending))):
                pending = ""
                if len(part) == _CHUNK and part.endswith("\r"):
                    pending = stream.read(1)
                    if pending == "\n":
                        part, pending = part + pending, ""
                last = len(part) < _CHUNK or part.endswith(("\n", "\r"))
                if "\0" in part:
                    raise ValueError(f"Log is not text: {path.name!r}.")
                yield LogChunk(line, offset, part, first, last)
                first = last
                line += last
                offset += len(part)
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"No readable source file: {path.name!r}.") from exc


@dataclass(frozen=True, slots=True)
class LogRange:
    name: str
    path: Path
    first: int
    last: int | None
    strict: bool

    def chunks(self) -> Iterator[LogChunk]:
        last_line = 0
        for chunk in _chunks(self.path):
            last_line = chunk.line
            if last_line < self.first:
                continue
            if self.last is not None and last_line > self.last:
                return
            yield chunk
            if last_line == self.last and chunk.last:
                return
        if last_line < self.first and self.last is not None:
            raise ValueError(f"Line {self.first} is outside {self.name!r}.")
        if self.strict and self.last is not None and last_line < self.last:
            raise ValueError(f"Line {self.last} is outside {self.name!r}.")

    def snapshot(self) -> tuple[tuple[Span, ...], str]:
        digest = hashlib.sha256()
        start, end = None, 0
        for chunk in self.chunks():
            if start is None:
                start = chunk.start
            end = chunk.start + len(chunk.text)
            digest.update(chunk.text.encode("utf-8"))
        return ((start or 0, end),), digest.hexdigest()


@dataclass(slots=True)
class _Template:
    text: str
    count: int = 0
    first: int = 0
    last: int = 0
    levels: set[str] = field(default_factory=set)

    def add(self, line: int, level: str) -> None:
        self.first = self.first or line
        self.last = line
        self.count += 1
        if level:
            self.levels.add(level)

    def render(self, n: int) -> str:
        levels = ", ".join(sorted(self.levels)) or "unspecified"
        return (f"template/{n}: {self.count} lines, first L{self.first}, last L{self.last}, "
                f"levels {levels} | {self.text}\n")


@dataclass(frozen=True, slots=True)
class LogSummary:
    text: str
    templates: int
    raw_hash: str


def _normalize(sample: str) -> tuple[str, str]:
    match = _LEVEL.search(sample, 0, 100)
    level = ""
    if match:
        level = match[0].upper()
        level = {"WARNING": "WARN", "ERR": "ERROR"}.get(level, level)
        sample = sample[:match.start()] + "<level>" + sample[match.end():]
    sample = _IDS.sub(r"\g<1><id>", sample)
    sample = _VARIABLE.sub(lambda m: f"<{m.lastgroup}>", sample)
    template = " ".join(sample.split())
    return (template[:157] + "…" if len(template) > 157 else template or "(blank line)"), level


@lru_cache(maxsize=32)
def _summary(path: Path, stamp: tuple[int, ...]) -> LogSummary:
    digest = hashlib.sha256()
    templates: dict[str, _Template] = {}
    extra = _Template("Additional log patterns")
    normalize = lru_cache(maxsize=1024)(_normalize)
    last_line = 0
    for chunk in _chunks(path):
        digest.update(chunk.text.encode("utf-8"))
        if chunk.first:
            template, level = normalize(chunk.text[:_SAMPLE])
            current = templates.get(template)
            if current is None:
                current = extra
                if len(templates) < _TEMPLATES:
                    current = templates[template] = _Template(template)
            current.add(chunk.line, level)
            last_line = chunk.line
    rows = list(templates.values())
    if extra.count:
        rows.append(extra)
    text = f"Log summary: {last_line} lines, {len(templates)} templates shown\n"
    text += "".join(row.render(n) for n, row in enumerate(rows, 1))
    return LogSummary(text, len(rows), digest.hexdigest())


def summarize_log(path: Path) -> LogSummary:
    try:
        info = path.stat()
    except OSError as exc:
        raise ValueError(f"No readable source file: {path.name!r}.") from exc
    return _summary(path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
