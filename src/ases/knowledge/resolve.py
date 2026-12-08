"""Read numbered source by address with a bounded, resumable result."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from math import ceil
from pathlib import Path

from ases import tokens
from ases.index import codegraph

from .address import Address
from .headings import Span
from .logs import LogChunk, LogRange
from .sources import read_index_source, source_paths
from .spans import ReadableSource, SourceFile, SourceReader, SourceSpan


@dataclass(frozen=True, slots=True)
class SourcePage:
    text: str
    # End of each displayed row in the prompt text, and its original source offsets.
    rows: tuple[tuple[int, Span], ...] = ()
    log_lines: tuple[tuple[int, Span], ...] = ()
    more: bool = False


def _row_fragments(line: int, content: str, start: int, stop: int, budget: int,
                   width: int) -> Iterator[tuple[str, Span | None]]:
    prefix = f"{line}| "
    room = budget - tokens.estimate(prefix + "\n")
    if room < 1 and content:
        yield tokens.truncate_to(prefix, budget, marker=""), None
    elif content:
        i = 0
        while i < len(content):
            chunk = tokens.truncate_to(content[i:i + width], room, marker="")
            last = i + len(chunk)
            yield prefix + chunk + "\n", (start + i, stop if last == len(content) else start + last)
            i += len(chunk)
    else:
        yield prefix + "\n", (start, stop)


def numbered_rows(source: SourceSpan, budget: int) -> Iterator[tuple[str, Span | None]]:
    """Yield numbered source rows, splitting a long physical line at the given budget."""
    text, offsets, spans = source.file.text, source.file.offsets, source.spans
    width = max(1, ceil(budget * max(tokens.CHARS_PER_TOKEN, 1.2)))
    for start, end in spans:
        line = bisect_right(offsets, start)
        while start < end:
            stop = min(offsets[line], end)
            content = text[start:stop].removesuffix("\n")
            yield from _row_fragments(line, content, start, stop, budget, width)
            start = stop
            line += 1


_PageRow = tuple[str, Span | None, int]


def numbered_log_rows(source: LogRange, budget: int) -> Iterator[tuple[str, LogChunk | None]]:
    """Yield bounded rows and their exact fragments from a streaming log range."""
    width = max(1, ceil(budget * max(tokens.CHARS_PER_TOKEN, 1.2)))
    for chunk in source.chunks():
        stop = chunk.start + len(chunk.text)
        content = chunk.text.removesuffix("\n").removesuffix("\r")
        for row, span in _row_fragments(chunk.line, content, chunk.start, stop, budget, width):
            fragment = None
            if span is not None:
                start, end = span
                fragment = LogChunk(chunk.line, start, chunk.text[start - chunk.start:end - chunk.start],
                                    chunk.first and start == chunk.start, chunk.last and end == stop)
            yield row, fragment


def _log_rows(source: LogRange, budget: int) -> Iterator[_PageRow]:
    for row, fragment in numbered_log_rows(source, budget):
        if fragment is None:
            yield row, None, 0
        else:
            line = fragment.line if fragment.first and fragment.last else 0
            yield row, (fragment.start, fragment.start + len(fragment.text)), line


def _page(rows_for_budget: Callable[[int], Iterator[_PageRow]], header: str, page: int, limit: int,
          length: int, *, empty: bool) -> SourcePage:
    hint = f"\nNext page: read with page={page + 1} and the same address."
    reserve = tokens.estimate(f"\nNext page: read with page={length + 1} and the same address.")
    if tokens.estimate(header) + reserve + 12 > limit:
        header = ""
    budget = limit - tokens.estimate(header) - reserve
    if budget < 4:
        return SourcePage(tokens.truncate_to("Read budget too small for numbered pagination.", limit, marker=""))
    lines: list[_PageRow] = []

    def rendered(*, more: bool = False) -> SourcePage:
        body = "".join(line for line, _, _ in lines).removesuffix("\n") if lines else "(empty file)"
        end, rows, locations = len(header), [], []
        for line, span, number in lines:
            end += len(line)
            if span is not None:
                rows.append((end - int(line.endswith("\n")), span))
                if number:
                    locations.append((number, span))
        if not lines and empty:
            rows.append((len(header + body), (0, 0)))
        return SourcePage(header + body + (hint if more else ""), tuple(rows), tuple(locations), more)

    used = 0
    current = 1
    for row, span, number in rows_for_budget(budget):
        cost = tokens.estimate(row)
        if used + cost > budget and lines:
            if current == page:
                return rendered(more=True)
            current += 1
            lines.clear()
            used = 0
        lines.append((row, span, number))
        used += cost
    if current != page:
        return SourcePage(tokens.truncate_to(f"No page {page}. Last page: {current}.", limit, marker=""))
    return rendered()


def page_source(source: ReadableSource, header: str, page: int, limit: int) -> SourcePage:
    if isinstance(source, LogRange):
        try:
            length = source.path.stat().st_size
        except OSError as exc:
            raise ValueError(f"No readable source file: {source.name!r}.") from exc
        return _page(lambda budget: _log_rows(source, budget), header, page, limit, length, empty=length == 0)
    return _page(lambda budget: ((row, span, 0) for row, span in numbered_rows(source, budget)),
                 header, page, limit, len(source.file.text), empty=source.spans == ((0, 0),))


def resolve_page(workdir: Path, address: Address | str, *, max_tokens: int = 1500, page: int = 1,
                 graph: codegraph.CodeGraph | None = None,
                 omit: tuple[Path, ...] = (), extended: bool = True) -> tuple[SourcePage, SourceFile | LogRange | None]:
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
        source = SourceReader(root, graph, omit=omit, extended=extended).read(address)
        file = source if isinstance(source, LogRange) else source.file
        location = f" ({file.name})" if address.kind == "symbol" else ""
        return page_source(source, f"# {address}{location}\n", page, max_tokens), file
    except ValueError as exc:
        return error(str(exc))


def resolve(workdir: Path, address: Address | str, *, max_tokens: int = 1500, page: int = 1,
            graph: codegraph.CodeGraph | None = None, omit: tuple[Path, ...] = (), extended: bool = True) -> str:
    """Return original source from the selected text file."""
    result, _ = resolve_page(workdir, address, max_tokens=max_tokens, page=page, graph=graph, omit=omit,
                             extended=extended)
    return result.text
