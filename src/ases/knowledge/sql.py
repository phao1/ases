"""Locate common SQL DDL declarations and relation names in SQL statements."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from .definitions import Declaration, declaration_span
from .headings import Span

_TOKEN = re.compile(
    r"""(?P<comment>--[^\n]*|/\*[\s\S]*?\*/)|'(?:''|\\.|[^'])*'|"""
    r"""(?P<dollar>\$(?:[A-Za-z_]\w*)?\$)[\s\S]*?(?P=dollar)|"""
    r"""(?P<name>"(?:""|[^"])*"|\x60(?:\x60\x60|[^\x60])*\x60|\[(?:\]\]|[^\]])*\]|[^\W\d][\w$]*)|[^\s]"""
)
_DDL_MODIFIERS = {"materialized", "temporary", "temp", "unlogged", "unique"}
_CONSTRAINTS = {"check", "constraint", "exclude", "foreign", "index", "key", "like", "primary", "unique"}
_QUERY = r"select|with|update|insert|delete|replace|create|alter|drop|truncate"
SQL_WORD = re.compile(rf"\b(?:{_QUERY})\b", re.I)
SQL_LINE = re.compile(rf"^[ \t]*(?:{_QUERY})\b", re.I | re.M)
Name = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Token:
    text: str
    spans: Span
    name: str = ""

    @property
    def keyword(self) -> str:
        return self.text.lower() if self.text == self.name else ""


def _tokens(text: str) -> Iterator[_Token]:
    for match in _TOKEN.finditer(text):
        if match["comment"]:
            continue
        name = match["name"] or ""
        if name[:1] in {'"', "\x60", "["}:
            name = name[1:-1].replace(name[-1] * 2, name[-1])
        yield _Token(match[0], match.span(), name)


def _statements(text: str) -> Iterator[list[_Token]]:
    statement = []
    for token in _tokens(text):
        statement.append(token)
        if token.text == ";":
            yield statement
            statement = []
    if statement:
        yield statement


def _name(tokens: list[_Token], i: int) -> tuple[Name, int]:
    parts = []
    while i < len(tokens) and tokens[i].name:
        parts.append(tokens[i].name)
        i += 1
        if i + 1 >= len(tokens) or tokens[i].text != "." or not tokens[i + 1].name:
            break
        i += 1
    return tuple(parts), i


def _skip(tokens: list[_Token], i: int, *keywords: str) -> int:
    return i + len(keywords) if tuple(t.keyword for t in tokens[i:i + len(keywords)]) == keywords else i


def _ddl(tokens: list[_Token]) -> tuple[str, Name, int]:
    first = tokens[0].keyword
    if first not in {"alter", "create"} or len(tokens) < 3:
        return "", (), 0
    i = _skip(tokens, 1, "or", "replace")
    while i < len(tokens) and tokens[i].keyword in _DDL_MODIFIERS:
        i += 1
    if i >= len(tokens):
        return "", (), 0
    kind = tokens[i].keyword
    if kind not in {"table", "view", "index"} or first == "alter" and kind != "table":
        return "", (), 0
    i = _skip(tokens, i + 1, "concurrently") if kind == "index" else i + 1
    i = _skip(tokens, _skip(tokens, i, "if", "not", "exists"), "if", "exists")
    name, i = _name(tokens, _skip(tokens, i, "only"))
    return kind, name, i


def _clauses(tokens: list[_Token], i: int) -> Iterator[tuple[int, int]]:
    """Split columns or ALTER actions on commas outside of nested expressions."""
    depth = 0
    start = i
    for j in range(i, len(tokens)):
        value = tokens[j].text
        if depth == 0 and value in {",", ")", ";"}:
            if start < j:
                yield start, j
            start = j + 1
            if value != ",":
                return
        elif value == "(":
            depth += 1
        elif value == ")":
            depth -= 1
    if start < len(tokens):
        yield start, len(tokens)


def _column(tokens: list[_Token], i: int, *, alter: bool) -> tuple[str, ...]:
    action = tokens[i].keyword
    if alter:
        if action not in {"add", "alter", "drop", "modify", "rename"}:
            return ()
        if action == "rename" and _skip(tokens, i + 1, "column") == i + 1:
            return ()
        i = _skip(tokens, i + 1, "column")
        i = _skip(tokens, _skip(tokens, i, "if", "not", "exists"), "if", "exists")
    if i >= len(tokens) or tokens[i].keyword in _CONSTRAINTS:
        return ()
    if not tokens[i].name:
        return ()
    if alter and action == "rename" and _skip(tokens, i + 1, "to") == i + 2 and i + 2 < len(tokens):
        return tuple(dict.fromkeys((tokens[i].name, tokens[i + 2].name)))
    return (tokens[i].name,)


def sql_declarations(text: str) -> list[Declaration]:
    declarations: dict[tuple[Name, str], list[Span]] = defaultdict(list)
    for statement in _statements(text):
        kind, name, after = _ddl(statement)
        if not name:
            continue
        if kind == "index" and (owner_at := _skip(statement, after, "on")) != after and len(name) == 1:
            owner, _ = _name(statement, _skip(statement, owner_at, "only"))
            name = (*owner[:-1], *name)
        start, end = statement[0].spans[0], statement[-1].spans[1]
        declarations[name, kind].append(declaration_span(text, start, end))

        alter = statement[0].keyword == "alter"
        if kind not in {"table", "view"} or after == len(statement):
            continue
        if not alter:
            if statement[after].text != "(":
                continue
            after += 1
        for i, j in _clauses(statement, after):
            boundary = statement[j].spans[0] if j < len(statement) else end
            first = statement[i].spans[0]
            stop = first + len(text[first:boundary].rstrip())
            for column in _column(statement, i, alter=alter):
                if column:
                    declarations[(*name, column), "column"].append(declaration_span(text, first, stop))

    # Each address may have a CREATE and several later ALTERs. A relation takes
    # precedence if another declaration would have the same spelling.
    result: dict[Name, Declaration] = {}
    for (name, kind), spans in declarations.items():
        if name not in result or kind in {"table", "view"}:
            result[name] = Declaration(name, kind, tuple(spans))
    return list(result.values())


def sql_relations(text: str) -> Iterator[Name]:
    """Yield relation identifiers after recognizable SQL clauses."""
    if not SQL_WORD.search(text):
        return
    for statement in _statements(text):
        query = ""
        _, declared, after = _ddl(statement)
        index = _skip(statement, after, "on")
        if declared:
            yield declared
            if index != after:
                owner, _ = _name(statement, _skip(statement, index, "only"))
                if owner:
                    yield owner
        for i, token in enumerate(statement):
            word = token.keyword
            if word in {"select", "delete", "insert", "replace", "update"}:
                query = word
            relation = (word in {"from", "join"} and query in {"select", "delete"}
                        or word == "into" and query in {"insert", "replace"}
                        or word == "update" or word == "references" and declared)
            if relation:
                name, end = _name(statement, _skip(statement, i + 1, "only"))
                if name and (word != "update" or _skip(statement, end, "set") != end):
                    yield name
