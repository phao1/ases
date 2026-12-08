"""Scoped, token-budgeted grep for the orchestrator's source tools."""

from __future__ import annotations

import os
import re
from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from difflib import get_close_matches
from fnmatch import fnmatchcase
from io import StringIO
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from typing import Literal, TypedDict

from ases import tokens
from ases.knowledge.logs import is_log
from ases.repository import source_documents

TOOLS_VERSION = 2
DEFAULT_TOKENS = 1600
GREP_TOOL = ('- grep {"pattern": "<python regex>", "path": <relative file, directory, glob, or list>, '
             '"exclude": <same>, "ignore_case": false, "output": "lines" or "files", "page": 1} '
             '-> matching lines file:line or counts by file '
             '(only pattern required). Start wide with output:"files", narrow with path, and read on with page.')
_EXCERPT_CHARS = 160
_WINDOW_CHARS = 8000
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_PATH_ESCAPE = str.maketrans({char: f"\\u{ord(char):04x}" for char in _LINE_BREAKS + ":"})
_LINE_ESCAPE = str.maketrans(dict.fromkeys(_LINE_BREAKS, " "))


class GrepOptions(TypedDict, total=False):
    path: str | list[str]
    exclude: str | list[str]
    ignore_case: bool
    output: Literal["lines", "files"]
    page: int


_ARGUMENTS = {"pattern", *GrepOptions.__optional_keys__}


@dataclass(frozen=True, slots=True)
class Hit:
    path: str
    number: int
    start: int  # character offset within the original line
    excerpt: str
    complete: bool


@dataclass(frozen=True, slots=True)
class GrepResult:
    text: str
    hits: tuple[tuple[int, Hit], ...] = ()  # rendered row end, source hit

    def delivered(self, body: str, since: int = 0) -> tuple[tuple[int, Hit], ...]:
        end = len(body) if body == self.text else len(body.removesuffix("\n[...truncated]"))
        return tuple((offset, hit) for offset, hit in self.hits if since < offset <= end)


@dataclass(frozen=True, slots=True)
class _Row:
    text: str
    hit: Hit | None = None
    cjk: int = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "cjk", tokens.cjk_count(self.text))


@dataclass(frozen=True, slots=True)
class _Selector:
    parts: tuple[str, ...]
    directory: bool

    def matches(self, path: Path) -> bool:
        # Each state is a prefix length. A ** component consumes zero or more parts.
        parts = path.parts
        limit = len(parts) - self.directory
        states = {0}
        for pattern in self.parts:
            if pattern == "**":
                states = set(range(min(states), limit + 1))
            else:
                states = {i + 1 for i in states if i < limit and fnmatchcase(parts[i], pattern)}
            if not states:
                return False
        return True  # A directory match includes its descendants.


def _selectors(value: object, name: str) -> tuple[_Selector, ...]:
    choices = value if isinstance(value, list) else [value]
    selectors = []
    for choice in choices:
        if (not isinstance(choice, str) or not choice or "\\" in choice or "\0" in choice
                or re.match(r"(?:/|[a-zA-Z]:/)", choice)):
            raise ValueError(f"{name} must be a repository-relative file, directory, glob, or list of these.")
        parts = PurePosixPath(choice).parts
        if ".." in parts:
            raise ValueError(f"{name} must be repository-relative and contain no '..' components.")
        if "/" not in choice and any(char in choice for char in "*?["):
            parts = ("**", *parts)  # A glob without a slash matches at any depth, as in .gitignore.
        selectors.append(_Selector(parts, choice.endswith("/")))
    return tuple(selectors)


def _find(regex: re.Pattern[str], line: str) -> re.Match[str] | None:
    """Search very long (for example minified) lines in overlapping windows, so that `.*` stays cheap."""
    if len(line) <= _WINDOW_CHARS:
        return regex.search(line)
    step = _WINDOW_CHARS // 2
    return next((match for start in range(0, len(line) - step, step)
                 if (match := regex.search(line, start, min(start + _WINDOW_CHARS, len(line)))) is not None), None)


def _hit(path: str, label: str, number: int, line: str, match: re.Match[str]) -> _Row:
    # Preserve whitespace if it is part of the match, and center the excerpt on the match.
    start = min(len(line) - len(line.lstrip()), match.start())
    end = max(len(line.rstrip()), match.end())
    left, right = start, end
    if end - start > _EXCERPT_CHARS:
        center = (match.start() + match.end()) // 2
        left = max(start, min(center - _EXCERPT_CHARS // 2, end - _EXCERPT_CHARS))
        right = left + _EXCERPT_CHARS
    before, after = left > start, right < end
    left, right = left + before, right - after
    excerpt = line[left:right]
    shown = excerpt.translate(_LINE_ESCAPE)
    text = f"{label}:{number}: {'…' if before else ''}{shown}{'…' if after else ''}"
    return _Row(text, Hit(path, number, left, excerpt, not (before or after) and shown == excerpt))


def _interleaved(files: dict[str, list[_Row]]) -> list[_Row]:
    pending = deque(map(iter, files.values()))
    rows = []
    while pending:
        current = pending.popleft()
        if (row := next(current, None)) is not None:
            rows.append(row)
            pending.append(current)
    return rows


def _counts(counts: Mapping[str, int]) -> list[_Row]:
    return [_Row(f"  {count}  {path.translate(_PATH_ESCAPE)}")
            for path, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))]


def _fit(rows: list[_Row], start: int, budget: int, heading: str) -> int:
    chars, cjk = len(heading), tokens.cjk_count(heading)
    for i in range(start, len(rows)):
        row = rows[i]
        chars += len(row.text) + 1
        cjk += row.cjk
        if tokens.estimate_counts(chars, cjk) > budget:
            return i
    return len(rows)


def _overview(counts: dict[str, int], budget: int) -> str:
    files = {}
    directories: Counter[str] = Counter()
    for path, count in counts.items():
        parts = path.split("/")
        if len(parts) <= 3:
            files[path] = count
        for level in range(1, min(len(parts), 3)):
            directories["/".join(parts[:level]) + "/"] += count
    title = "\nTop matches by file and directory:"
    rows = [row for pair in zip_longest(_counts(directories), _counts(files)) for row in pair if row is not None]
    end = _fit(rows, 0, budget, title)
    return "\n".join([title, *(row.text for row in rows[:end])]) if end else ""


def _render(heading: str, rows: list[_Row]) -> GrepResult:
    parts = [heading]
    hits = []
    offset = len(heading)
    for row in rows:
        parts.append(row.text)
        offset += len(row.text) + 1
        if row.hit is not None:
            hits.append((offset, row.hit))
    return GrepResult("\n".join(parts), tuple(hits))


def _pages(counts: dict[str, int], rows: list[_Row], page: int, *, files: bool,
           budget: int, first_budget: int, hint: str = "") -> GrepResult:
    title = f"{sum(counts.values())} matches in {len(counts)} files."
    if not rows and page == 1:
        title += hint
        return GrepResult(tokens.truncate_to(title, budget, marker=""))
    label = "files " if files else ""
    full = f"{title} Showing {label}1-{len(rows)}."
    if _fit(rows, 0, budget, full) == len(rows):
        if page == 1:
            return _render(full, rows)
        return GrepResult(tokens.truncate_to(f"{title} Use page=1.", budget, marker=""))

    # Reserve room for the largest range, page count and continuation before laying out any page.
    digits = "9" * len(str(len(rows) + 1))
    next_page = " Next: page={}, or narrow with path=..."
    frame = f"{title} Showing {label}{digits}-{digits} (page {digits} of {digits})." + next_page.format(digits)
    overview = "" if files else _overview(counts, first_budget // 3)
    end = _fit(rows, 0, first_budget, frame + overview)
    if overview:
        # A long next row can leave unused space. Bound the overview by the rendered page too.
        shown = f"1-{end}" if end else "0 results"
        minimum_heading = f"{title} Showing {shown} (page 1 of 2)." + next_page.format(2)
        base = "\n".join([minimum_heading, *(row.text for row in rows[:end])])
        overview_budget = (tokens.estimate(base) - 1) // 2
        if tokens.estimate(overview) > overview_budget:
            overview = _overview(counts, overview_budget)
            end = _fit(rows, 0, first_budget, frame + overview)
    ends = [0, end]
    while end < len(rows):
        end = _fit(rows, end, budget, frame)
        if end == ends[-1]:
            detail = f'{title} A result row exceeds the observation budget. Try output="files".'
            return GrepResult(tokens.truncate_to(detail, budget, marker=""))
        ends.append(end)

    pages = len(ends) - 1
    if page > pages:
        return GrepResult(f"{title} No results on that page. Use page=1 through page={pages}.")
    start, end = ends[page - 1:page + 1]
    shown = f"{label}{start + 1}-{end}" if start != end else "0 results"
    heading = f"{title} Showing {shown} (page {page} of {pages})."
    if page < pages:
        heading += next_page.format(page + 1)
    return _render(heading + (overview if page == 1 else ""), rows[start:end])


def _nearest(paths: list[Path], selectors: tuple[_Selector, ...]) -> list[str]:
    choices = {path.as_posix() for path in paths}
    choices.update(parent.as_posix() + "/" for path in paths for parent in path.parents if parent.parts)
    nearest = dict.fromkeys(name for selector in selectors[:4] for name in get_close_matches(
        "/".join(selector.parts)[:200], choices, n=3, cutoff=0.0))
    return [path.translate(_PATH_ESCAPE) for path in list(nearest)[:4]]


def search(root: Path, args: Mapping[str, object], *, max_tokens: int = DEFAULT_TOKENS, heading: str = "",
           all_sources: bool = False, omit: tuple[Path, ...] = (), skip_logs: bool = False) -> GrepResult:
    """Return one page and the locations of its rendered hit rows."""
    heading_cost = tokens.estimate(heading)
    budget = max_tokens - heading_cost
    pattern, page = args.get("pattern"), args.get("page", 1)
    output, ignore_case = args.get("output", "lines"), args.get("ignore_case", False)
    scoped = "path" in args
    try:
        if args.keys() - _ARGUMENTS:
            raise ValueError("Use pattern, path, exclude, ignore_case, output, and page.")
        if not isinstance(pattern, str):
            raise ValueError("pattern must be a regular expression string.")
        if type(page) is not int or page < 1:
            raise ValueError("page must be a positive integer, starting at 1.")
        if output not in ("lines", "files"):
            raise ValueError('output must be "lines" or "files".')
        if not isinstance(ignore_case, bool):
            raise ValueError("ignore_case must be true or false.")
        include = _selectors(args["path"], "path") if scoped else ()
        exclude = _selectors(args.get("exclude", []), "exclude")
        try:
            regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except (re.error, RecursionError, OverflowError) as exc:
            raise ValueError("pattern must be a valid regular expression.") from exc
    except ValueError as exc:
        return GrepResult(tokens.truncate_to(str(exc), budget, marker=""))

    omit = tuple(Path(os.path.abspath(path if path.is_absolute() or path.is_relative_to(root) else root / path))
                 for path in omit)
    root = Path(os.path.abspath(root))
    root_omitted = any(root.is_relative_to(path) for path in omit)

    def allowed(path: Path) -> bool:
        return not (skip_logs and is_log(path)) and not any(selector.matches(path) for selector in exclude)

    def selected(path: Path) -> bool:
        return allowed(path) and (not scoped or any(selector.matches(path) for selector in include))

    matches: dict[str, list[_Row]] = {}
    counts: dict[str, int] = {}
    found = False
    if not root_omitted:
        for relative, content in source_documents(root, for_grep=True, code_only=not all_sources,
                                                  omit=omit, select=selected):
            if content is None:
                continue
            found = True
            path = relative.as_posix()
            label = path.translate(_PATH_ESCAPE)
            lines = StringIO(content) if relative.suffix == ".java" else content.splitlines()
            hits = []
            count = 0
            for number, line in enumerate(lines, 1):
                line = line.removesuffix("\n")
                if (match := _find(regex, line)) is not None:
                    count += 1
                    if output == "lines":
                        hits.append(_hit(path, label, number, line, match))
            if count:
                counts[path] = count
                if hits:
                    matches[path] = hits

    if scoped and not found:
        message = "0 matches in 0 files. No searchable paths matched path."
        if include and not root_omitted:
            paths = [path for path, text in source_documents(root, for_grep=True, code_only=not all_sources,
                                                              omit=omit, select=allowed) if text is not None]
            if nearest := _nearest(paths, include):
                message += "\nNearest searchable paths: " + ", ".join(nearest)
        return GrepResult(tokens.truncate_to(message, budget, marker=""))

    files = output == "files"
    rows = _counts(counts) if files else _interleaved(matches)
    first_budget = budget if scoped else max_tokens // 3 - heading_cost
    hint = " Lines are matched one at a time, so a pattern cannot span lines." if r"\n" in pattern or "\n" in pattern else ""
    return _pages(counts, rows, page, files=files, budget=budget, first_budget=first_budget, hint=hint)
