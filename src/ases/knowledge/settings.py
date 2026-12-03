"""Locate configuration keys without executing repository code."""

import configparser
import json
import re
import tomllib
from dataclasses import dataclass, field
from itertools import accumulate

from .headings import Span

Keys = tuple[str, ...]
_WS = re.compile(r"[ \t\r\n]*")
_JSON = json.JSONDecoder()
_TOML_PART = r"""(?:[A-Za-z0-9_-]+|'[^']*'|"(?:[^"\\]|\\.)*")"""
_TOML_KEY = rf"{_TOML_PART}(?:[ \t]*\.[ \t]*{_TOML_PART})*"
_TOML_TABLE = re.compile(rf"[ \t]*(\[\[?)[ \t]*({_TOML_KEY})[ \t]*\]\]?")
_TOML_ENTRY = re.compile(rf"[ \t]*({_TOML_KEY})[ \t]*=[ \t]*")
_YAML_ENTRY = re.compile(r"""( *)([^\s!&*|>{}\[\],#?:"'%@-][^:#]*?|'(?:[^']|'')*'|"(?:[^"\\]|\\.)*"):(?:[ \t]+(.*)|$)""")
_INI_SECTION = re.compile(r"\[([^]]+)\]")
_INI_OPTION = re.compile(r"([^:=]+?)\s*[:=]")
CONFIG_SUFFIXES = {".json", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf"}


@dataclass
class Config:
    locations: dict[Keys, list[Span]] = field(default_factory=dict)
    values: dict | None = None

    def add(self, keys: Keys, start: int, end: int) -> None:
        if any("\x00" in key for key in keys):
            raise ValueError("Invalid key")
        spans = self.locations.setdefault(keys, [])
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
        else:
            spans.append((start, end))

    def locate(self, keys: Keys) -> list[Span]:
        if keys in self.locations:
            return self.locations[keys]
        # A TOML inline table shares the physical declaration of its containing key.
        value = self.values
        closest: list[Span] = []
        for i, key in enumerate(keys, 1):
            if not isinstance(value, dict) or key not in value:
                return []
            value = value[key]
            closest = self.locations.get(keys[:i], closest)
        return closest


def _json(text: str) -> Config:
    config = Config()

    def mapping(i: int, parent: Keys) -> int:
        i = _WS.match(text, i + 1).end()
        if text[i:i + 1] == "}":
            return i + 1
        seen: set[str] = set()
        while True:
            start = i
            if text[i:i + 1] != '"':
                raise ValueError("Expected a JSON member")
            key, i = _JSON.raw_decode(text, i)
            i = _WS.match(text, i).end()
            if text[i:i + 1] != ":" or key in seen:
                raise ValueError("Invalid JSON member")
            seen.add(key)
            i = _WS.match(text, i + 1).end()
            keys = (*parent, key)
            if text[i:i + 1] == "{":
                i = mapping(i, keys)
            else:
                _, i = _JSON.raw_decode(text, i)
            config.add(keys, start, i)
            i = _WS.match(text, i).end()
            if text[i:i + 1] == "}":
                return i + 1
            if text[i:i + 1] != ",":
                raise ValueError("Expected a JSON separator")
            i = _WS.match(text, i + 1).end()

    start = _WS.match(text).end()
    if text[start:start + 1] != "{" or text[mapping(start, ()):].strip():
        raise ValueError("Expected a JSON object")
    return config


def _toml_value_end(text: str, start: int) -> int:
    quote = ""
    depth = 0
    i = start
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\" and quote[0] == '"':
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                if len(quote) == 3:
                    while i < len(text) and text[i] == quote[0]:
                        i += 1
                quote = ""
                continue
        elif c in {'"', "'"}:
            quote = c * 3 if text.startswith(c * 3, i) else c
            i += len(quote)
            continue
        elif c == "#":
            i = text.find("\n", i)
            if i == -1:
                return len(text)
            continue
        elif c == "\n" and depth == 0:
            return i + 1
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        i += 1
    return len(text)


def _toml_keys(raw: str) -> Keys:
    return tuple(tomllib.loads(part[0] + " = 0").popitem()[0] if part[0][0] in "\"'" else part[0]
                 for part in re.finditer(_TOML_PART, raw))


def _toml(text: str) -> Config:
    config = Config(values=tomllib.loads(text))
    table: Keys = ()
    i = 0
    while i < len(text):
        end = text.find("\n", i)
        end = end + 1 if end != -1 else len(text)
        if match := _TOML_TABLE.match(text, i, end):
            table = keys = _toml_keys(match[2])
        elif match := _TOML_ENTRY.match(text, i, end):
            keys = table + _toml_keys(match[1])
            end = _toml_value_end(text, match.end())
        else:
            keys = table
        for length in range(1, len(keys) + 1):
            config.add(keys[:length], i, end)
        i = end
    return config


def _yaml(text: str) -> Config:
    config = Config()
    # Each open mapping entry carries its original indentation and declaration.
    stack: list[tuple[int, str, int, bool]] = []
    indent_by_parent: dict[Keys, int] = {}
    seen: set[Keys] = set()
    lines = text.splitlines(keepends=True)
    offsets = list(accumulate(map(len, lines), initial=0))

    def close(end: int) -> None:
        keys = tuple(entry[1] for entry in stack)
        _, _, start, _ = stack.pop()
        config.add(keys, start, end)

    for i, raw in enumerate(lines):
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#") or (not seen and line == "---"):
            continue
        match = _YAML_ENTRY.fullmatch(line)
        if not match:
            raise ValueError("Expected a simple YAML mapping")
        indent, key, value = len(match[1]), match[2].strip(), (match[3] or "").strip()
        if key.startswith('"'):
            key = json.loads(key)
        elif key.startswith("'"):
            key = key[1:-1].replace("''", "'")
        if value and (value[0] in "!*&|>{[%@" or re.search(r":(?:\s|$)", value.split(" #", 1)[0])
                      and value[0] not in "\"'"):
            raise ValueError("Unsupported YAML value")
        while stack and indent <= stack[-1][0]:
            close(offsets[i])
        parent = tuple(entry[1] for entry in stack)
        if (not parent and indent or parent and not stack[-1][3]
                or indent_by_parent.setdefault(parent, indent) != indent or (*parent, key) in seen):
            raise ValueError("Invalid YAML mapping")
        seen.add((*parent, key))
        stack.append((indent, key, offsets[i], not value or value.startswith("#")))
    while stack:
        close(len(text))
    return config


def _ini(text: str) -> Config:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read_string(text)
    config = Config()
    section: Keys = ()
    option: Keys = ()
    indent = start = 0
    for line in text.splitlines(keepends=True):
        end = start + len(line)
        stripped = line.strip()
        if stripped and not stripped.startswith(("#", ";")):
            level = len(line) - len(line.lstrip())
            if option and level > indent:
                config.add(option, start, end)
            elif match := _INI_SECTION.match(stripped):
                section = (match[1],)
                option = ()
            elif match := _INI_OPTION.match(stripped):
                option = (*section, match[1])
                config.add(option, start, end)
                indent = level
        if section:
            config.add(section, start, end)
        start = end
    return config


def config_keys(suffix: str, text: str) -> Config:
    parser = {".json": _json, ".toml": _toml, ".yaml": _yaml, ".yml": _yaml}.get(suffix, _ini)
    try:
        return parser(text)
    except (ValueError, configparser.Error, RecursionError):
        return Config()
