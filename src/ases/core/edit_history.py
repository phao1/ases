"""Keep addresses for long, already delivered source reads across reasoning recovery."""

import json
from dataclasses import dataclass, field

from ases import tokens
from ases.core.handoff import Address


@dataclass
class _Read:
    span: Address
    length: int
    deliveries: int = 0
    fold: bool = False
    stale: bool = False
    references: int = 0

    def reference(self) -> str:
        status = "file changed since this read" if self.stale else "previously shown"
        path = json.dumps(self.span.location, ensure_ascii=False)
        return (f"[Earlier source omitted, {status}. To inspect current lines use Read "
                f"file={path} start_line={self.span.start} end_line={self.span.end}.]")


@dataclass
class ReadHistory:
    # Positions are absolute observation indices. Never replace the trace, tool
    # exchange or original text used for source attribution.
    reads: dict[int, _Read] = field(default_factory=dict)
    end: int = 0
    rereads: int = 0

    def observe(self, position: int, spans: tuple[Address, ...], text: str) -> None:
        if any(r.references and not r.stale and any(r.span.overlaps(s) for s in spans)
               for r in self.reads.values()):
            self.rereads += 1
        if len(spans) != 1 or tokens.estimate(text) < 1024:
            return
        span = spans[0]
        if span.start and span.end and not span.location.startswith("log:") and len(span.location) <= 256:
            self.reads[position] = _Read(span, len(text))

    def changed(self, paths: set[str]) -> None:
        for read in self.reads.values():
            if read.span.location in paths:
                read.stale = True

    def cutoff(self) -> None:
        # Preserve the last two observations that also anchor the short retry.
        for pos, read in self.reads.items():
            if pos < self.end - 2 and read.deliveries >= 2 and not read.stale:
                read.fold = True

    def project(self, observations: list[str], offset: int) -> list[str]:
        return [r.reference() if (r := self.reads.get(i)) and r.fold else text
                for i, text in enumerate(observations, offset)]

    def delivered(self, observations: list[str], offset: int, indices: list[int] | None = None) -> None:
        self.end = max(indices) + 1 if indices else offset + len(observations)
        positions = indices if indices is not None else range(offset, self.end)
        for i, text in zip(positions, observations, strict=True):
            if not (r := self.reads.get(i)):
                continue
            if r.fold and text == r.reference():
                r.references += 1
            elif len(text) == r.length:
                r.deliveries += 1

    def telemetry(self) -> dict[str, int]:
        return {"archived_reads": sum(bool(r.references) for r in self.reads.values()),
                "archive_references": sum(r.references for r in self.reads.values()),
                "archive_rereads": self.rereads}
