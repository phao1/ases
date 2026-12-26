"""Versioned claims and dependency invalidation for one orchestrator run."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from ases import tokens
from ases.core.context_sources import log_address
from ases.core.handoff import Claim as HandoffClaim
from ases.core.handoff import HandoffRecorder, redact_credentials
from ases.core.trace import TraceRecorder
from ases.core.messages import Basis, Claim, Confidence, ContextMessage, Polarity, normalize_item
from ases.core.techniques import HandoffMode
from ases.index.codegraph import CodeGraph
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.logs import LogRange
from ases.knowledge.spans import SourceReader, covers
from ases.platform import atomic_replace

Status = Literal["proposed", "verified", "refuted", "stale", "conflict"]
_ACTIVE = ("conflict", "verified", "proposed")
_SIGNALS = ("requests", "unseen", "seen")


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    claim: str
    addresses: tuple[str, ...]
    address_hashes: dict[str, str | None]
    author: str
    step: int
    status: Status = "proposed"
    version: int = 1
    supersedes: str | None = None
    item: str = ""
    polarity: Polarity | None = None
    confidence: Confidence = "medium"
    basis: Basis = "inferred"
    reason: str = ""
    rule_ids: tuple[str, ...] = ()
    refutes: str = ""

    def handoff(self, verdict: str | None = None) -> HandoffClaim:
        return HandoffClaim(self.item or self.claim, tuple(map(log_address, self.addresses)),
                            verdict or self.status, self.polarity)


@dataclass(frozen=True, slots=True)
class Dependency:
    path: str
    coverage_key: str
    spans: tuple[Span, ...] = ()
    digest: str | None = None

    @classmethod
    def from_address(cls, value: str, reader: SourceReader) -> Dependency:
        address = Address.parse(value)
        path = reader.path(address)
        key = reader.coverage_key(address)
        try:
            source = reader.read(address)
            if isinstance(source, LogRange):
                spans, digest = source.snapshot()
                return cls(path, key, spans, digest)
        except ValueError:
            return cls(path, key)
        digest = hashlib.sha256(source.file.exact(source.spans).encode("utf-8")).hexdigest()
        return cls(path, key, source.spans, digest)


@dataclass(frozen=True, slots=True)
class BoardView:
    text: str
    entries: tuple[Entry, ...] = ()
    handoff_metrics: dict[str, int] = field(default_factory=dict)


def item_key(item: str, graph: CodeGraph | None) -> str:
    name = normalize_item(item)
    if graph is None or not name or name in graph.symbols or not all(part.isidentifier() for part in name.split(".")):
        return name
    matches = [symbol for symbol in graph.resolve(name)
               if symbol.casefold() == name or symbol.casefold().endswith(f".{name}")]
    return normalize_item(matches[0]) if len(matches) == 1 else name


def _overlap(a: Iterable[Dependency], b: Iterable[Dependency]) -> bool:
    return any(left.path == right.path and left.coverage_key == right.coverage_key
               and start < other_end and other_start < end
               for left in a for right in b
               for start, end in left.spans for other_start, other_end in right.spans)


def _row(entry: Entry, *, detail_limit: int | None = None) -> str:
    label = " ".join(entry.item.split())
    text = " ".join(entry.claim.split())
    polarity = f"/{entry.polarity}" if entry.polarity else ""
    rules = f" rules={', '.join(entry.rule_ids)}" if entry.rule_ids else ""
    dispute = f" refutes={entry.refutes}" if entry.refutes else ""
    evidence = " @ " + ", ".join(entry.addresses) if entry.addresses else ""
    prefix = f"{entry.id} [{entry.status}{polarity}] " + (label + " — " if label else "")
    suffix = f" [{entry.confidence}/{entry.basis}]{rules}{dispute}{evidence}"
    if detail_limit is not None:
        # Only prose may be elided. Never emit an address prefix that looks like another valid address.
        room = detail_limit - tokens.estimate(prefix + suffix)
        if room < 1:
            return ""
        text = tokens.truncate_to(text, room, marker="…")
    return prefix + text + suffix


class Blackboard:
    def __init__(self, recorder: HandoffRecorder | None = None, *, trace: TraceRecorder | None = None) -> None:
        self.recorder = recorder
        self.trace = trace
        self.redact = recorder.redact if recorder is not None else redact_credentials
        self.entries: dict[str, Entry] = {}
        self._statuses: dict[str, Status] = {}
        self._dependencies: dict[str, dict[str, Dependency]] = {}
        self._items: dict[str, str] = {}
        self._signals: set[tuple[str, str, str]] = set()
        self._unseen_reasons: dict[tuple[str, str], str] = {}
        self.conflicts: tuple[tuple[str, str], ...] = ()

    def _record(self, entry: Entry, step: int, actor: str) -> None:
        if self.recorder is not None:
            call = self.recorder.run_id
            if actor.startswith("expert:consult:"):
                call += ".consult"
            elif actor.startswith("expert:"):
                call += ".expert"
            self.recorder.record("claim", step=step, src=actor, dst="board", call_run_id=call,
                                 claims=(entry.handoff(),))
        if self.trace is not None:
            self.trace.instant("board.entry", "board",
                               args={"id": entry.id, "status": entry.status, "version": entry.version,
                                     "author": actor, "step": step, "addresses": list(entry.addresses)},
                               agent=actor, tid=self.trace.lane(actor))

    def _append(self, claim: Claim, reader: SourceReader, *, author: str, step: int,
                supersedes: str | None = None, reason: str = "") -> Entry:
        prior = self.entries.get(supersedes) if supersedes is not None else None
        if supersedes is not None and (prior is None or prior.status not in {"stale", "refuted"}):
            raise ValueError("A replacement note must reference a stale or refuted entry")
        dependencies = {value: Dependency.from_address(value, reader) for value in dict.fromkeys(claim.addresses)}
        entry_id = f"c{len(self.entries) + 1:06d}"
        entry = Entry(entry_id, self.redact(claim.text)[:300], tuple(dependencies),
                      {value: dep.digest for value, dep in dependencies.items()}, author, step,
                      version=prior.version + 1 if prior is not None else 1, supersedes=supersedes,
                      item=self.redact(claim.item)[:300], polarity=claim.polarity,
                      confidence=claim.confidence, basis=claim.basis, reason=self.redact(reason)[:300],
                      rule_ids=tuple(self.redact(" ".join(rule.split()))[:120] for rule in claim.rule_ids),
                      refutes=claim.refutes if claim.refutes in self.entries else "")
        self.entries[entry_id] = entry
        self._statuses[entry_id] = entry.status
        self._dependencies[entry_id] = dependencies
        self._items[entry_id] = item_key(entry.item or entry.claim, reader.graph)
        self._record(entry, step, author)
        return entry

    def add(self, claim: Claim, reader: SourceReader, *, author: str, step: int,
            supersedes: str | None = None, reason: str = "") -> Entry:
        entry = self._append(claim, reader, author=author, step=step, supersedes=supersedes, reason=reason)
        self._reconcile(step)
        return self.entries[entry.id]

    def receive(self, messages: Iterable[ContextMessage], reader: SourceReader, *, step: int) -> tuple[Entry, ...]:
        added = []
        for message in messages:
            self._unseen_reasons.update(((message.src, value), reason)
                                        for value, reason in message.coverage.reasons.items())
            for label, addresses in (("seen", message.coverage.seen), ("unseen", message.coverage.unseen),
                                     ("requests", message.requests)):
                self._signals.update((label, message.src, value) for value in addresses)
            for claim in message.claims:
                added.append(self._append(claim, reader, author=message.src, step=step).id)
        self._reconcile(step)
        return tuple(self.entries[entry_id] for entry_id in added)

    def _reconcile(self, step: int, reasons: Mapping[str, str] | None = None) -> None:
        items: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        pairs: set[tuple[str, str]] = set()
        for entry in self.entries.values():
            if self._statuses[entry.id] in {"proposed", "verified"} and self._statuses.get(entry.refutes) in {
                "proposed", "verified"
            }:
                pairs.add((min(entry.id, entry.refutes), max(entry.id, entry.refutes)))
            if entry.item and entry.polarity and self._statuses[entry.id] in {"proposed", "verified"}:
                items[self._items[entry.id]][entry.polarity].append(entry.id)
        for sides in items.values():
            for left in sides["positive"]:
                for right in sides["negative"]:
                    if _overlap(self._dependencies[left].values(), self._dependencies[right].values()):
                        pairs.add((min(left, right), max(left, right)))
        self.conflicts = tuple(sorted(pairs))
        conflicts = {entry_id for pair in pairs for entry_id in pair}
        for entry_id, base_status in self._statuses.items():
            entry = self.entries[entry_id]
            status = "conflict" if entry_id in conflicts else base_status
            reason = (reasons or {}).get(entry_id, entry.reason)
            if status != entry.status or reason != entry.reason:
                entry = replace(entry, status=status, version=entry.version + 1, reason=reason)
                self.entries[entry_id] = entry
                self._record(entry, step, "orchestrator")

    def can_review(self, entry_id: str, read: Mapping[str, tuple[Span, ...]]) -> bool:
        dependencies = self._dependencies[entry_id].values()
        return bool(dependencies) and all(covers(read.get(dep.coverage_key, ()), dep.spans) for dep in dependencies)

    def cites(self, entry_id: str, sources: Iterable[Dependency]) -> bool:
        return _overlap(self._dependencies[entry_id].values(), tuple(sources))

    def review(self, entry_id: str, status: Literal["verified", "refuted"], reason: str,
               read: Mapping[str, tuple[Span, ...]], *, step: int) -> Entry:
        entry = self.entries.get(entry_id)
        if entry is None:
            raise ValueError(f"Unknown board entry {entry_id!r}")
        if entry.status in {"stale", "refuted"}:
            raise ValueError(f"{entry_id} is {entry.status}. Read the current source and add a replacement note.")
        if not self.can_review(entry_id, read):
            raise ValueError(f"Read the primary source covering every address of {entry_id} before reviewing it.")
        self._statuses[entry_id] = status
        self._reconcile(step, {entry_id: self.redact(reason)[:300]})
        return self.entries[entry_id]

    def dependency_paths(self) -> set[str]:
        return {dep.path for entry_id, deps in self._dependencies.items() if self._statuses[entry_id] != "stale"
                for dep in deps.values() if dep.path}

    def invalidate(self, changed: set[str], reader: SourceReader, *, step: int) -> None:
        for entry_id, dependencies in self._dependencies.items():
            if self._statuses[entry_id] == "stale":
                continue
            for value, old in dependencies.items():
                new_path = reader.path(Address.parse(value))
                if old.digest is not None and old.path != new_path:
                    self._statuses[entry_id] = "stale"
                    break
                if old.path in changed or new_path in changed or (not old.path and new_path):
                    fresh = Dependency.from_address(value, reader)
                    if fresh.digest != old.digest:
                        self._statuses[entry_id] = "stale"
                        break
                    dependencies[value] = fresh
        self._reconcile(step)

    def unverified(self, items: Iterable[str], graph: CodeGraph) -> list[str]:
        verified = {self._items[entry.id] for entry in self.entries.values()
                    if entry.status == "verified" and entry.polarity != "negative"}
        return [item for item in dict.fromkeys(items) if item_key(item, graph) not in verified]

    def _signal_rows(self, labels: Iterable[str]) -> Iterable[str]:
        for label in labels:
            for _, author, value in sorted(signal for signal in self._signals if signal[0] == label):
                reason = self._unseen_reasons.get((author, value)) if label == "unseen" else None
                yield f"{label.capitalize()} ({author}): {value}" + (f" ({reason})" if reason else "")

    def render(self, budget_tokens: int, *, handoff: HandoffMode = "auto") -> BoardView:
        """Keep priority and pagination hints stable across turns."""
        counts = Counter(entry.status for entry in self.entries.values())
        signals = Counter(label for label, _, _ in self._signals)
        footer = f"Stale: {counts['stale']} · Refuted: {counts['refuted']}"
        if signals['unseen'] or signals['requests']:
            footer += f" · Unseen: {signals['unseen']} · Requests: {signals['requests']}"
        total = sum(counts[status] for status in _ACTIVE)
        hint = f"\nUse board query for more ({total} active entries)."
        capacity = budget_tokens - tokens.estimate(footer + hint + "\n")
        metrics = Counter()
        # The registered control (prefix) keeps counting address-bearing rows only. Evidence widens
        # the trigger to every active row, because a long claim without addresses also loses its
        # item, confidence, basis, rules and refutation link to prefix truncation.
        widened = handoff == "evidence"
        if handoff != "auto":
            metrics["handoff_active"] = sum(
                bool(e.addresses) or widened for e in self.entries.values() if e.status in _ACTIVE)
        if capacity <= 0:
            return BoardView(tokens.truncate_to(footer, budget_tokens, marker=""), handoff_metrics=dict(metrics))
        signal_room = min(capacity, max(24, capacity // 3)) if total else capacity
        visible_signals = []
        for row in self._signal_rows(("requests", "unseen")):
            cost = tokens.estimate(row + "\n")
            if cost > signal_room:
                break
            visible_signals.append(row)
            signal_room -= cost
            capacity -= cost

        rows, visible = [], []
        ordered = (entry for status in _ACTIVE for entry in self.entries.values() if entry.status == status)
        for entry in ordered:
            full = _row(entry)
            limit = min(130, capacity - 1)
            row = tokens.truncate_to(full, limit, marker="…")
            counted = bool(entry.addresses) or widened
            limited = row != full and counted
            pointer = False
            if limited and widened:
                row = _row(entry, detail_limit=limit)
                if not row:
                    pointer = True
                    row = f"{entry.id} [{entry.status}] … query board by ID"
                    if tokens.estimate(row) > limit:
                        # The footer already reserves a query instruction.
                        row = f"{entry.id}…"
                        if tokens.estimate(row) > limit:
                            break
            cost = tokens.estimate(row + "\n")
            if not row.startswith(entry.id) or cost > capacity:
                break
            rows.append(row)
            if handoff != "auto" and counted:
                metrics["handoff_rows"] += 1
                metrics["handoff_limited"] += int(limited)
                metrics["handoff_packed"] += int(limited and widened and not pointer)
                metrics["handoff_query_only"] += int(pointer)
            if limited and widened:
                # The row delivered an item or just an excerpt. Never attest the full claim for an excerpt.
                if not pointer and entry.item.strip():
                    visible.append(entry)
            elif (entry.item or entry.claim).strip() in row:
                visible.append(entry)
            capacity -= cost
        more = (len(rows) < total or sum(signals[label] for label in ("requests", "unseen")) > len(visible_signals)
                or metrics["handoff_query_only"] > 0)
        return BoardView("\n".join([*rows, *visible_signals, footer + (hint if more else "")]),
                         tuple(visible), dict(metrics))

    def query(self, filter_by: str, page: int, budget: int) -> BoardView:
        label = filter_by.strip().casefold()
        heading = f"Board query page {page}\n"
        if label in _SIGNALS or label == "coverage":
            heading += f"Filter: {label}\n"
        hint = f"\nNext page: board query with page={page + 1} and the same filter."
        room = budget - tokens.estimate(heading + hint)
        if room < 5:
            return BoardView(tokens.truncate_to("Board query budget too small.", budget, marker=""))
        if label in _SIGNALS or label == "coverage":
            rows = ((row, None) for row in self._signal_rows(_SIGNALS if label == "coverage" else (label,)))
        else:
            entries = ((_row(entry), entry) for entry in self.entries.values())
            if label in (*_ACTIVE, "stale", "refuted"):
                rows = ((row, entry) for row, entry in entries if entry.status == label)
            else:
                rows = ((row, entry) for row, entry in entries if label == "all" or label in row.casefold())
        current, used, shown, visible = 1, 0, [], []
        for row, entry in rows:
            while row:
                chunk = tokens.truncate_to(row, room - 1, marker="")
                cost = tokens.estimate(chunk + "\n")
                if used + cost > room:
                    if current == page:
                        return BoardView(heading + "\n".join(shown) + hint, tuple(visible))
                    current, used, shown, visible = current + 1, 0, [], []
                if current == page:
                    shown.append(chunk)
                    if entry is not None and (entry.item or entry.claim).strip() in chunk:
                        visible.append(entry)
                used += cost
                row = row[len(chunk):]
        return BoardView(heading + ("\n".join(shown) or "(no results)"), tuple(visible))

    def save(self, state_dir: Path, run_id: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", run_id):
            raise ValueError("Invalid run ID for a board snapshot")
        path = state_dir / "board" / f"{run_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = []
        for entry in self.entries.values():
            data = asdict(entry)
            data["addresses"] = [self.redact(value) for value in entry.addresses]
            data["address_hashes"] = {self.redact(value): digest for value, digest in entry.address_hashes.items()}
            entries.append(data)
        coverage = []
        for kind, author, value in sorted(self._signals):
            signal = {"kind": kind, "author": author, "address": self.redact(value)}
            if kind == "unseen" and (reason := self._unseen_reasons.get((author, value))):
                signal["reason"] = self.redact(reason)
            coverage.append(signal)
        with TemporaryDirectory(dir=path.parent) as temp:
            staged = Path(temp) / path.name
            staged.write_text(json.dumps({"protocol": "v2", "run_id": run_id, "entries": entries,
                                          "coverage": coverage}, separators=(",", ":")) + "\n",
                              encoding="utf-8", newline="\n")
            atomic_replace(staged, path)
