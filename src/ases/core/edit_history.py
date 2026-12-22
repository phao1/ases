"""Reuse long, already delivered source reads by address in the edit loop."""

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

    @property
    def reusable(self) -> bool:
        return self.deliveries >= 2 and not self.stale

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
    offset: int = 0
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
            if pos < self.end - 2 and read.reusable:
                read.fold = True

    def project(self, observations: list[str], offset: int) -> list[str]:
        # Once the original suffix has to slide, its prefix is changing anyway.
        # Batch eligible reads at that boundary, leaving stable prefixes alone.
        sliding = offset > self.offset
        recent = offset + len(observations) - 2
        projected = []
        for i, text in enumerate(observations, offset):
            read = self.reads.get(i)
            if read and (read.fold or (sliding and i < recent and read.reusable)):
                text = read.reference()
            projected.append(text)
        return projected

    def delivered(self, observations: list[str], offset: int) -> None:
        # A rejected or recomposed prompt must not commit a new projection.
        self.offset = offset
        self.end = offset + len(observations)
        for i, text in enumerate(observations, offset):
            if not (r := self.reads.get(i)):
                continue
            if text == r.reference():
                r.fold = True
                r.references += 1
            elif len(text) == r.length:
                r.deliveries += 1

    def telemetry(self) -> dict[str, int]:
        return {"archived_reads": sum(bool(r.references) for r in self.reads.values()),
                "archive_references": sum(r.references for r in self.reads.values()),
                "archive_rereads": self.rereads}
