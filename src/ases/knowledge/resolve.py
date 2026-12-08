"""Read numbered source by address with a bounded, resumable result."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from math import ceil
from pathlib import Path

from ases import tokens
from ases.index import codegraph

from .address import Address
from .headings import Span
from .sources import read_index_source, source_paths
from .spans import SourceFile, SourceReader, SourceSpan


@dataclass(frozen=True, slots=True)
class SourcePage:
    text: str
    # End of each displayed row in the prompt text, and its original source offsets.
    rows: tuple[tuple[int, Span], ...] = ()


def numbered_rows(source: SourceSpan, budget: int) -> Iterator[tuple[str, Span | None]]:
    """Yield numbered source rows, splitting a long physical line at the given budget."""
    text, offsets, spans = source.file.text, source.file.offsets, source.spans
    width = max(1, ceil(budget * max(tokens.CHARS_PER_TOKEN, 1.2)))
    for start, end in spans:
        line = bisect_right(offsets, start)
        while start < end:
            stop = min(offsets[line], end)
            content = text[start:stop].removesuffix("\n")
            prefix = f"{line}| "
            room = budget - tokens.estimate(prefix + "\n")
            if room < 1 and content:
                yield tokens.truncate_to(prefix, budget, marker=""), None
            elif content:
                # Cap the text offered to the estimator even when a physical line is huge.
                i = 0
                while i < len(content):
                    chunk = tokens.truncate_to(content[i:i + width], room, marker="")
                    last = i + len(chunk)
                    yield prefix + chunk + "\n", (start + i, stop if last == len(content) else start + last)
                    i += len(chunk)
            else:
                yield prefix + "\n", (start, stop)
            start = stop
            line += 1


def page_source(source: SourceSpan, header: str, page: int, limit: int) -> SourcePage:
    text, spans = source.file.text, source.spans
    hint = f"\nNext page: read with page={page + 1} and the same address."
    reserve = tokens.estimate(f"\nNext page: read with page={len(text) + 1} and the same address.")
    if tokens.estimate(header) + reserve + 12 > limit:
        header = ""
    budget = limit - tokens.estimate(header) - reserve
    if budget < 4:
        return SourcePage(tokens.truncate_to("Read budget too small for numbered pagination.", limit, marker=""))
    lines: list[tuple[str, Span | None]] = []

    def rendered(*, more: bool = False) -> SourcePage:
        body = "".join(line for line, _ in lines).removesuffix("\n") if lines else "(empty file)"
        end, rows = len(header), []
        for line, span in lines:
            end += len(line)
            if span is not None:
                rows.append((end - int(line.endswith("\n")), span))
        if not lines and spans == ((0, 0),):
            rows.append((len(header + body), (0, 0)))
        return SourcePage(header + body + (hint if more else ""), tuple(rows))

    used = 0
    current = 1
    for row, span in numbered_rows(source, budget):
        cost = tokens.estimate(row)
        if used + cost > budget and lines:
            if current == page:
                return rendered(more=True)
            current += 1
            lines.clear()
            used = 0
        lines.append((row, span))
        used += cost
    if current != page:
        return SourcePage(tokens.truncate_to(f"No page {page}. Last page: {current}.", limit, marker=""))
    return rendered()


def resolve_page(workdir: Path, address: Address | str, *, max_tokens: int = 1500, page: int = 1,
                 graph: codegraph.CodeGraph | None = None,
                 omit: tuple[Path, ...] = ()) -> tuple[SourcePage, SourceFile | None]:
    def error(message: str) -> tuple[SourcePage, None]:
        return SourcePage(tokens.truncate_to(message, max_tokens, marker="")), None

    if type(page) is not int or page < 1:
        return error("Page must be a positive integer.")
    try:
        address = address if isinstance(address, Address) else Address.parse(address)
    except ValueError as exc:
        return error(f"Invalid address: {exc}")
    root = workdir.resolve()
    if address.kind == "symbol" and graph is None:
        paths = [path for path in source_paths(root, omit=omit) if path.suffix in codegraph.CODE_SUFFIXES]

        def sources() -> Iterator[tuple[Path, str]]:
            for path in paths:
                if (text := read_index_source(path)) is not None:
                    yield path.relative_to(root), text

        graph = codegraph.build_sources(root, sources, package_root=root / "__init__.py" in paths)
    try:
        source = SourceReader(root, graph, omit=omit).read(address)
    except ValueError as exc:
        return error(str(exc))
    location = f" ({source.file.name})" if address.kind == "symbol" else ""
    return page_source(source, f"# {address}{location}\n", page, max_tokens), source.file


def resolve(workdir: Path, address: Address | str, *, max_tokens: int = 1500, page: int = 1,
            graph: codegraph.CodeGraph | None = None, omit: tuple[Path, ...] = ()) -> str:
    """Return original source from the selected text file."""
    result, _ = resolve_page(workdir, address, max_tokens=max_tokens, page=page, graph=graph, omit=omit)
    return result.text
