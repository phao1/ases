"""One source-anchored cross-module plan for a standard evaluation attempt."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import PurePosixPath
from textwrap import dedent

from ases import tokens
from ases.core.edit_opening import SCOUT_HEADING
from ases.core.handoff_context import PromptView
from ases.core.protocol import Action
from ases.core.protocol_run import ProtocolRun
from ases.index.codegraph import Symbol
from ases.index.java_syntax import Syntax
from ases.java_source import normalize_newlines
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.sources import content_hash
from ases.knowledge.spans import SourceSpan, covers
from ases.knowledge.tree import digest
from ases.knowledge.view import KnowledgeView


def _test(path: str) -> bool:
    file = PurePosixPath(path)
    return ("test" in file.parts or "tests" in file.parts or file.stem.startswith("test_")
            or file.stem.endswith(("_test", "Test", "Tests")))


def _address(symbol: Symbol) -> str:
    return str(Address("symbol", symbol=symbol.id))


def _terms(text: str) -> set[str]:
    return {token.removeprefix("./").rstrip(".") for token in re.findall(r"[\w./$-]+", text)}


def _leaf(ident: str) -> str:
    return ident.partition("(")[0].rsplit(".", 1)[-1]


def _select(view: KnowledgeView, anchors: set[str], hints: set[str], context: ProtocolRun,
            visible: dict[str, tuple[Span, ...]]) -> tuple[Symbol, Symbol] | None:
    """Follow only resolved call/constant edges from an observed public entry.

    A scout path or a regional claim may rank existing edges. Neither establishes
    relevance on its own, proves a dependency or counts as a main source read.
    """
    graph = view.graph
    hints = hints.copy()
    for entry in context.board.entries.values():
        if entry.step == 0 and entry.basis == "read" and entry.status in ("proposed", "verified"):
            hints.update(entry.addresses)
    reader = context.reader(graph.code)
    candidates = []
    for path, spans in visible.items():
        if path not in graph.edges or _test(path):
            continue
        for unit in graph.units.get(path, ()):
            if unit.kind not in ("function", "method"):
                continue
            address = Address.parse(unit.address)
            caller = graph.code.definition(address.symbol)
            if not caller or caller.file != path or not unit.refs:
                continue
            if _leaf(caller.id).startswith(("_", "<")):
                continue
            if path.endswith(".java") and not re.search(r"\bpublic\b", caller.signature):
                continue
            if not reader.covered(address, spans):
                continue
            edges = graph.code.calls.get(caller.id, set()) | graph.code.const_reads.get(caller.id, set())
            for ident in sorted(edges):
                dep = graph.code.definition(ident)
                if (not dep or dep.file == path or _test(dep.file) or _address(dep) not in unit.refs
                        or dep.kind in ("class", "module")):
                    continue
                direct = caller.id in anchors or path in anchors
                downstream = ident in anchors or dep.file in anchors
                if not (direct or downstream):
                    continue
                seen = reader.covered(Address("symbol", symbol=dep.id), visible.get(dep.file, ()))
                rank = (caller.id in anchors, direct, downstream, seen,
                        _address(dep) in hints or dep.file in hints or ident in hints)
                candidates.append((rank, caller, dep))
    # Do not spend the single offer guessing between equally supported branches.
    candidates.sort(key=lambda item: item[0], reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[0][0] == candidates[1][0]):
        return None
    return candidates[0][1:]


def _java_member(text: str) -> list[str] | None:
    """A line range containing multiple declarations cannot prove which one changed."""
    syntax = Syntax(text)
    if not syntax.balanced or not syntax.end:
        return None
    stop = syntax.delimiter(0, syntax.end, {"{", ";", ","}, types=True)
    if stop == syntax.end or syntax.words[stop] == ",":
        return None
    if (syntax.pairs[stop] if syntax.words[stop] == "{" else stop) != syntax.end - 1:
        return None
    # Syntax.words hides literal values; keep those, still ignoring comments.
    return [syntax.raw(i, i + 1) for i in range(syntax.end)]


def _within(source: SourceSpan, old: str, new: str) -> bool:
    """Ignore shared Edit context. The actual change must be inside the planned symbol."""
    text = source.file.text
    if not old or text.count(old) != 1 or old.strip() == new.strip():
        return False
    start = text.index(old)
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < min(len(old), len(new)) - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    lo, hi = start + prefix, start + len(old) - suffix
    begin, end = source.spans[0]
    if not (begin <= lo < end and hi <= end and (lo != hi or lo > begin)):
        return False
    # A receipt plus a citation cannot turn a comment or whitespace into a code change.
    before = text[begin:end]
    after = text.replace(old, new, 1)[begin:end + len(new) - len(old)]
    if source.file.name.endswith(".java"):
        original, edited = _java_member(before), _java_member(after)
        return original is not None and edited is not None and original != edited
    try:
        a, b = ast.parse(dedent(before)), ast.parse(dedent(after))
        return len(a.body) == len(b.body) == 1 and ast.dump(a) != ast.dump(b)
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return False


@dataclass
class EditPlan:
    view: KnowledgeView
    task: str
    context: ProtocolRun
    proposal: str = ""
    first_change_step: int = 0
    plan_step: int | None = 0
    adopt_step: int = 0
    stale_step: int = 0
    item: str = ""
    edit_digest: str = ""
    read_steps: list[int] = field(default_factory=lambda: [0, 0])
    _sources: tuple[SourceSpan, ...] = ()
    _pair: tuple[Symbol, ...] = ()
    _visible: tuple[bool, ...] = ()
    _step: int = 0

    @cached_property
    def anchors(self) -> set[str]:
        # Allow e.g. Class.method or a basename only if it identifies one target.
        words = _terms(self.task.partition(SCOUT_HEADING)[0])
        matches: dict[str, str | None] = {}

        def match(name: str, target: str) -> None:
            if name in words and matches.setdefault(name, target) != target:
                matches[name] = None

        code = self.view.graph.code
        for ident in code.symbols:
            parts = ident.partition("(")[0].rsplit(".", 2)
            match(parts[-1], ident)
            match(".".join(parts[-2:]), ident)
        for path in code.files:
            match(path.rsplit("/", 1)[-1], path)
        return words | {key for key in matches.values() if key}

    def prepare(self, step: int, prompt: PromptView, *, ordinary: bool) -> None:
        """Use only complete source rows present after normal prompt fitting."""
        self._step = step
        self._visible = ()
        self.proposal = ""
        if (not ordinary or self.stale_step or self.adopt_step or self.plan_step is None
                or (self.first_change_step and not self.plan_step) or all(self.read_steps)):
            return
        visible = self.context.visible_reads(prompt)
        if not visible:
            return
        if not self._pair:
            hints = _terms(self.task.partition(SCOUT_HEADING)[2])
            if not (pair := _select(self.view, self.anchors, hints, self.context, visible)):
                return
            graph = self.view.graph
            reader = self.context.reader(graph.code)
            sources = []
            for symbol in pair:
                try:
                    source = reader.read(Address("symbol", symbol=symbol.id))
                except ValueError:
                    return
                if not isinstance(source, SourceSpan) or content_hash(source.file.text) != graph.hashes.get(symbol.file):
                    return
                sources.append(source)
            self._pair = pair
            self._sources = tuple(sources)
            version = "\n".join(f"{s.id} {graph.hashes[s.file]}" for s in pair)
            self.item = f"[path-{content_hash(version)[:12]}]"
        self._visible = tuple(covers(visible.get(s.file.name, ()), s.spans) for s in self._sources)
        if not self.plan_step and self._visible[0] and prompt.has_map:
            self.proposal = self._render()

    def _render(self) -> str:
        entry, dep = self._pair
        code = self.view.graph.code
        test = next((s for name in code.callers(entry.id)
                     if (s := code.definition(name)) and _test(s.file)), None)
        check = (f"{_address(test)} ({Address('file', test.file)})" if test
                 else "find a visible test of the entry's changed and existing behavior")
        rows = [f"# Cross-module plan {self.item} (map {self.view.tree.root}, verify index leads before use)"]
        for label, symbol, seen in zip(("Entry candidate", "Downstream contract"), self._pair, self._visible):
            region = next((r.id for r in self.view.regions if symbol.file in r.files), "?")
            lines = Address("lines", symbol.file, start=symbol.lineno, end=symbol.end_lineno)
            rows.append(f"{label} [{'read' if seen else 'to check'}]: {region} / {lines} / {_address(symbol)}")
        if dep.id in code.calls.get(entry.id, ()):
            check_flow = f"Trace {_leaf(entry.id)} inputs into {_leaf(dep.id)} and its result or errors back"
        else:
            check_flow = f"Check how {_leaf(dep.id)} controls {_leaf(entry.id)} and its defaults"
        rows.extend([f"Behavior [to check]: {check_flow} against the task. Change only what is needed.",
                     f"Public verification [to check]: {check}. Keep the full suite.",
                     f"If applying this path, read both definitions and cite {self.item} in that Edit's scratchpad."])
        text = "\n".join(rows)
        return text if tokens.estimate(text) <= 320 else ""

    def sending(self) -> None:
        # The gateway may fail before confirming delivery. Never reissue or
        # credit this plan on the strength of an invalid action alone.
        self.proposal = ""
        self.plan_step = None

    def delivered(self, included: bool) -> None:
        if included:
            self.plan_step = self._step
        if self.plan_step:
            for i, seen in enumerate(self._visible):
                if seen and not self.read_steps[i]:
                    self.read_steps[i] = self._step

    def changed(self, step: int, paths: set[str], action: Action) -> None:
        """Only a successful, explicitly linked, version-matched Edit can prove adoption."""
        self.first_change_step = self.first_change_step or step
        if not self.plan_step or self.adopt_step or self.stale_step:
            return
        if not any(s.file in paths for s in self._pair):
            return
        if (action.action == "replace" and self.item in action.scratchpad and all(self.read_steps)
                and self._matches(paths, action)):
            self.adopt_step = step
            # The stream records tool arguments but omits scratchpad and may
            # omit invalid turns. Link this item to the exact successful Edit.
            self.edit_digest = digest(self.item, action.args["file"], action.args["old"], action.args["new"])
        else:
            self.stale_step = step

    def _matches(self, paths: set[str], action: Action) -> bool:
        if not all(isinstance(action.args.get(k), str) for k in ("file", "old", "new")):
            return False
        reader = self.context.reader(self.view.graph.code)
        for source in self._sources:
            path, text = source.file.name, source.file.text
            if path in paths:
                old, new = (normalize_newlines(action.args[k]) for k in ("old", "new"))
                if not _within(source, old, new):
                    return False
                text = text.replace(old, new, 1)
            try:
                current = reader.read(Address("file", path))
            except ValueError:
                return False
            if not isinstance(current, SourceSpan) or current.file.text != text:
                return False
        return True

    def telemetry(self) -> dict:
        result = dict(plan_step=self.plan_step, first_change_step=self.first_change_step,
                      adopt_step=self.adopt_step if self.plan_step is not None else None,
                      source_verified=bool(self.adopt_step) if self.plan_step is not None else None)
        if self._pair:
            result.update(item=self.item, addresses=[_address(s) for s in self._pair],
                          read_steps=self.read_steps.copy(), stale_step=self.stale_step)
        if self.edit_digest:
            result["edit_digest"] = self.edit_digest
        return result
