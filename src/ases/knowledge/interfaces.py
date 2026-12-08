"""Find OpenAPI operations and schemas, and protobuf RPCs and messages."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

from .definitions import Declaration, declaration_span
from .settings import _json
from .yaml_blocks import yaml_mapping

_OPENAPI = re.compile(r"""^[ ]*(?:"(?:openapi|swagger)"|'(?:openapi|swagger)'|openapi|swagger)\s*:""", re.M)
_JSON_OPENAPI = re.compile(r'"(?:openapi|swagger)"\s*:')
_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace", "connect"})
_PROTO_TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[A-Za-z_]\w*|[{};]"""
)
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")


def _openapi(suffix: str, text: str) -> list[Declaration] | None:
    try:
        if suffix == ".json":
            if not _JSON_OPENAPI.search(text):
                return None
            root = json.loads(text)
            if not isinstance(root, dict) or not {"openapi", "swagger"} & root.keys():
                return None
            locations = _json(text).locations
        else:
            if not _OPENAPI.search(text):
                return None
            mapping = yaml_mapping(text)
            if not {"openapi", "swagger"} & mapping.keys():
                return None
            locations = {}
            pending = [((), mapping)]
            while pending:
                parent, members = pending.pop()
                for name, block in members.items():
                    key = (*parent, name)
                    locations[key] = [block.span]
                    if children := block.members():
                        pending.append((key, children))
    except (ValueError, RecursionError):
        return []

    result = []
    for path, spans in locations.items():
        if (len(path) == 3 and path[0] == "paths" and path[1].startswith("/")
                and path[2].lower() in _METHODS):
            result.append(Declaration((f"{path[2].upper()} {path[1]}",), "operation", tuple(spans)))
        if ((len(path) == 3 and path[:2] == ("components", "schemas")
             or len(path) == 2 and path[0] == "definitions") and path[-1]):
            result.append(Declaration(("schema", path[-1]), "schema", tuple(spans)))
    # Preserve file order across operations and schemas.
    return sorted(result, key=lambda entry: entry.spans[0])


def _protobuf(text: str) -> list[Declaration]:
    stream = [match for match in _PROTO_TOKEN.finditer(text) if not match["comment"]]
    values = [match[0] for match in stream]
    braces: dict[int, int] = {}
    stack = []
    for i, token in enumerate(values):
        if token == "{":
            stack.append(i)
        elif token == "}" and stack:
            braces[stack.pop()] = i
    if stack or values.count("}") != len(braces):
        return []

    def declaration(parts: tuple[str, ...], kind: str, i: int, end: int) -> Declaration:
        return Declaration(parts, kind, (declaration_span(text, stream[i].start(), stream[end].end()),))

    def walk(start: int, end: int, parent: str = "", *, service: bool = False) -> Iterator[Declaration]:
        i = start
        while i < end:
            token = values[i]
            if token == "{":
                i = braces[i] + 1
                continue
            if i + 2 < end and _IDENTIFIER.fullmatch(values[i + 1]):
                name = values[i + 1]
                if service and token == "rpc":
                    stop = i + 2
                    while stop < end and values[stop] not in {"{", ";"}:
                        stop += 1
                    if stop < end:
                        stop = braces.get(stop, stop)
                        yield declaration((f"{parent}.{name}",), "RPC", i, stop)
                        i = stop + 1
                        continue
                if token in {"message", "service"} and i + 2 in braces:
                    stop = braces[i + 2]
                    qualified = f"{parent}.{name}" if parent else name
                    if token == "message":
                        yield declaration(("message", qualified), "message", i, stop)
                    yield from walk(i + 3, stop, qualified, service=token == "service")
                    i = stop + 1
                    continue
            i += 1

    try:
        return list(walk(0, len(values)))
    except RecursionError:
        return []


def interface_declarations(path: str, text: str) -> list[Declaration] | None:
    """Return None for a regular file and an empty list for an unsupported definition."""
    suffix = Path(path).suffix.lower()
    if suffix in {".json", ".yaml", ".yml"}:
        return _openapi(suffix, text)
    if suffix == ".proto":
        return _protobuf(text)
    return None
