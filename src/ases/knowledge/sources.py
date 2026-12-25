"""Adapters from repository source text to addressable units."""

from __future__ import annotations

import hashlib
import io
import subprocess
import tokenize
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ases import platform, tokens
from ases.index.codegraph import CodeGraph, Symbol
from ases.java_source import JavaPaths, decode_java, is_java_config, normalize_newlines as normalize_line_endings
from ases.paths import repo_relative
from ases.repository import MAX_SOURCE_BYTES, excluded, is_source, repo_files

from .address import Address
from .fragments import plan
from .headings import Section, sections
from .logs import is_log
from .references import References
from .settings import Config, config_keys

DOC_SUFFIXES = {".md", ".mdx", ".markdown", ".rst", ".txt"}
_EXTRA_SUFFIXES = {".markdown", ".log"}


@dataclass(frozen=True, slots=True)
class Unit:
    address: str
    kind: str
    title: str
    tokens: int
    refs: list[str]
    source_hash: str = ""


class Source(Protocol):
    def units(self, path: str, text: str) -> list[Unit]: ...


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def has_headings(path: str) -> bool:
    file = Path(path)
    return file.suffix.lower() in DOC_SUFFIXES or file.name.lower() == "readme"


def source_path(root: Path, relative: str, *, omit: tuple[Path, ...] = ()) -> Path | None:
    file = repo_relative(relative)
    if (file is None or any(part == ".ases" or excluded(part) or platform.WINDOWS and part.casefold() == ".ases"
                            for part in file.parts)
            or not (is_source(file) or file.suffix.lower() in _EXTRA_SUFFIXES)):
        return None
    path = root / file
    if (any(path.is_relative_to(folder) for folder in omit) or path.is_symlink()
            or not path.is_file()):
        return None
    try:
        return path if path.resolve() == path else None
    except (OSError, RuntimeError):
        return None


def _git_ignored(root: Path, candidates: list[Path]) -> set[str]:
    """Paths that git would ignore. Knowledge indexing follows .gitignore when the root is a work tree."""
    if not (root / ".git").exists() or not candidates:
        return set()
    try:
        result = platform.run_git("-C", str(root), "check-ignore", "-z", "--stdin",
                                  input=b"\0".join(path.as_posix().encode("utf-8") for path in candidates),
                                  capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if result.returncode not in (0, 1):
        return set()
    return {item.decode("utf-8", errors="surrogateescape") for item in result.stdout.split(b"\0") if item}


def source_paths(root: Path, *, omit: tuple[Path, ...] = (), include_tests: bool = False,
                 include_oversized: bool = False) -> Iterator[Path]:
    relatives = list(repo_files(root, omit=(root / ".ases", *omit)))
    ignored = _git_ignored(root, relatives)
    java = JavaPaths(root)
    java_repo = any(path.suffix == ".java" and java.allowed(path, include_tests=True)
                    and path.as_posix() not in ignored and not (root / path).is_symlink() for path in relatives)
    for relative in relatives:
        if relative.as_posix() in ignored or (java_repo and is_java_config(relative)):
            continue
        java_file = relative.suffix == ".java"
        if java_file and not java.allowed(relative, include_tests=include_tests):
            continue
        path = source_path(root, relative.as_posix(), omit=omit)
        if path is not None and (java_file or is_log(relative) or include_oversized
                                 or path.stat().st_size <= MAX_SOURCE_BYTES):
            yield path


def read_source(path: Path, *, max_bytes: int | None = MAX_SOURCE_BYTES,
                normalize_newlines: bool = True) -> str | None:
    try:
        with path.open("rb") as file:
            data = file.read() if max_bytes is None else file.read(max_bytes + 1)
        if (max_bytes is not None and len(data) > max_bytes) or b"\0" in data:
            return None
        if path.suffix == ".java":
            text, _ = decode_java(data)
        else:
            encoding = "utf-8-sig"
            if path.suffix == ".py":
                try:
                    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
                except SyntaxError:
                    pass
            text = data.decode(encoding)
        return normalize_line_endings(text) if normalize_newlines else text
    except (OSError, UnicodeError):
        return None


def read_index_source(path: Path, *, allow_oversized: bool = False) -> str | None:
    limit = None if path.suffix == ".java" or allow_oversized else MAX_SOURCE_BYTES
    return read_source(path, max_bytes=limit)


def fragment_units(path: str, text: str, references: References) -> list[Unit]:
    """Address an oversized file by contiguous line fragments (docs/22 §2)."""
    lines = text.splitlines(keepends=True)
    units = []
    for fragment in plan(path, text):
        source = "".join(lines[fragment.start - 1:fragment.end])
        address = str(Address("lines", path, start=fragment.start, end=fragment.end))
        units.append(Unit(address, "fragment", fragment.title, tokens.estimate(source),
                          references.find(path, source), content_hash(source)))
    return units


class CodeSource:
    def __init__(self, graph: CodeGraph) -> None:
        self.graph = graph
        self.by_file: dict[str, list[Symbol]] = defaultdict(list)
        for symbol in graph.symbols.values():
            self.by_file[symbol.file].append(symbol)

    def units(self, path: str, text: str, structured_refs: list[str] | None = None) -> list[Unit]:
        units = []
        lines = io.StringIO(text).readlines() if path.endswith(".java") else text.splitlines(keepends=True)
        for symbol in self.by_file.get(path, ()):
            refs = self.graph.calls.get(symbol.id, set()) | self.graph.imports.get(symbol.id, set())
            refs.update(self.graph.const_reads.get(symbol.id, ()))
            addresses = [str(Address("symbol", symbol=ref)) for ref in sorted(refs)]
            if not units and structured_refs:
                addresses.extend(structured_refs)
            units.append(Unit(str(Address("symbol", symbol=symbol.id)), symbol.kind, symbol.signature,
                              symbol.tokens, addresses,
                              content_hash("".join(lines[symbol.lineno - 1:symbol.end_lineno]))))
        return units


@dataclass
class TextSource:
    references: References

    def units(self, path: str, text: str) -> list[Unit]:
        return [Unit(str(Address("file", path)), "file", Path(path).name,
                     tokens.estimate(text), self.references.find(path, text), content_hash(text))]


@dataclass
class DocumentSource:
    references: References
    headings: list[Section] | None = None

    def units(self, path: str, text: str) -> list[Unit]:
        headings = self.headings if self.headings is not None else sections(text, rst=Path(path).suffix.lower() == ".rst")
        if not headings:
            return TextSource(self.references).units(path, text)
        units = []
        if preamble := text[:headings[0].span[0]]:
            if preamble.strip():
                address = Address("lines", path, start=1, end=len(preamble.splitlines()))
                units.append(Unit(str(address), "section", "Preamble", tokens.estimate(preamble),
                                  self.references.find(path, preamble), content_hash(preamble)))
        for section in headings:
            start, end = section.span
            address = Address("heading", path, section.path)
            source = text[start:end]
            units.append(Unit(str(address), "section", section.title, tokens.estimate(source),
                              self.references.find(path, source), content_hash(source)))
        return units


@dataclass
class ConfigSource:
    references: References
    config: Config | None = None

    def units(self, path: str, text: str) -> list[Unit]:
        config = self.config if self.config is not None else config_keys(Path(path).suffix.lower(), text)
        units = []
        top = ((spans, key) for key, spans in config.locations.items() if len(key) == 1)
        for spans, key in sorted(top):
            source = "\n".join(text[start:end] for start, end in spans)
            units.append(Unit(str(Address("key", path, key)), "key", key[0], tokens.estimate(source),
                              self.references.find(path, source), content_hash(source)))
        return units or TextSource(self.references).units(path, text)
