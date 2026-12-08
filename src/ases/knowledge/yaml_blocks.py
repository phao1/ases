"""Locate OpenAPI YAML nodes using only block collections and scalars."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .headings import Span

_QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'(?:''|[^'])*')"""
_PAIR = re.compile(rf"({_QUOTED}|[^!&*|>{{\[\],#?:\"'%@][^\n]*?):(?=[ \t]|$)[ \t]*(.*)")
_COMMENT = re.compile(rf"{_QUOTED}|(?:^|[ \t]+)#.*")
_ITEM = re.compile(r"-(?:[ \t]+(.*)|$)")
_BLOCK = re.compile(r"[|>](?:[1-9][+-]?|[+-][1-9]?|)")


@dataclass(frozen=True, slots=True)
class Block:
    value: str | dict[str, Block] | list[Block] | None
    span: Span

    def members(self) -> dict[str, Block]:
        return self.value if isinstance(self.value, dict) else {}


@dataclass(frozen=True, slots=True)
class _Line:
    indent: int
    text: str
    start: int


def _lines(text: str) -> list[_Line]:
    result = []
    start = 0
    for raw in text.splitlines(keepends=True):
        content = raw.lstrip(" \t").rstrip()
        indent = len(raw) - len(raw.lstrip(" \t"))
        if content and not content.startswith("#"):
            for match in _COMMENT.finditer(content):
                if match[0][0] not in "\"'":
                    content = content[:match.start()].rstrip()
                    break
            # Preserve literal block content here. Indentation is validated only
            # when the parser uses a line as YAML syntax.
            result.append(_Line(indent if "\t" not in raw[:indent] else -1, content, start))
        start += len(raw)
    if result and result[0].indent == 0 and result[0].text == "---":
        result.pop(0)
    return result


def _scalar(text: str) -> str:
    if text.startswith('"'):
        return json.loads(text)
    if text.startswith("'") and re.fullmatch(_QUOTED, text):
        return text[1:-1].replace("''", "'")
    if (text[:1] in {"'", "!", "&", "*", "|", ">", "{", "[", "%", "@", "\x60"}
            or re.search(r":(?:[ \t]|$)", text)):
        raise ValueError("Unsupported YAML scalar")
    return text


class _Parser:
    def __init__(self, text: str) -> None:
        self.lines = _lines(text)
        self.length = len(text)
        self.pos = 0

    def peek(self) -> _Line:
        return self.lines[self.pos] if self.pos < len(self.lines) else _Line(-1, "", self.length)

    def value(self, start: int, indent: int, text: str, *, mapping: bool = False) -> Block:
        next_line = self.peek()
        if not text:
            indented = next_line.indent > indent
            sequence = mapping and next_line.indent == indent and _ITEM.fullmatch(next_line.text)
            value = self.collection(next_line.indent) if indented or sequence else None
        elif _BLOCK.fullmatch(text):
            while self.peek().indent > indent:
                self.pos += 1
            value = ""
        elif text in {"[]", "{}"}:
            value = [] if text == "[]" else {}
        else:
            value = _scalar(text)
        return Block(value, (start, self.peek().start))

    def collection(self, indent: int) -> dict[str, Block] | list[Block]:
        if _ITEM.fullmatch(self.peek().text):
            items = []
            while self.peek().indent == indent and (item := _ITEM.fullmatch(self.peek().text)):
                line = self.peek()
                body = item[1] or ""
                if _PAIR.fullmatch(body) or _ITEM.fullmatch(body):
                    inline_indent = indent + item.start(1)
                    self.lines[self.pos] = _Line(inline_indent, body, line.start)
                    value = self.collection(inline_indent)
                    items.append(Block(value, (line.start, self.peek().start)))
                else:
                    self.pos += 1
                    items.append(self.value(line.start, indent, body))
            return items
        members: dict[str, Block] = {}
        while self.peek().indent == indent and (match := _PAIR.fullmatch(self.peek().text)):
            line = self.peek()
            name = _scalar(match[1].strip())
            if name == "<<" or name in members or "\x00" in name:
                raise ValueError("Unsupported YAML mapping key")
            self.pos += 1
            members[name] = self.value(line.start, indent, match[2], mapping=True)
        if not members:
            raise ValueError("Expected a YAML block mapping")
        return members


def yaml_mapping(text: str) -> dict[str, Block]:
    parser = _Parser(text)
    if parser.peek().indent != 0:
        raise ValueError("Expected a YAML document")
    root = parser.collection(0)
    if parser.peek().indent == 0 and parser.peek().text == "...":
        parser.pos += 1
    if parser.pos != len(parser.lines) or not isinstance(root, dict):
        raise ValueError("Unsupported YAML document")
    return root
