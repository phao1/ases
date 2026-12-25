"""Addressed, immutable context snapshots. Residency belongs to a window, not the snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote, unquote
from uuid import uuid4

from ases import tokens
from ases.knowledge.address import Address
from ases.privacy import SecretRedactor

KINDS = frozenset("system user map tool agent skill memory obs board scratchpad think out cache summary".split())
_CTX = re.compile(r"ctx:([a-z]+)#([a-zA-Z0-9_.@%~-]+)")
_PROJECT = re.compile(
    r"(?<![\w:/])(?:sym:[\w.$/%-]+|(?:api|table|key|log):[\w./%-]+#[\w./%-]+|"
    r"[\w./%-]+(?:#[-\w./%]+|:L?\d+(?:-L?\d+)?)|[\w./%-]+\.[a-zA-Z]\w{0,12})(?![\w/])")
_CREDENTIALS = SecretRedactor(None, credential_fields=True)
_BEARER = re.compile(r"\b(?:sk-[\w-]{6,}|Bearer[ \t]+[\w./+=-]+)", re.I)


def safe_text(value: str) -> str:
    return _BEARER.sub("[REDACTED]", _CREDENTIALS.text(value))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True, slots=True)
class ContextAddress:
    kind: str
    key: str

    def __post_init__(self) -> None:
        if (self.kind not in KINDS or not isinstance(self.key, str) or not self.key
                or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in self.key)):
            raise ValueError("Invalid context address")

    def __str__(self) -> str:
        return self.format()

    def format(self) -> str:
        return f"ctx:{self.kind}#{quote(self.key, safe='@')}"

    @classmethod
    def parse(cls, value: str) -> ContextAddress:
        match = _CTX.fullmatch(value) if isinstance(value, str) else None
        if not match:
            raise ValueError("Expected ctx:kind#key")
        address = cls(match[1], unquote(match[2], errors="strict"))
        if str(address) != value:
            raise ValueError("Non-canonical context address")
        return address


def references(text: str) -> tuple[Address, ...]:
    """Hints for retention only. Never register a read or verify a claim from prose."""
    found: dict[Address, None] = {}
    for match in _PROJECT.finditer(_CTX.sub("", text)):
        try:
            found[Address.parse(match[0].rstrip("."))] = None
        except ValueError:
            continue
    return tuple(found)


def overlaps(left: Address, right: Address) -> bool:
    if left == right:
        return True
    if not left.path or left.path != right.path:
        return False
    if "file" in (left.kind, right.kind):
        return True
    return bool(left.start and right.start and left.start <= right.end and right.start <= left.end)


@dataclass(frozen=True, slots=True)
class ContextSegment:
    address: ContextAddress
    content: str
    producer: str
    refs: tuple[Address, ...] = ()
    originals: tuple[ContextAddress, ...] = ()
    priority: int = 0
    visibility: str = "window"
    tokens: int = field(init=False)
    hash: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tokens", tokens.estimate(self.content))
        object.__setattr__(self, "hash", digest(self.content))

    @property
    def kind(self) -> str:
        return self.address.kind

    def metadata(self) -> dict:
        return {"address": str(self.address), "kind": self.kind, "producer": self.producer,
                "hash": self.hash, "tokens": self.tokens, "priority": self.priority,
                "refs": [str(ref) for ref in self.refs], "originals": [str(a) for a in self.originals],
                "visibility": self.visibility}


class Archive:
    """One exclusive append-only file per attempt/request. No caller-controlled filenames."""

    def __init__(self, root: Path, redact: Callable[[str], str]) -> None:
        self.root = root / "context-segments"
        self.id = uuid4().hex
        self.redact = redact
        self.failed = False
        self._created = False

    def append(self, segment: ContextSegment, **details: object) -> None:
        if self.failed:
            return
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.is_symlink():
                raise OSError("Invalid archive")
            flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            if not self._created:
                flags |= os.O_CREAT | os.O_EXCL
            path = self.root / (self.id + ".jsonl")
            safe = safe_text(self.redact(segment.content))
            data = replace(segment, content=safe).metadata()
            data["producer"] = self.redact(data["producer"])
            data["refs"] = [safe_text(self.redact(r)) for r in data["refs"]]
            data.update(content=safe, **details)
            line = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
            with os.fdopen(os.open(path, flags, 0o600), "a", encoding="ascii") as stream:
                stream.write(line + "\n")
            self._created = True
        except (OSError, ValueError, UnicodeError):
            self.failed = True

    @staticmethod
    def read(root: Path, archive_id: str, address: str) -> dict:
        if not re.fullmatch("[0-9a-f]{32}", archive_id):
            raise ValueError("Invalid archive id")
        ContextAddress.parse(address)
        path = root / "context-segments" / (archive_id + ".jsonl")
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("Invalid archive path")
        with path.open(encoding="ascii") as stream:
            for line in stream:
                row = json.loads(line)
                if row["address"] == address:
                    if digest(row["content"]) != row["hash"]:
                        raise ValueError("Invalid segment hash")
                    return row
        raise KeyError(address)


def page_text(text: str, page: int, budget: int) -> str:
    if type(page) is not int or page < 1 or budget < 2:
        raise ValueError("Invalid context page or budget")
    # Fixed token page boundaries, including for CJK. Avoid scanning a giant suffix repeatedly.
    width = int(budget * max(1.2, tokens.CHARS_PER_TOKEN)) + 1
    start = 0
    for _ in range(page):
        if start >= len(text):
            raise ValueError("Page outside segment")
        part = tokens.truncate_to(text[start:start + width], budget, marker="")
        start += len(part)
    return part


@dataclass
class ContextSpace:
    archive: Archive | None = None
    addressed: bool = field(default_factory=lambda: os.getenv("ASES_CONTEXT_POLICY") == "addressed")
    turns: list[ContextAddress] = field(default_factory=list)
    history_index: list[ContextAddress] = field(default_factory=list)
    segments: dict[ContextAddress, ContextSegment] = field(default_factory=dict)
    resident: set[ContextAddress] = field(default_factory=set)
    pinned: set[ContextAddress] = field(default_factory=set)
    access: dict[ContextAddress, int] = field(default_factory=dict)
    hits: dict[str, int] = field(default_factory=lambda: {"original": 0, "summary": 0, "miss": 0})
    _clock: int = 0
    _pool: dict[str, str] = field(default_factory=dict)

    def put(self, kind: str, key: str, text: str, *, producer: str = "orchestrator",
            refs: Iterable[Address] = (), originals: Iterable[ContextAddress] = (),
            priority: int = 0, version: bool = False, visibility: str = "window") -> ContextSegment:
        fingerprint = digest(text)
        address = ContextAddress(kind, key + ("@" + fingerprint[:16] if version else ""))
        if old := self.segments.get(address):
            if old.content != text:
                raise ValueError("Cannot overwrite an immutable context segment")
            return old
        text = self._pool.setdefault(fingerprint, text)
        item = ContextSegment(address, text, producer, tuple(dict.fromkeys(refs)), tuple(originals),
                              priority, visibility)
        self.segments[address] = item
        self.touch(address)
        if self.archive:
            self.archive.append(item)
        return item

    def touch(self, address: ContextAddress) -> None:
        self._clock += 1
        self.access[address] = self._clock

    def dependencies(self, text: str) -> set[ContextAddress]:
        refs = set(references(text))
        explicit = {m[0].rstrip(".") for m in _CTX.finditer(text)}
        linked = {a for a in self.segments if str(a) in explicit}
        stack = list(linked)
        while stack:
            segment = self.segments[stack.pop()]
            for parent in segment.originals:
                if parent not in linked and parent in self.segments:
                    stack.append(parent)
                    linked.add(parent)
        return linked | {a for a, s in self.segments.items()
                         if any(overlaps(r, wanted) for r in s.refs for wanted in refs)}

    def rank(self, address: ContextAddress) -> tuple[bool, int, int]:
        return (address in self.pinned, self.segments[address].priority, self.access[address])

    def select(self, addresses: list[ContextAddress], limit: int) -> list[int]:
        ranked = sorted(range(len(addresses)), key=lambda i: self.rank(addresses[i]), reverse=True)
        return sorted(i for n, i in enumerate(ranked) if n < limit or addresses[i] in self.pinned)

    def resolve(self, value: str, *, page: int | None = None, budget: int = 512) -> str:
        try:
            address = ContextAddress.parse(value)
            segment = self.segments[address]
            if segment.visibility == "audit" or segment.kind == "think":
                raise KeyError(value)
            if page is None:
                links = " ".join(str(a) for a in segment.originals)
                result = tokens.truncate_to(f"{address} ({segment.tokens} tokens) {links}\n{segment.content}", budget)
            else:
                result = page_text(segment.content, page, budget)
        except (KeyError, ValueError):
            self.hits["miss"] += 1
            raise ValueError("Unknown or unavailable context address/page") from None
        self.touch(address)
        self.hits["summary" if page is None or segment.kind == "summary" else "original"] += 1
        return result

    def compact(self, key: str, addresses: list[ContextAddress], budget: int) -> ContextSegment:
        if (not addresses or budget < 1 or self.pinned.intersection(addresses)
                or any(self.pinned.intersection(self.segments[a].originals) for a in addresses)):
            raise ValueError("Cannot compact this selection")
        sources = [self.segments[a] for a in addresses]
        if any(s.visibility == "audit" or s.kind == "think" for s in sources):
            raise ValueError("Audit-only segment")
        share = max(1, budget // len(sources))
        text = "\n".join(tokens.truncate_to(s.content, share, marker="…") for s in sources)
        summary = self.put("summary", key, tokens.truncate_to(text, budget), originals=addresses,
                           refs=(ref for s in sources for ref in s.refs))
        self.resident.difference_update(addresses)
        self.resident.add(summary.address)
        return summary

    def fork(self, addresses: Iterable[ContextAddress]) -> ContextSpace:
        """Explicit migration. Share immutable snapshots and their ancestry, never mutable state."""
        child = ContextSpace(addressed=self.addressed, _pool=self._pool)

        def copy(a: ContextAddress) -> None:
            if a in child.segments:
                return
            item = self.segments[a]
            if item.visibility == "audit" or a.kind == "think":
                raise ValueError("Audit-only segment")
            child.segments[a] = item
            child.access[a] = self.access[a]
            for parent in item.originals:
                copy(parent)

        for a in addresses:
            copy(a)
            child.resident.add(a)
        child.pinned = self.pinned & child.resident
        child._clock = self._clock
        return child

    def account(self) -> dict:
        return {"working_tokens": sum(self.segments[a].tokens for a in self.resident),
                "archived_tokens": sum(s.tokens for a, s in self.segments.items() if a not in self.resident),
                "pinned": sorted(map(str, self.pinned)), "hits": dict(self.hits),
                "archive_id": self.archive.id if self.archive else None,
                "archive_failed": bool(self.archive and self.archive.failed)}
