"""Read numbered source by address with a bounded, resumable result."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from itertools import accumulate
from math import ceil
from pathlib import Path

from ases import tokens
from ases.index import codegraph

from .address import Address
from .headings import Span, sections
from .settings import CONFIG_SUFFIXES, config_keys
from .sources import has_headings, read_source, source_path, source_paths


def _rows(text: str, offsets: list[int], spans: list[Span], budget: int) -> Iterator[str]:
    width = max(1, ceil(budget * max(tokens.CHARS_PER_TOKEN, 1.2)))
    for start, end in spans:
        line = bisect_right(offsets, start)
        while start < end:
            stop = min(offsets[line], end)
            content = text[start:stop].removesuffix("\n")
            prefix = f"{line}| "
            room = budget - tokens.estimate(prefix + "\n")
            if room < 1 and content:
                yield tokens.truncate_to(prefix, budget, marker="")
            elif content:
                # Cap the text offered to the estimator even when a physical line is huge.
                i = 0
                while i < len(content):
                    chunk = tokens.truncate_to(content[i:i + width], room, marker="")
                    yield prefix + chunk + "\n"
                    i += len(chunk)
            else:
                yield prefix + "\n"
            start = stop
            line += 1


def _page(text: str, offsets: list[int], spans: list[Span], header: str, page: int, limit: int) -> str:
    hint = f"\nNext page: read with page={page + 1} and the same address."
    reserve = tokens.estimate(f"\nNext page: read with page={len(text) + 1} and the same address.")
    if tokens.estimate(header) + reserve + 12 > limit:
        header = ""
    budget = limit - tokens.estimate(header) - reserve
    if budget < 4:
        return tokens.truncate_to("Read budget too small for numbered pagination.", limit, marker="")
    lines: list[str] = []
    used = 0
    current = 1
    for row in _rows(text, offsets, spans, budget):
        cost = tokens.estimate(row)
        if used + cost > budget and lines:
            if current == page:
                return header + "".join(lines).rstrip("\n") + hint
            current += 1
            lines.clear()
            used = 0
        lines.append(row)
        used += cost
    if current != page:
        return tokens.truncate_to(f"No page {page}. Last page: {current}.", limit, marker="")
    return header + ("".join(lines).removesuffix("\n") if lines else "(empty file)")


def resolve(workdir: Path, address: Address | str, *, max_tokens: int = 1500, page: int = 1,
            graph: codegraph.CodeGraph | None = None, omit: tuple[Path, ...] = ()) -> str:
    """Return original source from the selected UTF-8 or Python text file."""
    def error(message: str) -> str:
        return tokens.truncate_to(message, max_tokens, marker="")

    if type(page) is not int or page < 1:
        return error("Page must be a positive integer.")
    try:
        address = address if isinstance(address, Address) else Address.parse(address)
    except ValueError as exc:
        return error(f"Invalid address: {exc}")
    root = workdir.resolve()
    name = address.path
    symbol = None
    if address.kind == "symbol":
        if graph is None:
            paths = [path for path in source_paths(root, omit=omit) if path.suffix == ".py"]

            def sources() -> Iterator[tuple[Path, str]]:
                for path in paths:
                    if (text := read_source(path)) is not None:
                        yield path.relative_to(root), text

            graph = codegraph.build_sources(root, sources, package_root=root / "__init__.py" in paths)
        symbol = graph.definition(address.symbol)
        if symbol is None:
            return error(f"Unknown symbol {address.symbol!r}.")
        name = symbol.file
    path = source_path(root, name, omit=omit)
    if path is None or (text := read_source(path)) is None:
        return error(f"No readable source file: {name!r}.")

    offsets = list(accumulate(map(len, text.splitlines(keepends=True)), initial=0))
    spans = [(0, len(text))]
    if symbol is not None or address.kind == "lines":
        start, end = (symbol.lineno, symbol.end_lineno) if symbol else (address.start, address.end)
        if start >= len(offsets) and (text or symbol is None):
            return error(f"Line {start} is outside {name!r}.")
        spans = [(offsets[min(start - 1, len(offsets) - 1)], offsets[min(end, len(offsets) - 1)])]
    elif address.kind == "heading":
        headers = sections(text, rst=path.suffix.lower() == ".rst") if has_headings(name) else []
        spans = [section.span for section in headers if section.path == address.parts]
    elif address.kind == "key":
        suffix = path.suffix.lower()
        spans = config_keys(suffix, text).locate(address.parts) if suffix in CONFIG_SUFFIXES else []
    if not spans:
        return error(f"No source at {str(address)!r}.")
    location = f" ({name})" if symbol is not None else ""
    return _page(text, offsets, spans, f"# {address}{location}\n", page, max_tokens)
