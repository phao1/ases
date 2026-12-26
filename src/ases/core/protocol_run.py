"""Connect a v2 blackboard to source tools and delivered orchestrator prompts."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ases import tokens
from ases.core import tools
from ases.core.blackboard import Blackboard, Entry
from ases.core.context_sources import log_spans, template_locations
from ases.core.grep import GrepResult, Hit
from ases.core.handoff import Address as LogAddress, HandoffRecorder
from ases.core.trace import TraceRecorder
from ases.core.handoff_context import PromptView
from ases.core.techniques import Consistency
from ases.core.messages import PROTOCOLS, Claim, ContextMessage, ProtocolVersion
from ases.index.codegraph import CodeGraph
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.logs import LogRange, is_log
from ases.knowledge.resolve import SourcePage, page_source
from ases.knowledge.sources import source_path
from ases.knowledge.spans import SourceFile, SourceReader, SourceSpan, covers, merge_spans

_VERIFY_TOOL = """\
- board {"op": "verify", "id": "c000001", "reason": "how the source supports this verdict"}
  -> review an entry after read or read_symbol has shown the source at all its addresses.
  Use op "refute" to reject an unsupported claim and resolve a conflict.
"""
BOARD_TOOLS = ("""\
- board {"op": "query", "filter": "all", "page": 1} -> page through board entries by ID, status or text.
  Use filter "requests", "unseen", "seen" or "coverage" for expert source coverage.
- board {"op": "note", "text": "fact", "addresses": ["sym:pkg.mod.func"], "item": "pkg.mod.func", "polarity": "positive"}
  -> propose a fact. Set item and polarity for list verdicts (positive includes it, negative excludes it).
  To replace a stale or refuted entry, pass its id and the current claim and addresses.
""" + _VERIFY_TOOL + """\
Use the current BOARD statuses. If an edit made a claim stale, read the new source and record an updated claim.
Check unanswered requests and unseen files before declaring a region has no findings.
""")


def board_tools(verifying: bool) -> str:
    if verifying:
        return BOARD_TOOLS
    return BOARD_TOOLS.replace(_VERIFY_TOOL, '- board {"op": "refute", "id": "c000001", "reason": "..."}\n'
                               '  -> reject an unsupported claim after reading its source and resolve a conflict.\n')


@dataclass(frozen=True, slots=True)
class ToolResult:
    text: str
    path: str = ""
    offsets: tuple[int, ...] = ()
    rows: tuple[tuple[int, Span], ...] = ()
    entries: tuple[Entry, ...] = ()
    virtual: str = ""
    locations: tuple[tuple[LogAddress, Span], ...] | None = None
    grep: GrepResult | None = None
    revisions: tuple[tuple[str, int], ...] = ()
    query: bool = False

    @classmethod
    def source(cls, file: SourceFile | LogRange, page: SourcePage) -> ToolResult:
        if isinstance(file, LogRange):
            locations = tuple((LogAddress(file.name, number, number), span) for number, span in page.log_lines)
            return cls(page.text, file.name, rows=page.rows, locations=locations)
        locations = template_locations(file) if file.virtual else None
        return cls(page.text, file.name, tuple(file.offsets), page.rows, virtual=file.virtual, locations=locations)

    def addresses(self, spans: tuple[Span, ...]) -> tuple[LogAddress, ...]:
        if self.locations is not None:
            return tuple(address for address, span in self.locations if covers(spans, (span,)))
        return log_spans(self.path, self.offsets, spans)

    def delivered_spans(self, body: str, since: int = 0) -> tuple[int, tuple[Span, ...]]:
        shown = len(body) if body == self.text else len(body.removesuffix("\n[...truncated]"))
        return shown, tuple(span for end, span in self.rows if since < end <= shown)


@dataclass(slots=True)
class _Observation:
    action: str
    heading: str
    result: ToolResult
    generation: int
    delivered: int = 0
    grep_generations: dict[str, int] = field(default_factory=dict)


class ProtocolRun:
    def __init__(self, workdir: Path, recorder: HandoffRecorder | None, *, omit: tuple[Path, ...],
                 large_python: bool, verify: bool = True, trace: TraceRecorder | None = None) -> None:
        self.root, self.omit, self.large_python = workdir.resolve(), omit, large_python
        self.board = Blackboard(recorder, trace=trace)
        self.recorder = recorder
        self.trace = trace
        self.verify = verify
        self._read: dict[str, tuple[Span, ...]] = {}
        self._generations: dict[str, int] = {}
        self._observations: dict[int, _Observation] = {}
        self.consult_calls = 0
        self.consistency: Consistency = "auto"
        self.replay_counts = {f"obsolete_{kind}_views": 0 for kind in ("source", "grep", "board", "masked")}

    def reader(self, graph: CodeGraph | None) -> SourceReader:
        return SourceReader(self.root, graph, omit=self.omit, large_python=self.large_python, strict_lines=True,
                            extended=not self.large_python)

    def receive(self, messages: tuple[ContextMessage, ...], graph: CodeGraph, *, step: int) -> tuple[Entry, ...]:
        entries = self.board.receive(messages, self.reader(graph), step=step)
        if self.trace is not None:
            for message in messages:
                self.trace.instant("coverage", "expert", args={
                    "src": message.src, "seen": list(message.coverage.seen),
                    "unseen": list(message.coverage.unseen)},
                    agent=message.src, tid=self.trace.lane(message.src))
        return entries

    def read(self, action: str, args: dict, graph: CodeGraph, budget: int) -> ToolResult:
        if action == "read_symbol":
            name = str(args.get("symbol", ""))
            symbol = graph.definition(name)
            if symbol is None or graph.overloads(name.strip()):
                return ToolResult(tools.read_symbol(graph, name, max_tokens=budget))
            address = Address("symbol", symbol=symbol.id)
        else:
            symbol = None
            page = args.get("page", 1)
            if type(page) is not int or page < 1:
                return ToolResult("Page must be a positive integer.")
            try:
                address = Address.parse(args.get("address", ""))
            except ValueError as exc:
                return ToolResult(f"Invalid address: {exc}")
        try:
            source = self.reader(graph).read(address)
            if symbol is None:
                file = source if isinstance(source, LogRange) else source.file
                location = f" ({file.name})" if address.kind == "symbol" else ""
                return ToolResult.source(file, page_source(source, f"# {address}{location}\n", page, budget))
        except ValueError as exc:
            return ToolResult(str(exc))
        assert isinstance(source, SourceSpan)
        file = source.file
        start, end = source.spans[0]
        text = tools.read_symbol(graph, name, max_tokens=budget, source=file.text[start:end])
        header = len(tools.symbol_header(symbol)) + 1
        visible = len(text.removesuffix("\n[...truncated]")) - header
        offsets = file.offsets[symbol.lineno - 1:symbol.end_lineno + 1]
        rows = tuple((header + hi - start, (lo, hi)) for lo, hi in zip(offsets, offsets[1:])
                     if hi - start <= visible)
        if start == end and visible >= 0:
            rows = ((header, (start, end)),)
        return ToolResult.source(file, SourcePage(text, rows))

    def tool(self, args: dict, graph: CodeGraph, *, step: int, budget: int) -> ToolResult:
        op = args.get("op")
        try:
            if op == "verify" and not self.verify:
                raise ValueError("Verification is disabled for this run.")
            if op == "query":
                page, label = args.get("page", 1), args.get("filter", "all")
                if type(page) is not int or page < 1 or not isinstance(label, str):
                    raise ValueError("Query requires a positive page number and a text filter.")
                view = self.board.query(label, page, budget)
                return ToolResult(view.text, entries=view.entries, revisions=view.revisions, query=True)
            entry_id, reason = args.get("id"), args.get("reason", "")
            if not isinstance(reason, str) or (entry_id is not None and not isinstance(entry_id, str)):
                raise ValueError("Provide a text id and reason.")
            if op == "note":
                prior = self.board.entries.get(entry_id) if entry_id is not None else None
                text = args.get("text", reason)
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("Provide the claim text.")
                claim = Claim.from_dict({"id": "note", "text": text, "basis": "inferred", "confidence": "medium",
                                         "addresses": args.get("addresses", list(prior.addresses) if prior else []),
                                         "item": args.get("item", prior.item if prior else ""),
                                         "polarity": args.get("polarity", prior.polarity if prior else None)})
                entry = self.board.add(claim, self.reader(graph), author="orchestrator", step=step,
                                       supersedes=entry_id, reason=reason)
            elif op in ("verify", "refute") and entry_id and reason.strip():
                entry = self.board.review(entry_id, "verified" if op == "verify" else "refuted", reason,
                                          self._read, step=step)
            else:
                raise ValueError("Use query, note, verify or refute. Verify and refute require an id and reason.")
        except ValueError as exc:
            return ToolResult(f"Board: {exc}")
        return ToolResult(f"Board: {entry.id} [{entry.status}] version {entry.version}",
                          revisions=((entry.id, entry.version),))

    def observe(self, position: int, action: str, heading: str, result: ToolResult) -> None:
        grep_paths = {hit.path for _, hit in result.grep.hits} if result.grep is not None else set()
        track_revision = self.consistency != "auto" and (result.path or result.revisions)
        if result.rows or result.entries or grep_paths or track_revision:
            self._observations[position] = _Observation(
                action, heading, result, self._generations.get(result.path, 0),
                grep_generations={path: self._generations.get(path, 0) for path in grep_paths})

    def _obsolete(self, obs: _Observation) -> str:
        result = obs.result
        if result.path and self._generations.get(result.path, 0) != obs.generation:
            return "source"
        if any(self._generations.get(p, 0) != gen for p, gen in obs.grep_generations.items()):
            return "grep"
        if any(self.board.entries[key].version != version for key, version in result.revisions):
            return "board"
        # A helper's finding is still useful on promotion to verified.
        for prior in result.entries:
            current = self.board.entries[prior.id]
            if current.version != prior.version and current.status in {"stale", "refuted", "conflict"}:
                return "board"
        return ""

    def _visible_paths(self, obs: _Observation, text: str) -> set[str]:
        """Paths whose current contents are visible in one observation of this prompt."""
        if not text.startswith(obs.heading):
            return set()
        body = text[len(obs.heading):]
        paths: set[str] = set()
        if obs.result.path and obs.result.rows and obs.result.delivered_spans(body)[1]:
            paths.add(obs.result.path)
        if obs.result.grep is not None:
            paths.update(hit.path for _, hit in obs.result.grep.delivered(body))
        return paths

    def _refreshed(self, obs: _Observation, position: int, observations: list[str], offset: int) -> bool:
        """Whether later, current observations already cover the stale snapshot's scope."""
        if obs.result.grep is not None:
            needed = {path for path, generation in obs.grep_generations.items()
                      if self._generations.get(path, 0) != generation}
        elif obs.result.path:
            needed = {obs.result.path}
        else:
            needed = set()
        if needed:
            seen: set[str] = set()
            for j, text in enumerate(observations, offset):
                if j <= position:
                    continue
                other = self._observations.get(j)
                if other is None or self._obsolete(other):
                    continue
                seen.update(self._visible_paths(other, text))
            return needed <= seen
        if obs.result.query or obs.result.revisions or obs.result.entries:
            needed_entries = {key for key, version in obs.result.revisions
                              if self.board.entries[key].version != version}
            for prior in obs.result.entries:
                current = self.board.entries[prior.id]
                if current.version != prior.version and current.status in {"stale", "refuted", "conflict"}:
                    needed_entries.add(prior.id)
            for j, text in enumerate(observations, offset):
                if j <= position:
                    continue
                other = self._observations.get(j)
                if other is None or other.action != "board" or not other.result.query or self._obsolete(other):
                    continue
                if not text.startswith(other.heading):
                    continue
                body = text[len(other.heading):]
                revisions = dict(other.result.revisions)
                if not needed_entries or all(key in body and revisions.get(key) == self.board.entries[key].version
                                             for key in needed_entries):
                    return True
        return False

    def project(self, observations: list[str], offset: int) -> tuple[list[str], dict[int, str]]:
        """Guard whole snapshots. Never splice lines into an apparent fresh tool response."""
        projected = observations.copy()
        obsolete = {}
        for i, text in enumerate(observations, offset):
            obs = self._observations.get(i)
            # Previously archived reads already have a stale-aware reference.
            if obs is None or not text.startswith(obs.heading) or not (kind := self._obsolete(obs)):
                continue
            obsolete[i] = kind
            if self.consistency == "fresh":
                if self._refreshed(obs, i, observations, offset):
                    # The model already has current evidence for the affected scope. Keep the
                    # old copy hidden, but stop asking for a check that has been performed.
                    message = f"[Stale {kind} snapshot; refreshed below.]"
                else:
                    path = json.dumps(obs.result.path, ensure_ascii=False)
                    hint = f"reread {path}" if kind == "source" else "rerun grep" if kind == "grep" else "query BOARD"
                    message = f"[Stale {kind} snapshot. Please {hint}.]"
                # A replacement is not evidence and carries no tool heading.
                room = min(120, tokens.estimate(text) - 1)
                if tokens.estimate(message) > room:
                    message = f"[Stale {kind}]"
                projected[i - offset] = tokens.truncate_to(message, max(0, room), marker="")
        return projected, obsolete

    @staticmethod
    def _grep_span(hit: Hit, reader: SourceReader) -> Span | None:
        try:
            source = reader.read(Address("lines", hit.path, start=hit.number, end=hit.number))
        except ValueError:
            return None
        if not isinstance(source, SourceSpan):
            return None
        line_start, line_end = source.spans[0]
        text = source.file.text
        start = line_start + hit.start
        end = start + len(hit.excerpt)
        if end > line_end or text[start:end] != hit.excerpt:
            return None
        if hit.complete and not (text[line_start:start].strip() or text[end:line_end].strip()):
            return line_start, line_end
        return (start, end) if start < end else None

    def delivered(self, view: PromptView, step: int, ts: float, *, graph: CodeGraph | None = None) -> None:
        # Failed compose attempts and overflow retries are not model exposures.
        for kind in view.obsolete.values():
            self.replay_counts[f"obsolete_{kind}_views"] += 1
            if self.consistency == "fresh":
                self.replay_counts["obsolete_masked_views"] += 1
        if view.obsolete and self.trace is not None:
            self.trace.instant("obsolete_views", "context", args={"step": step, "mode": self.consistency,
                               "positions": sorted(view.obsolete)}, agent="orchestrator")
        grep_reader = None
        grep_spans: dict[str, list[Span]] = defaultdict(list)
        for position, text in enumerate(view.observations, view.offset):
            obs = self._observations.get(position)
            if obs is None or not text.startswith(obs.heading):
                continue
            result = obs.result
            body = text[len(obs.heading):]
            if result.grep is not None:
                if hits := result.grep.delivered(body, obs.delivered):
                    obs.delivered = hits[-1][0]
                    if grep_reader is None:
                        grep_reader = self.reader(graph)
                    for _, hit in hits:
                        if self._generations.get(hit.path, 0) != obs.grep_generations[hit.path]:
                            continue
                        if (span := self._grep_span(hit, grep_reader)) is not None:
                            grep_spans[hit.path].append(span)
                continue
            if result.entries and body == result.text:
                view.board_claims.extend(entry.handoff("retained") for entry in result.entries
                                         if self.board.entries[entry.id].status not in {"stale", "refuted"})
            if self._generations.get(result.path, 0) != obs.generation:
                continue
            shown, spans = result.delivered_spans(body, obs.delivered)
            if not spans:
                continue
            obs.delivered = shown
            key = result.virtual or result.path
            self._read[key] = merge_spans((*self._read.get(key, ()), *spans))
            addresses = result.addresses(merge_spans(spans))
            if self.recorder is not None:
                self.recorder.record("load", step=step, ts=ts, src=f"tool:{obs.action}", dst="orchestrator",
                                     addresses=addresses)
                if self.trace is not None:
                    self.trace.instant("load", "context", args={"src": f"tool:{obs.action}",
                                                                "addresses": [str(a) for a in addresses]},
                                       agent="orchestrator")
        for path, spans in grep_spans.items():
            self._read[path] = merge_spans((*self._read.get(path, ()), *spans))

    def _stamp(self, name: str) -> tuple[int, ...]:
        try:
            path = source_path(self.root, name, omit=self.omit)
            if path is not None:
                info = path.stat()
                return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except OSError:
            pass
        return ()

    def watch(self, *paths: str) -> dict[str, tuple[int, ...]]:
        pending = {obs.result.path for obs in self._observations.values() if obs.result.rows}
        pending.update(path for obs in self._observations.values() for path in obs.grep_generations)
        return {name: self._stamp(name) for name in self.board.dependency_paths() | pending | set(paths) if name}

    def changed(self, before: dict[str, tuple[int, ...]]) -> set[str]:
        return {name for name, stamp in before.items() if self._stamp(name) != stamp}

    def invalidate(self, changed: set[str], graph: CodeGraph, *, step: int) -> None:
        for name in changed:
            self._generations[name] = self._generations.get(name, 0) + 1
            self._read.pop(name, None)
            if is_log(name):
                self._read.pop(str(Address("log", name, ("summary",))), None)
        self.board.invalidate(changed, self.reader(graph), step=step)


def answer_items(kind: str, value: object, answer: str) -> list[str] | None:
    if kind == "T7":
        from ases.bench.grade import synthdocs_audit_entries

        return synthdocs_audit_entries(answer)
    if kind in {"T6", "R6"}:
        from ases.bench.grade import _AUDIT_NAME, _DOTTED_NAME, _audit_entries

        return _audit_entries(answer, _AUDIT_NAME if kind == "T6" else _DOTTED_NAME)
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        if value.lstrip().startswith("["):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
                return parsed
        lines = [line.strip() for line in value.splitlines() if line.strip()]
        if len(lines) > 1 and (lines[0].endswith(":") or lines[0].startswith("# ")):
            lines = lines[1:]
        bullets = [re.fullmatch(r"(?:[-*+] |\d+[.)] )(.+)", line) for line in lines]
        if bullets and all(bullets):
            return [match[1] for match in bullets if match is not None]
        if len(lines) == 1 and "," in lines[0]:
            items = [item.strip().strip("`\"'") for item in lines[0].split(",")]
            if all(re.fullmatch(r"(?:sym:)?[^\W\d]\w*(?:\.[^\W\d]\w*)*", item) for item in items):
                return items
    return None


@contextmanager
def protocol_run(protocol: ProtocolVersion, workdir: Path, run_id: str, state_dir: Path | None,
                 recorder: HandoffRecorder | None, *, omit: tuple[Path, ...],
                 large_python: bool, verify: bool = True, trace: TraceRecorder | None = None) -> Iterator[ProtocolRun | None]:
    if protocol not in PROTOCOLS:
        raise ValueError("protocol must be v1 or v2")
    if protocol == "v1":
        yield None
        return
    state = (state_dir or workdir / ".ases").resolve()
    blocked = (*omit, state) if state.is_relative_to(workdir.resolve()) and state != workdir.resolve() else omit
    ctx = ProtocolRun(workdir, recorder, omit=blocked, large_python=large_python, verify=verify, trace=trace)
    try:
        yield ctx
    finally:
        ctx.board.save(state, run_id)
