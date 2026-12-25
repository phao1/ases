"""Canonical addresses in a repository's virtual context."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote

IndexProfile = Literal["code", "knowledge"]
PROFILES = ("code", "knowledge")
AddressKind = Literal["file", "lines", "heading", "symbol", "key", "api", "table", "log"]
_LINE_RANGE_TOLERANT = re.compile(r"L?\s*0*([0-9]+)\s*(?:-\s*L?\s*0*([0-9]+))?")
_LOG_RANGE = re.compile(r"L([1-9][0-9]*)-L([1-9][0-9]*)")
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
        if self.kind == "lines" or self.kind == "log" and not self.parts:
            if type(self.start) is not int or type(self.end) is not int or not 1 <= self.start <= self.end or self.parts:
                raise ValueError("Expected a positive, ascending line range")
        elif self.start or self.end:
            raise ValueError("Unexpected line numbers")
        if any("\x00" in part or (not part and self.kind != "key") for part in self.parts):
            raise ValueError("Invalid address fragment")
        if self.kind in {"heading", "key", "table"}:
            if not self.parts:
                raise ValueError("Expected an address fragment")
        elif self.kind == "api":
            if not (len(self.parts) == 1 and not self.parts[0].startswith(("schema/", "message/"))
                    or len(self.parts) == 2 and self.parts[0] in {"schema", "message"}):
                raise ValueError("Invalid interface fragment")
        elif self.kind == "log":
            if self.parts and self.parts != ("summary",) and not (
                len(self.parts) == 2 and self.parts[0] == "template" and re.fullmatch(r"[1-9][0-9]*", self.parts[1])
            ):
                raise ValueError("Expected a log line range, summary or template number")
        elif self.parts or self.kind not in {"file", "lines"}:
            raise ValueError("Invalid address kind")

    @classmethod
    def parse(cls, value: str) -> Address:
        """Parse and normalise a possibly near-miss address into canonical form.

        Surrounding whitespace, prefix case, line-range spelling variants and
        percent-encoded paths are normalised; the returned address satisfies
        ``parse(address.format()) == address``.
        """
        if not isinstance(value, str):
            raise ValueError("Address must be a string")
        text = value.strip()
        if text.lower().startswith("ctx:"):
            raise ValueError("Context addresses are not project sources")
        head = text.split(":", 1)[0].lower() if ":" in text else ""
        if head == "sym":
            symbol = unquote(text[len(text.split(":", 1)[0]) + 1:].strip(), errors="strict")
            return cls("symbol", symbol=symbol)
        if head in {"key", "api", "table", "log"}:
            _, _, rest = text.partition(":")
            path, sep, fragment = rest.partition("#")
            if not sep:
                raise ValueError(f"Expected {head}:path#fragment")
            path = unquote(path, errors="strict")
            if head == "log":
                match = _LOG_RANGE.fullmatch(fragment)
                if match:
                    return cls("log", path, start=int(match[1]), end=int(match[2]))
            if head == "key" and any(part == "" for part in fragment.split(".")):
                raise ValueError("Invalid key fragment")
            delimiter = "." if head in {"key", "table"} else "/"
            raw = ([fragment] if head == "api" and not fragment.startswith(("schema/", "message/"))
                   else fragment.split(delimiter))
            parts = tuple("" if head == "key" and part == "%00" else unquote(part, errors="strict")
                          for part in raw)
            return cls(head, path, parts)
        if "#" in text:
            path, _, fragment = text.partition("#")
            return cls("heading", unquote(path, errors="strict"),
                       tuple(unquote(part, errors="strict") for part in fragment.split("/")))
        if ":" in text:
            path, _, lines = text.partition(":")
            match = _LINE_RANGE_TOLERANT.fullmatch(lines.strip())
            if not match:
                raise ValueError("Expected path:Lstart-end")
            start = int(match[1])
            end = int(match[2]) if match[2] is not None else start
            return cls("lines", unquote(path, errors="strict"), start=start, end=end)
        return cls("file", unquote(text, errors="strict"))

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
            case "table":
                return "table:" + path + "#" + ".".join(_escape(part, ".") for part in self.parts)
            case "api":
                fragment = (_escape(self.parts[0]) if len(self.parts) == 1
                            else "/".join(_escape(part, "/") for part in self.parts))
                return "api:" + path + "#" + fragment
            case "log":
                fragment = "/".join(self.parts) if self.parts else f"L{self.start}-L{self.end}"
                return f"log:{path}#{fragment}"
            case _:
                return path

    def __str__(self) -> str:
        return self.format()
