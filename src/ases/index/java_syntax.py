"""Lexical structure and declaration fragments for the Java source index."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import accumulate

from ases import tokens
from ases.java_source import normalize_newlines

_LEX = re.compile(r'''
    (?P<space>[^\S\n]+)
    | (?P<newline>\n+)
    | (?P<comment>//[^\n]* | /\*.*?(?:\*/|\Z))
    | (?P<literal>
        """(?:[^"\\]++|\\.|"(?!""))*+(?:"""|\\?\Z)
        | "(?:[^"\\\n]++|\\[^\n])*+"?
        | '(?:[^'\\\n]++|\\[^\n])*+'?
      )
    | (?P<name>(?:[^\W\d]|[$])[\w$\u0300-\u036f\u200c\u200d]*)
    | [0-9][\w.]* (?: (?<=[eEpP])[+-]\w+ )?
    | \.\.\. | :: | -> | == | != | <= | >= | && | \|\| | \+\+ | --
    | \S
''', re.VERBOSE | re.DOTALL)
_GROUPS = {"(": ")", "[": "]", "{": "}"}
_CLOSE = set(_GROUPS.values())
_ANGLE_BREAKS = {
    ";", "=", "->", "+", "-", "/", "%", "!", "~", "|", "^", "==", "!=", "&&", "||", "<=", ">=",
}
_KEYWORDS = set("""
    abstract assert boolean break byte case catch char class const continue default do double else enum
    extends final finally float for goto if implements import instanceof int interface long native new
    package private protected public return short static strictfp super switch synchronized this throw
    throws transient try void volatile while true false null _
""".split())
_MODIFIERS = set("""
    abstract default final native private protected public sealed static strictfp synchronized transient volatile
""".split())
_EMPTY_NAMES: frozenset[str] = frozenset()
PRIMITIVES = {"void", "boolean", "byte", "short", "char", "int", "long", "float", "double"}
TYPE_KEYWORDS = {"class", "interface", "enum", "record", "@interface"}
_TYPE_CONTINUATIONS = {"<", ".", "[", "@"}
_DOC_MARGIN = re.compile(r"^[ \t]*\* ?", re.MULTILINE)
_DOC_END = re.compile(r"\{@[^{}]*\}|[.!?](?=\s|$)")


def doc_sentence(raw: str) -> str:
    lines = _DOC_MARGIN.sub("", raw[3:-2]).splitlines()
    prose = []
    for line in lines:
        if line.lstrip().startswith("@"):
            break
        prose.append(line)
    doc = " ".join(" ".join(prose).split())
    for match in _DOC_END.finditer(doc):
        if match[0][0] != "{":
            return doc[:match.end()]
    return doc


@dataclass(frozen=True, slots=True)
class Header:
    end: int
    modifiers: frozenset[str]
    annotations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TypeName:
    name: str
    end: int
    references: tuple[str, ...]


class Syntax:
    def __init__(self, text: str) -> None:
        self.text = normalize_newlines(text)
        self.words: list[str] = []
        self.names: list[bool] = []
        self.starts: list[int] = []
        self.literal_ends: dict[int, int] = {}
        self.lines: list[int] = []
        self.docs: dict[int, str] = {}
        self.line_offsets = [0, *(match.end() for match in re.finditer("\n", self.text))]
        if self.line_offsets[-1] != len(self.text):
            self.line_offsets.append(len(self.text))
        self.cjk = [] if self.text.isascii() else list(accumulate(
            (tokens.cjk_count(self.text[a:b]) for a, b in zip(self.line_offsets, self.line_offsets[1:])), initial=0))
        line, javadoc = 1, ""
        words, names, starts, lines = self.words, self.names, self.starts, self.lines
        text = self.text
        for match in _LEX.finditer(text):
            kind = match.lastgroup
            if kind == "space":
                continue
            start = match.start()
            if kind == "newline":
                line += match.end() - start
                continue
            if kind == "comment":
                if text.startswith("/**", start):
                    javadoc = match[0]
            else:
                if javadoc:
                    self.docs[len(words)] = doc_sentence(javadoc)
                    javadoc = ""
                word = match[0]
                if kind == "literal":
                    self.literal_ends[len(words)] = match.end()
                    word = "\0"
                words.append(word)
                names.append(kind == "name" and word not in _KEYWORDS)
                starts.append(start)
                lines.append(line)
                if kind != "literal":
                    continue
            line += text.count("\n", start, match.end())

        self.end = len(self.words)
        # Lookahead at EOF uses the same empty sentinel as a failed name.
        self.words.extend(("", "", ""))
        self.names.extend((False, False, False))
        self.pairs = [-1] * len(self.words)
        self.balanced = self._match_groups()

    def _match_groups(self) -> bool:
        groups: list[tuple[int, list[int]]] = []
        angles: list[int] = []
        for i, word in enumerate(self.words):
            if word in _GROUPS:
                groups.append((i, angles))
                angles = []
            elif word in _CLOSE:
                if not groups or _GROUPS[self.words[groups[-1][0]]] != word:
                    return False
                opening, angles = groups.pop()
                self.pairs[opening] = i
                self.pairs[i] = opening
            elif word == "<":
                angles.append(i)
            elif word == ">" and angles:
                opening = angles.pop()
                self.pairs[opening] = i
                self.pairs[i] = opening
            elif angles and word in _ANGLE_BREAKS:
                angles.clear()
        return not groups

    def cost(self, first: int, last: int) -> int:
        start, stop = first - 1, min(last, len(self.line_offsets) - 1)
        return tokens.estimate_counts(self.line_offsets[stop] - self.line_offsets[start],
                                      self.cjk[stop] - self.cjk[start] if self.cjk else 0)

    def raw(self, start: int, end: int, limit: int | None = None) -> str:
        if start >= end:
            return ""
        last = end - 1
        a = self.starts[start]
        b = self.literal_ends.get(last, self.starts[last] + len(self.words[last]))
        return self.text[a:b if limit is None else min(b, a + limit)]

    def annotation(self, start: int) -> tuple[int, str]:
        i = start + 1
        if not self.names[i]:
            return i, ""
        while self.words[i + 1] == "." and self.names[i + 2]:
            i += 2
        name = "".join(self.words[start + 1:i + 1])
        i += 1
        if self.words[i] == "(" and self.pairs[i] > i:
            i = self.pairs[i] + 1
        return i, name

    def prefix(self, start: int) -> Header:
        words = self.words
        if words[start] not in _MODIFIERS and words[start] not in {"@", "non"}:
            return Header(start, _EMPTY_NAMES, ())
        i, modifiers, annotations = start, set(), []
        while True:
            word = words[i]
            if word == "@" and words[i + 1] != "interface":
                i, name = self.annotation(i)
                if name:
                    annotations.append(name)
            elif word in _MODIFIERS:
                modifiers.add(word)
                i += 1
            elif word == "non" and words[i + 1] == "-" and words[i + 2] == "sealed":
                i += 3
            else:
                return Header(i, frozenset(modifiers), tuple(annotations))

    def type_parameters(self, start: int) -> tuple[int, frozenset[str], tuple[str, ...]]:
        end = self.pairs[start]
        if self.words[start] != "<" or end <= start:
            return start, _EMPTY_NAMES, ()
        names, refs = set(), []
        for a, b in self.parts(start + 1, end, types=True):
            i = self.prefix(a).end
            if i < b and self.names[i]:
                names.add(self.words[i])
                refs.extend(self._generic_refs(i + 1, b))
        return end + 1, frozenset(names), tuple(refs)

    def _generic_refs(self, start: int, end: int) -> Iterator[str]:
        i = start
        while i < end:
            if self.words[i] == "@":
                i, name = self.annotation(i)
                if name:
                    yield name
            elif self.names[i]:
                begin = i
                while self.words[i + 1] == "." and self.names[i + 2]:
                    i += 2
                yield "".join(self.words[begin:i + 1])
                i += 1
            else:
                i += 1

    def dimensions(self, start: int) -> tuple[int, str]:
        i, count = start, 0
        while True:
            bracket = i
            while self.words[bracket] == "@":
                bracket, _ = self.annotation(bracket)
            if self.words[bracket] != "[" or self.words[bracket + 1] != "]":
                return i, "[]" * count
            i = bracket + 2
            count += 1

    def type_at(self, start: int, *, references: bool = True) -> TypeName | None:
        words, names = self.words, self.names
        first = words[start]
        if words[start + 1] not in _TYPE_CONTINUATIONS:
            if names[start] or first in PRIMITIVES:
                refs = (first,) if references and first not in PRIMITIVES and first != "var" else ()
                return TypeName(first, start + 1, refs)
            if first != "@":
                return None
        i, pieces, refs = start, [], []
        while True:
            while words[i] == "@" and words[i + 1] != "interface":
                i, annotation = self.annotation(i)
                if annotation:
                    refs.append(annotation)
            if not (names[i] or (not pieces and words[i] in PRIMITIVES)):
                return None
            pieces.append(words[i])
            i += 1
            if words[i] == "<" and self.pairs[i] > i:
                end = self.pairs[i]
                if references:
                    refs.extend(self._generic_refs(i + 1, end))
                i = end + 1
            if words[i] != "." or not (names[i + 1] or words[i + 1] == "@"):
                break
            i += 1
        name = ".".join(pieces)
        i, dims = self.dimensions(i)
        if references and name not in PRIMITIVES and name != "var":
            refs.append(name)
        return TypeName(name + dims, i, tuple(refs))

    def delimiter(self, start: int, end: int, stops: set[str], *, types: bool = False) -> int:
        """Find a delimiter at this level, skipping complete nested groups."""
        words, pairs = self.words, self.pairs
        i = start
        while i < end:
            word = words[i]
            if word in stops:
                break
            if word in _GROUPS and i < pairs[i] < end:
                i = pairs[i]
            elif word == "<" and i < pairs[i] < end:
                # In expressions, a comparison can straddle an argument separator.
                # The unambiguous generic uses here are explicit call type arguments
                # and qualified types/method references. 'new' is handled separately.
                if types or words[i - 1] == "." or words[pairs[i] + 1] in {".", "::"}:
                    i = pairs[i]
            elif word == "new" and not types:
                begin = i + 1
                if words[begin] == "<" and pairs[begin] > begin:
                    begin = pairs[begin] + 1
                if name := self.type_at(begin, references=False):
                    i = name.end - 1
            i += 1
        return i

    def parts(self, start: int, end: int, *, types: bool = False) -> Iterator[tuple[int, int]]:
        while start < end:
            stop = self.delimiter(start, end, {","}, types=types)
            yield start, stop
            start = stop + 1

    def arity(self, start: int) -> int:
        end = self.pairs[start]
        if end <= start + 2:
            return int(end == start + 2)
        return sum(1 for _ in self.parts(start + 1, end))


@dataclass(frozen=True, slots=True)
class Declarator:
    name: str
    end: int
    init: int
    stop: int
    dims: str


def declarators(syntax: Syntax, start: int, end: int, stops: set[str]) -> list[Declarator]:
    """Read a list of variables sharing the same type."""
    result = []
    words = syntax.words
    i = start
    while i < end and syntax.names[i]:
        after_name, dims = syntax.dimensions(i + 1)
        init = after_name + 1 if words[after_name] == "=" else after_name
        stop = syntax.delimiter(init, end, (stops - {":"}) | {","}) if init > after_name else after_name
        if stop < end and words[stop] not in stops and words[stop] != ",":
            return []
        result.append(Declarator(words[i], after_name, init, stop, dims))
        if words[stop] != ",":
            break
        i = stop + 1
    return result
