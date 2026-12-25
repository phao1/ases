"""Compact, attempt-local records of information passed between contexts."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal

EventKind = Literal["load", "claim", "query", "answer"]
_RANGE = re.compile(r"(.+):(\d+)(?:-(\d+))?")
_CREDENTIAL = re.compile(r"\b(?:sk-[\w-]{6,}|Bearer[ \t]+[\w./+=-]+)", re.I)
_LOG = logging.getLogger(__name__)


def redact_credentials(text: str) -> str:
    return _CREDENTIAL.sub("[redacted]", text)


@dataclass(frozen=True)
class Address:
    location: str
    start: int | None = None
    end: int | None = None

    @classmethod
    def parse(cls, text: str) -> Address:
        if not text.startswith("symbol:") and (match := _RANGE.fullmatch(text)):
            return cls(match[1], int(match[2]), int(match[3] or match[2]))
        return cls(text)

    @classmethod
    def symbol(cls, name: str) -> Address:
        return cls(f"symbol:{name}")

    def __str__(self) -> str:
        if self.start is None:
            return self.location
        return f"{self.location}:{self.start}-{self.end if self.end is not None else self.start}"

    def overlaps(self, other: Address) -> bool:
        return self.location == other.location and (
            self.start is None or other.start is None
            or (self.start <= (other.end or other.start) and other.start <= (self.end or self.start))
        )

    def contains(self, other: Address) -> bool:
        return self.location == other.location and (
            self.start is None or (other.start is not None and self.start <= other.start
                                   and (self.end or self.start) >= (other.end or other.start))
        )


@dataclass(frozen=True)
class Claim:
    item: str
    evidence: tuple[Address, ...] = ()
    verdict: str | None = None
    polarity: str | None = None


@dataclass(frozen=True)
class HandoffEvent:
    ts: float
    run_id: str
    call_run_id: str
    step: int
    src: str
    dst: str
    kind: EventKind
    addresses: tuple[Address, ...] = ()
    claims: tuple[Claim, ...] = ()
    unseen: tuple[Address, ...] = ()
    context_address: str | None = None

    @classmethod
    def from_json(cls, line: str) -> HandoffEvent:
        data = json.loads(line)
        for key in ("addresses", "unseen"):
            data[key] = tuple(map(Address.parse, data.get(key, ())))
        data["claims"] = tuple(
            Claim(claim["item"], tuple(map(Address.parse, claim.get("evidence", ()))),
                  claim.get("verdict"), claim.get("polarity"))
            for claim in data.get("claims", ())
        )
        return cls(**data)


class HandoffRecorder:
    """Start a fresh attempt and append events safely from parallel experts."""

    def __init__(self, path: Path, run_id: str, *, redact: Callable[[str], str] | None = None) -> None:
        self.path = path
        self.run_id = run_id
        self._redact = redact
        self._lock = Lock()
        self._enabled = True
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8", newline="\n")
        except OSError:
            self._disable()

    def _disable(self) -> None:
        self._enabled = False
        _LOG.warning("Could not write handoff log for %s", self.run_id)

    def redact(self, text: str) -> str:
        if self._redact is not None:
            text = self._redact(text)
        return redact_credentials(text)

    def record(self, kind: EventKind, *, step: int, src: str, dst: str,
               call_run_id: str | None = None, ts: float | None = None,
               addresses: Iterable[Address] = (), claims: Iterable[Claim] = (),
               unseen: Iterable[Address] = (), context_address: str | None = None) -> None:
        if not self._enabled:
            return

        def locations(values: Iterable[Address]) -> list[str]:
            return list(dict.fromkeys(self.redact(str(value)) for value in values))

        data = {
            "ts": time.time() if ts is None else ts,
            "run_id": self.run_id,
            "call_run_id": call_run_id or self.run_id,
            "step": step,
            "src": src,
            "dst": dst,
            "kind": kind,
            "addresses": locations(addresses),
            "claims": [
                {"item": self.redact(claim.item)[:300], "evidence": locations(claim.evidence),
                 **({"verdict": claim.verdict} if claim.verdict is not None else {}),
                 **({"polarity": claim.polarity} if claim.polarity is not None else {})}
                for claim in dict.fromkeys(claims)
            ],
            "unseen": locations(unseen),
        }
        if context_address is not None:
            data["context_address"] = self.redact(context_address)
        line = json.dumps(data, ensure_ascii=True, separators=(",", ":")) + "\n"
        with self._lock:
            if self._enabled:
                try:
                    with self.path.open("a", encoding="utf-8", newline="\n") as stream:
                        stream.write(line)
                except OSError:
                    self._disable()


def read_events(path: Path) -> list[HandoffEvent]:
    with path.open(encoding="utf-8") as stream:
        events = []
        for line in stream:
            if line.strip():
                try:
                    events.append(HandoffEvent.from_json(line))
                except json.JSONDecodeError:
                    if line.endswith("\n"):
                        raise
        return events
