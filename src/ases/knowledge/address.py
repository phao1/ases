"""Canonical addresses in a repository's virtual context."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote

IndexProfile = Literal["code", "knowledge"]
PROFILES = ("code", "knowledge")
AddressKind = Literal["file", "lines", "heading", "symbol", "key"]
_LINE_RANGE = re.compile(r"L([1-9][0-9]*)-([1-9][0-9]*)")
_ESCAPE = {
    "": re.compile(r"[%#:\\\x00-\x1f\x7f]"),
    ".": re.compile(r"[%#:\\.\x00-\x1f\x7f]"),
    "/": re.compile(r"[%#:\\/\x00-\x1f\x7f]"),
}


def _escape(value: str, extra: str = "") -> str:
    return _ESCAPE[extra].sub(lambda match: f"%{ord(match[0]):02X}", value)


@dataclass(frozen=True, slots=True)
class Address:
    kind: AddressKind
    path: str = ""
    parts: tuple[str, ...] = ()
    start: int = 0
    end: int = 0
    symbol: str = ""

    def __post_init__(self) -> None:
        if self.kind == "symbol":
            if not self.symbol or self.path or self.parts or self.start or self.end or "\x00" in self.symbol:
                raise ValueError("Invalid symbol address")
            return
        if (self.symbol or "\\" in self.path or "\x00" in self.path
                or any(part in {"", ".", ".."} for part in self.path.split("/"))):
            raise ValueError("Expected a repository-relative POSIX path")
        if self.kind == "lines":
            if type(self.start) is not int or type(self.end) is not int or not 1 <= self.start <= self.end or self.parts:
                raise ValueError("Expected a positive, ascending line range")
        elif self.start or self.end:
            raise ValueError("Unexpected line numbers")
        if self.kind in {"heading", "key"}:
            if not self.parts or any("\x00" in p or (not p and self.kind == "heading") for p in self.parts):
                raise ValueError("Invalid heading or key path")
        elif self.parts or self.kind not in {"file", "lines"}:
            raise ValueError("Invalid address kind")

    @classmethod
    def parse(cls, value: str) -> Address:
        if not isinstance(value, str):
            raise ValueError("Address must be a string")
        if value.startswith("sym:"):
            address = cls("symbol", symbol=unquote(value[4:], errors="strict"))
        elif value.startswith("key:"):
            path, sep, keys = value[4:].partition("#")
            if not sep:
                raise ValueError("Expected key:path#key")
            parts = tuple("" if p == "%00" else unquote(p, errors="strict") for p in keys.split("."))
            address = cls("key", unquote(path, errors="strict"), parts)
        elif "#" in value:
            path, _, fragment = value.partition("#")
            address = cls("heading", unquote(path, errors="strict"),
                          tuple(unquote(p, errors="strict") for p in fragment.split("/")))
        elif ":" in value:
            path, _, lines = value.partition(":")
            match = _LINE_RANGE.fullmatch(lines)
            if not match:
                raise ValueError("Expected path:Lstart-end")
            address = cls("lines", unquote(path, errors="strict"), start=int(match[1]), end=int(match[2]))
        else:
            address = cls("file", unquote(value, errors="strict"))
        if address.format() != value:
            raise ValueError("Address is not in canonical form")
        return address

    def format(self) -> str:
        path = _escape(self.path)
        match self.kind:
            case "symbol":
                return "sym:" + _escape(self.symbol)
            case "lines":
                return f"{path}:L{self.start}-{self.end}"
            case "heading":
                return path + "#" + "/".join(_escape(part, "/") for part in self.parts)
            case "key":
                return "key:" + path + "#" + ".".join(_escape(part, ".") or "%00" for part in self.parts)
            case _:
                return path

    def __str__(self) -> str:
        return self.format()
