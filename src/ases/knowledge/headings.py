"""Locate Markdown, reStructuredText and plain-text sections in the source."""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import accumulate

Span = tuple[int, int]  # half-open character offsets into the decoded source

_ATX = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?)|[ \t]*)$")
_FENCE = re.compile(r" {0,3}(?P<mark>[\x60~])(?P=mark){2,}")
_SETEXT = re.compile(r" {0,3}(=+|-+)[ \t]*$")
_RST_LABEL = re.compile(r"\.\. _([^:]+):\s*$")


@dataclass(frozen=True, slots=True)
class Section:
    path: tuple[str, ...]
    title: str
    span: Span
    aliases: tuple[str, ...]


def slug(title: str) -> str:
    normalized = unicodedata.normalize("NFC", title).casefold()
    return re.sub(r"[^\w\s-]", "", re.sub(r"\s+", "-", normalized)).strip("-") or "section"


def _markdown(lines: list[str]) -> Iterator[tuple[int, int, str, str]]:
    fence = ""
    previous = ""
    for i, raw in enumerate(lines):
        line = raw.rstrip()
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[0].strip().startswith(fence) and not line[marker.end():]:
                fence = ""
        elif marker:
            fence = marker[0].strip()
        elif match := _ATX.fullmatch(line):
            title = re.sub(r"[ \t]+#+$", "", match[2] or "").strip()
            yield i, len(match[1]), title, ""
        elif previous and (match := _SETEXT.fullmatch(line)):
            yield i - 1, 1 if match[1][0] == "=" else 2, previous, ""
        else:
            # A standalone text line can be the title of a following Setext underline.
            previous = line.strip() if line and not line.startswith(("    ", "\t", ">", "#")) else ""
            continue
        previous = ""


def _rst_bar(line: str) -> bool:
    return (len(line) > 1 and line[0] in "=-~^\x22\x27+\x60*#.:_"
            and line == line[0] * len(line))


def _rst(lines: list[str]) -> Iterator[tuple[int, int, str, str]]:
    clean = [line.rstrip() for line in lines]
    styles: dict[tuple[str, bool], int] = {}
    i = 0
    label = ""
    while i + 1 < len(clean):
        line, below = clean[i:i + 2]
        if match := _RST_LABEL.fullmatch(line):
            label = match[1].strip("\x60")
        elif (_rst_bar(line) and below and not below[0].isspace() and not _rst_bar(below)
              and i + 2 < len(clean) and clean[i + 2] == line and len(line) >= len(below)):
            level = styles.setdefault((line[0], True), len(styles) + 1)
            yield i, level, below, label
            label = ""
            i += 3
            continue
        elif (line and not line[0].isspace() and not line.startswith(".. ")
              and not _rst_bar(line) and _rst_bar(below) and len(below) >= len(line)):
            level = styles.setdefault((below[0], False), len(styles) + 1)
            yield i, level, line, label
            label = ""
            i += 2
            continue
        elif line:
            label = ""
        i += 1


def sections(text: str, *, rst: bool = False) -> list[Section]:
    lines = text.splitlines(keepends=True)
    offsets = list(accumulate(map(len, lines), initial=0))
    headers = list(_rst(lines) if rst else _markdown(lines))
    stack: list[tuple[int, str]] = []
    used: set[tuple[str, ...]] = set()
    leaf_counts: Counter[str] = Counter()
    aliases: set[str] = set()
    result = []
    for j, (line, level, title, label) in enumerate(headers):
        while stack and stack[-1][0] >= level:
            stack.pop()
        ancestors = tuple(part for _, part in stack)
        base = slug(title)
        anchor = base
        while anchor in aliases:
            leaf_counts[base] += 1
            anchor = f"{base}-{leaf_counts[base]}"
        aliases.add(anchor)
        part = base
        count = 0
        while (*ancestors, part) in used:
            count += 1
            part = f"{base}-{count}"
        path = (*ancestors, part)
        used.add(path)
        stack.append((level, part))
        end = offsets[headers[j + 1][0]] if j + 1 < len(headers) else len(text)
        result.append(Section(path, title or base, (offsets[line], end), (anchor, label) if label else (anchor,)))
    return result
