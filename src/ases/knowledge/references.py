"""Resolve textual mentions against indexed paths, headings and code symbols."""

import ast
import posixpath
import re
from collections.abc import Iterable, Iterator
from urllib.parse import unquote

from .address import Address
from .headings import slug
from .logs import is_log
from .sql import SQL_LINE, SQL_WORD, sql_relations

_EXPLICIT = re.compile(
    r"\[[^]\n]*\]\([ \t]*(?P<inline><[^>\n]+>|(?:[^()\s]|\([^()\n]*\))+)[^\n)]*\)"
    r"|(?:^[ \t]*\[[^]\n]+\]:[ \t]*)(?P<definition><[^>\n]+>|\S+)"
    r"|(?P<role>:(?:ref|doc):)?(?P<ticks>\x60+)(?P<code>[^\x60\n]+)(?P=ticks)",
    re.MULTILINE,
)
_MENTION = re.compile(r"(?:sym:|key:|api:|table:|log:)?[\w%./#~-]+(?::L\d+-\d+)?")
_OPERATION = re.compile(r"""api:[\w%./~-]+#[A-Z]+ /[^\s"'<>\x60,;]*""")
_RST_LINK = re.compile(r".*<([^<>]+)>$")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_STRING = re.compile(r'''(?:"""[\s\S]*?"""|"""|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\x60[^\x60]*\x60)''')
_STRUCTURED = ("api:", "table:", "log:")
_SQL_BLOCK_END = re.compile(r"\n[ \t]*(?:\n|\x60{3}|~{3})")
_PROTO_MODULE = re.compile(r"\b\w+_pb2(?:_grpc)?\b")
_ROUTE_PARAM = re.compile(r"\{[^{}]*\}")


def _python_literals(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)


class References:
    def __init__(self, files: Iterable[str], symbols: Iterable[str]) -> None:
        self.paths = {path: str(Address("file", path)) for path in files}
        self.symbols = {symbol: str(Address("symbol", symbol=symbol)) for symbol in symbols}
        self.aliases: dict[str, str] = {}
        self.anchors: dict[tuple[str, str], str] = {}
        self.rst_labels: dict[str, str] = {}
        self.addresses = {address: path for path, address in self.paths.items()}
        self.structured_paths: set[str] = set()
        self.literals: dict[str, str] = {}
        self.proto_modules: dict[str, str] = {}
        self.tables: dict[tuple[str, ...], str] = {}
        for name, address in self.symbols.items():
            parts = name.split(".")
            for count in (1, 2):
                alias = ".".join(parts[-count:])
                self.aliases[alias] = address if self.aliases.get(alias, address) == address else ""

    def add_label(self, label: str, address: str) -> None:
        name = slug(label)
        self.rst_labels[name] = address if self.rst_labels.get(name, address) == address else ""

    def register_file(self, path: str) -> None:
        self.structured_paths.add(path)
        self._add_literal(posixpath.basename(path), self.paths[path])
        if path.lower().endswith(".proto"):
            name = posixpath.basename(path)[:-6].replace("-", "_") + "_pb2"
            target = self.paths[path]
            for module in (name, name + "_grpc"):
                self.proto_modules[module] = target if self.proto_modules.get(module, target) == target else ""

    def _add_literal(self, name: str, address: str) -> None:
        prior = self.literals.get(name, address)
        if prior == address:
            self.literals[name] = address
        elif self.addresses.get(prior) == (path := self.addresses[address]):
            self.literals[name] = self.paths[path]
        else:
            self.literals[name] = ""

    def register(self, address: Address, kind: str) -> None:
        value = str(address)
        self.addresses[value] = address.path
        if kind in {"table", "view"} and len(address.parts[-1]) >= 5:
            full = tuple(part.casefold() for part in address.parts)
            for name in {full, full[-1:]}:
                self.tables[name] = value if self.tables.get(name, value) == value else ""
        if kind in {"operation", "RPC"}:
            name = address.parts[0]
            if kind == "operation":
                name = name.partition(" ")[2]
            if name and name != "/":
                self._add_literal(name, value)
                if kind == "operation" and (pattern := _ROUTE_PARAM.sub("{}", name)) != name:
                    self._add_literal(pattern, value)

    def _match(self, path: str, target: str, *, explicit: bool, link: bool) -> str | None:
        if not target or target.startswith("//"):
            return None
        if target in self.addresses and (not link or target.startswith(("sym:", "key:", *_STRUCTURED))):
            return target
        if target.startswith("sym:"):
            return self.symbols.get(target[4:])
        if target.startswith("log:"):
            try:
                address = Address.parse(target)
            except ValueError:
                return None
            if address.start and address.path in self.structured_paths and is_log(address.path):
                self.addresses[target] = address.path
                return target
        if ":L" in target:
            try:
                address = Address.parse(target)
            except ValueError:
                pass
            else:
                if address.kind == "lines" and address.path in self.paths:
                    self.addresses[target] = address.path
                    return target
        if _SCHEME.match(target):
            return None
        name, sep, fragment = target.partition("#")
        name, fragment = unquote(name), unquote(fragment)
        if link or sep or "/" in name or name in self.paths:
            relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
            choices = (relative, name) if link else (name, relative)
            for file in choices if name else (path,):
                if file in self.paths:
                    if not sep:
                        return self.paths[file]
                    return self.anchors.get((file, fragment)) or self.anchors.get((file, slug(fragment)))
        if not link:
            return self.symbols.get(target) or (self.aliases.get(target) if explicit or "." in target else None)
        return None

    def _table_refs(self, text: str) -> Iterator[str]:
        if self.tables:
            for name in sql_relations(text):
                if target := self.tables.get(tuple(part.casefold() for part in name)):
                    yield target

    def find_code(self, path: str, text: str) -> list[str]:
        if not self.structured_paths:
            return []
        strings = (match[0].strip("\"'\x60") for match in _STRING.finditer(text))
        if path.endswith(".py") and self.tables and SQL_WORD.search(text):
            try:
                tree = ast.parse(text)
            except (SyntaxError, RecursionError, ValueError):
                pass
            else:
                strings = _python_literals(tree)
        found: dict[str, None] = {}
        if self.proto_modules and path.endswith(".py"):
            for match in _PROTO_MODULE.finditer(text):
                if target := self.proto_modules.get(match[0]):
                    found[target] = None
        for literal in strings:
            value = literal.strip()
            target = self.literals.get(value)
            if target is None and value.startswith("/"):
                target = self.literals.get(_ROUTE_PARAM.sub("{}", value))
            target = target or self._match(path, value, explicit=True, link=False)
            if target and (target.startswith(_STRUCTURED) or self.addresses.get(target) in self.structured_paths):
                found[target] = None
            found.update(dict.fromkeys(self._table_refs(value)))
        return list(found)

    def find(self, path: str, text: str) -> list[str]:
        found: dict[str, None] = {}

        def scan(fragment: str, explicit: bool = False) -> None:
            if "api:" in fragment:
                for match in _OPERATION.finditer(fragment):
                    if address := self._match(path, match[0].rstrip(".)"), explicit=explicit, link=False):
                        found[address] = None
            for match in _MENTION.finditer(fragment):
                if address := self._match(path, match[0].rstrip("."), explicit=explicit, link=False):
                    found[address] = None

        start = 0
        gaps = []
        for match in _EXPLICIT.finditer(text):
            gaps.append((start, match.start()))
            start = match.end()
            code = match["code"]
            rst_link = _RST_LINK.fullmatch(code.strip()) if code else None
            target = (match["inline"] or match["definition"] or (rst_link[1] if rst_link else code)).strip().strip("<>")
            link = not code or rst_link is not None
            if match["role"] == ":ref:":
                address = self.rst_labels.get(slug(target)) or self._match(path, target, explicit=True, link=True)
            elif match["role"] == ":doc:":
                address = self._match(path, target, explicit=True, link=True) or self._match(
                    path, target + ".rst", explicit=True, link=True)
            else:
                address = self._match(path, target, explicit=True, link=link)
                if not address and code and not link:
                    address = self.literals.get(target)
            if address:
                found[address] = None
            elif not link and not match["role"]:
                scan(target, explicit=True)
                found.update(dict.fromkeys(self._table_refs(target)))
        gaps.append((start, len(text)))
        for first, last in gaps:
            scan(text[first:last])
        if self.tables:
            for block in _SQL_BLOCK_END.split(text):
                if match := SQL_LINE.search(block):
                    found.update(dict.fromkeys(self._table_refs(block[match.start():])))
        return list(found)
