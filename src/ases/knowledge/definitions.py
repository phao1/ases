"""Source spans of declarations referenced by structured addresses."""

from dataclasses import dataclass

from .headings import Span


@dataclass(frozen=True, slots=True)
class Declaration:
    parts: tuple[str, ...]
    kind: str
    spans: tuple[Span, ...]


def declaration_span(text: str, start: int, end: int) -> Span:
    """Keep indentation and the newline when the declaration has its own line."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if not text[line_start:start].strip():
        start = line_start
    if line_end != -1 and not text[end:line_end].strip():
        end = line_end + 1
    return start, end
