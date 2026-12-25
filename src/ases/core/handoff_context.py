"""Code-context adapter for the handoff recorder."""

from __future__ import annotations

import re
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ases.core.context_sources import log_address
from ases.core.handoff import Address, Claim, HandoffRecorder
from ases.knowledge.spans import merge_spans

if TYPE_CHECKING:
    from ases.core.protocol_run import ToolResult

FINAL_CONTEXT = "orchestrator:final"
_CITATION = re.compile(
    r"(?<![\w./-])((?:[\w./-]+/)?[\w.-]+\.[\w-]+)(?::\s*L?|\s+lines?\s+)"
    r"([1-9]\d{0,8})(?:\s*[-–]\s*L?([1-9]\d{0,8}))?\b"
)
_CITED_SYMBOL = re.compile(r"(?<![\w./-])symbol:([^\W\d]\w*(?:\.[^\W\d]\w*)+)")
_SYMBOL_HEADER = re.compile(r"# (\S+) {2}\((.+):(\d+)-(\d+)\)")
_GREP_HIT = re.compile(r"(.+?):([1-9]\d*):(?: |$)")
_SWEEP_ROW = re.compile(r"^- (.+?) \([^()\n]*\) — (.*)$", re.MULTILINE)
_HUNK = re.compile(r"^@@ .* \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_LIST_ITEM = re.compile(r"[^\W\d]\w*(?:\.[^\W\d]\w*)+")
_LIST_DELIMITER = re.compile(r"""[\s,\[\](){}'"`*]+""")


def citations(text: str) -> tuple[Address, ...]:
    lines = (Address(file, int(start), int(end or start)) for file, start, end in _CITATION.findall(text))
    return tuple(dict.fromkeys((*lines, *map(Address.symbol, _CITED_SYMBOL.findall(text)))))


def evidence_addresses(values: object) -> tuple[Address, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    addresses = []
    for value in values:
        if not isinstance(value, str):
            continue
        cited = citations(value)
        if cited:
            addresses.extend(cited)
        elif value.startswith(("key:", "sym:")) or "#" in value:
            try:
                addresses.append(log_address(value))
            except ValueError:
                pass
    return tuple(dict.fromkeys(addresses))


def text_claims(text: str, evidence: tuple[Address, ...] = ()) -> tuple[Claim, ...]:
    # Keep identities later in a model response even when an individual claim needs a cap.
    return tuple(Claim(part, tuple(dict.fromkeys((*citations(part), *evidence))), "prose")
                 for line in text.splitlines() if line.strip()
                 for part in textwrap.wrap(line, width=300, break_on_hyphens=False))


def expert_answer_claims(text: str, evidence: tuple[Address, ...]) -> tuple[Claim, ...]:
    items = [item.rstrip(".") for item in _LIST_DELIMITER.split(text.strip()) if item]
    if items and all(_LIST_ITEM.fullmatch(item) for item in items):
        return tuple(Claim(item, evidence, "candidate") for item in items)
    return text_claims(text, evidence)


def complete_lines(text: str) -> list[str]:
    prefix, truncated, _ = text.partition("\n[...truncated]")
    lines = prefix.splitlines()
    if truncated and lines and not prefix.endswith("\n"):
        lines.pop()
    return lines


def source_addresses(action: str, text: str) -> tuple[Address, ...]:
    """Read only lines represented in the actual tool observation."""
    lines = complete_lines(text)
    if not lines:
        return ()
    if action == "grep":
        return tuple(Address(match[1], int(match[2]), int(match[2]))
                     for line in lines if (match := _GREP_HIT.match(line)))
    if action == "read_symbol" and (match := _SYMBOL_HEADER.fullmatch(lines[0])):
        start, end = int(match[3]), int(match[4])
        visible_end = min(end, start + len(lines) - 2)
        if visible_end >= start:
            return Address.symbol(match[1]), Address(match[2], start, visible_end)
    if action == "read_file" and lines[0].startswith("# "):
        numbers = [int(line.partition(":")[0]) for line in lines[1:]
                   if re.match(r"^[1-9]\d*:", line)]
        if numbers:
            return (Address(lines[0][2:].removeprefix("./"), numbers[0], numbers[-1]),)
    if ((action == "list_regions" and lines[0].startswith("Region directory page "))
            or (action == "list_files" and lines[0].startswith("Files matching "))):
        return (Address("map"),)
    return ()


def sweep_claims(text: str) -> tuple[Claim, ...]:
    candidates = text.partition("\nCandidates:")[2]
    return tuple(Claim(name, citations(evidence), "retained")
                 for name, evidence in _SWEEP_ROW.findall(candidates))


def worker_claims(text: str) -> tuple[Claim, ...]:
    summary, marker, diff = text.partition("\nDiff of ")
    file, _, body = diff.partition(":\n")
    ranges = []
    if marker:
        for start, count in _HUNK.findall(body):
            first, length = int(start), int(count or 1)
            if first and length:
                ranges.append(Address(file, first, first + length - 1))
    evidence = tuple(ranges)
    claims = text_claims(summary.partition(": ")[2], evidence or ((Address(file),) if marker else ()))
    return claims or ((Claim(file, evidence, "edited"),) if evidence else ())


@dataclass
class PromptView:
    """The selected observations and scratchpad selected by the prompt budget."""

    observations: list[str] = field(default_factory=list)
    offset: int = 0
    scratchpad: str = ""
    has_map: bool = False
    board_claims: list[Claim] = field(default_factory=list)
    positions: tuple[int, ...] = ()
    recalled: int | None = None
    under_pressure: bool = False

    def indexed(self) -> Iterator[tuple[int, str]]:
        if self.positions:
            return zip(self.positions, self.observations, strict=True)
        return enumerate(self.observations, self.offset)


@dataclass
class _Observation:
    action: str
    heading: str
    loaded: set[Address] = field(default_factory=set)
    source: ToolResult | None = None
    delivered: int = 0

    def claims(self, text: str) -> tuple[Claim, ...]:
        body = text.removeprefix(self.heading)
        if self.action == "sweep":
            return sweep_claims(body)
        if self.action == "delegate":
            return worker_claims(body)
        if self.action == "ask_region" and body.startswith("Expert "):
            answer, _, rest = body.partition("\nEvidence: ")
            evidence, _, rest = rest.partition("\nOutside dependencies: ")
            dependencies = rest.split("\n", 1)[0]
            return (*expert_answer_claims(answer.partition(": ")[2], evidence_addresses(evidence.split(", "))),
                    *(Claim(name, verdict="dependency") for name in _LIST_DELIMITER.split(dependencies)
                      if _LIST_ITEM.fullmatch(name)))
        return ()


@dataclass
class OrchestratorHandoff:
    recorder: HandoffRecorder
    has_regions: bool = False
    observations: dict[int, _Observation] = field(default_factory=dict)
    seen_directories: set[str] = field(default_factory=set)

    def observe(self, position: int, action: str, heading: str, source: ToolResult | None = None) -> None:
        if action in {"read", "read_symbol", "read_file", "grep", "list_regions", "list_files",
                      "ask_region", "sweep", "delegate"}:
            self.observations[position] = _Observation(action, heading, source=source)

    def prompt(self, view: PromptView, step: int, ts: float) -> None:
        directories = (["map"] if view.has_map else []) + (["regions"] if self.has_regions else [])
        for name in directories:
            if name not in self.seen_directories:
                self.recorder.record("load", step=step, ts=ts, src=f"index:{name}", dst="orchestrator",
                                     addresses=(Address("map"),))
                self.seen_directories.add(name)
        for i, text in view.indexed():
            if (obs := self.observations.get(i)) is None or not text.startswith(obs.heading):
                continue
            body = text[len(obs.heading):]
            if obs.source is None:
                addresses = source_addresses(obs.action, body)
            elif obs.source.grep is not None:
                hits = obs.source.grep.delivered(body, obs.delivered)
                if hits:
                    obs.delivered = hits[-1][0]
                addresses = tuple(Address(hit.path, hit.number, hit.number) for _, hit in hits)
            else:
                shown, spans = obs.source.delivered_spans(body, obs.delivered)
                obs.delivered = max(shown, obs.delivered)
                addresses = obs.source.addresses(merge_spans(spans))
            new = tuple(address for address in addresses if address not in obs.loaded and (
                obs.action == "grep" or not any(previous.contains(address) for previous in obs.loaded)))
            if new:
                self.recorder.record("load", step=step, ts=ts, src=f"tool:{obs.action}",
                                     dst="orchestrator", addresses=new)
                obs.loaded.update(new)

    def notes(self, step: int, text: str) -> None:
        if claims := text_claims(text):
            self.recorder.record("claim", step=step, src="orchestrator", dst="orchestrator", claims=claims)

    def finish(self, view: PromptView, step: int, claims: tuple[Claim, ...]) -> None:
        retained = [*text_claims(view.scratchpad), *view.board_claims]
        for i, text in view.indexed():
            if (obs := self.observations.get(i)) is not None and text.startswith(obs.heading):
                retained.extend(obs.claims(text))
        self.recorder.record("claim", step=step, src="orchestrator", dst=FINAL_CONTEXT, claims=retained)
        self.recorder.record("answer", step=step, src="orchestrator", dst="user", claims=claims)
