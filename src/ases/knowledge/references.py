"""Resolve textual mentions against indexed paths, headings and Python symbols."""

import posixpath
import re
from collections.abc import Iterable
from urllib.parse import unquote

from .address import Address
from .headings import slug

_EXPLICIT = re.compile(
    r"\[[^]\n]*\]\([ \t]*(?P<inline><[^>\n]+>|(?:[^()\s]|\([^()\n]*\))+)[^\n)]*\)"
    r"|(?:^[ \t]*\[[^]\n]+\]:[ \t]*)(?P<definition><[^>\n]+>|\S+)"
    r"|(?P<role>:(?:ref|doc):)?(?P<ticks>\x60+)(?P<code>[^\x60\n]+)(?P=ticks)",
    re.MULTILINE,
)
_MENTION = re.compile(r"(?:sym:|key:)?[\w%./#~-]+(?::L\d+-\d+)?")
_RST_LINK = re.compile(r".*<([^<>]+)>$")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)


class References:
    def __init__(self, files: Iterable[str], symbols: Iterable[str]) -> None:
        self.paths = {path: str(Address("file", path)) for path in files}
        self.symbols = {symbol: str(Address("symbol", symbol=symbol)) for symbol in symbols}
        self.aliases: dict[str, str] = {}
        self.anchors: dict[tuple[str, str], str] = {}
        self.rst_labels: dict[str, str] = {}
        self.addresses = {address: path for path, address in self.paths.items()}
        for name, address in self.symbols.items():
            parts = name.split(".")
            for count in (1, 2):
                alias = ".".join(parts[-count:])
                self.aliases[alias] = address if self.aliases.get(alias, address) == address else ""

    def add_label(self, label: str, address: str) -> None:
        name = slug(label)
        self.rst_labels[name] = address if self.rst_labels.get(name, address) == address else ""

    def _match(self, path: str, target: str, *, explicit: bool, link: bool) -> str | None:
        if not target or target.startswith("//"):
            return None
        if target in self.addresses and (not link or target.startswith(("sym:", "key:"))):
            return target
        if target.startswith("sym:"):
            return self.symbols.get(target[4:])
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

    def find(self, path: str, text: str) -> list[str]:
        found: dict[str, None] = {}

        def scan(fragment: str, explicit: bool = False) -> None:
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
            if address:
                found[address] = None
            elif not link and not match["role"]:
                scan(target, explicit=True)
        gaps.append((start, len(text)))
        for first, last in gaps:
            scan(text[first:last])
        return list(found)
