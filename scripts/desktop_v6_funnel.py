"""Post-run, aggregate-only attribution for the static S0 200K pair.

A traceable adoption is a sequence of observations, not a causal inference.
Never put truth, claims or source material back into the solver.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from ases import tokens
from ases.bench.fidelity_code import CodeItems, TruthItem
from ases.bench.schema import RunResult, Task
from ases.core.context_sources import log_address
from ases.core.handoff import Address, Claim, HandoffEvent
from ases.core.orchestrator import build_index
from ases.core.protocol_run import answer_items

_READS = {"tool:read", "tool:read_file", "tool:read_symbol"}
_INVALID = {"stale", "refuted", "conflict"}


def _estimate(repo: Path, files: set[str], main: set[Address], experts: set[Address]) -> dict[str, int]:
    """Count each delivered physical line once per population, including overlap across requests."""
    paths: dict[str, list[Address]] = defaultdict(list)
    for address in main | experts:
        if address.location in files and address.start is not None and address.end is not None:
            paths[address.location].append(address)
    chars, cjk = [0] * 3, [0] * 3
    for name, ranges in paths.items():
        lines = (repo / name).read_text(encoding="utf-8").splitlines(keepends=True)
        m: set[int] = set()
        e: set[int] = set()
        for span in ranges:
            if span.start is None or span.end is None or not 1 <= span.start <= span.end <= len(lines):
                raise ValueError("invalid_source_range")
            numbers = range(span.start - 1, span.end)
            if span in main:
                m.update(numbers)
            if span in experts:
                e.update(numbers)
        for i, population in enumerate((m, e, m | e)):
            for n in population:
                chars[i] += len(lines[n])
                cjk[i] += tokens.cjk_count(lines[n])
    return {f"{key}_source_estimate": tokens.estimate_counts(chars[i], cjk[i])
            for i, key in enumerate(("main", "expert", "unique"))}


def _covers(addresses: tuple[Address, ...] | set[Address], target: Address) -> bool:
    # A path, a search label and a symbol name alone do not attest that any source lines arrived.
    return any(a.start is not None and a.end is not None and a.contains(target) for a in addresses)


def _receipt(deliveries: list[dict], event: HandoffEvent, claim: Claim, end: int) -> int | None:
    """Require a complete visible row from this expert turn, not a retained name in the last context."""
    for prompt in deliveries:
        if type(prompt["step"]) is not int or not event.step < prompt["step"] <= end:
            continue
        for entry in prompt["entries"]:
            if (entry.get("author") == event.src and type(entry.get("step")) is int and entry["step"] == event.step
                    and entry.get("item") == claim.item and entry.get("id")
                    and entry.get("basis") == "read" and entry.get("polarity") == "positive"
                    and entry.get("status") in {"proposed", "verified"}
                    and type(entry.get("version")) is int and entry["version"] >= 1
                    and tuple(map(log_address, entry.get("addresses", ()))) == claim.evidence):
                return prompt["step"]
    return None


def _cited(item: TruthItem, claim: Claim, loaded: set[Address]) -> bool:
    for address in claim.evidence:
        if address == Address.symbol(item.item) and _covers(loaded, item.addresses[0]):
            return True
        if address.start is not None and address.contains(item.primary) and _covers(loaded, address):
            return True
    return False


def _read_after(row: RunResult, reads: list[HandoffEvent], item: TruthItem, step: int, end: int) -> bool:
    # A read requested before the receipt but first exposed later is not a response to it.
    trace = row.meta.get("trace")
    for read in reads:
        if step < read.step <= end and read.src in _READS and _covers(read.addresses, item.primary):
            if trace is None or any("tool:" + t["action"] == read.src for t in trace[step:read.step]):
                return True
    return False


def funnel(task: Task, repo: Path, events: list[HandoffEvent], row: RunResult,
           deliveries: list[dict], *, solo: RunResult | None = None) -> dict[str, int]:
    """Join by run, turn, region, named item and primary lines. T2 has no item-level answer."""
    if (task.type not in ("T2", "T6") or task.id != row.task_id or not row.run_id
            or solo is not None and (solo.task_id != task.id or solo.group != "C1")
            or any(e.run_id != row.run_id or type(e.step) is not int or e.step < 0 for e in events)):
        raise ValueError("invalid_funnel_input")
    idx = build_index(repo, llm=None, run_id="offline", window=200_000, profile="knowledge")
    code = CodeItems(task, idx.graph)
    owners = {path: "expert:" + region.id for region in idx.regions for path in region.files}
    regions = set(owners.values())
    aliases: dict[str, set[str]] = defaultdict(set)
    for name in idx.graph.symbols:
        parts = name.split(".")
        for i in range(len(parts)):
            aliases[".".join(parts[i:])].add(name)

    def matches(name: str, target: str) -> bool:
        return name == target or aliases.get(name) == {target}

    expert_run = row.run_id + ".expert"

    def expert_load(e: HandoffEvent) -> bool:
        return e.kind == "load" and e.src == "repository" and e.dst in regions and e.call_run_id == expert_run

    loads = [e for e in events if expert_load(e)]
    reads = [e for e in events if e.kind == "load" and e.dst == "orchestrator"
             and e.call_run_id == row.run_id and (e.src in _READS or e.src == "tool:grep")]
    main = {a for e in reads for a in e.addresses}
    experts = {a for e in loads for a in e.addresses}
    answers = [e for e in events if e.kind == "answer" and e.src == "orchestrator"
               and e.call_run_id == row.run_id and e.dst == "user"]
    end = answers[0].step if len(answers) == 1 else max((e.step for e in events), default=-1)
    stages: dict[str, set[str]] = {key: set() for key in
                                    ("proposed", "grounded", "novel", "delivered", "rechecked", "adopted")}
    adopted_regions: set[str] = set()
    hits, extra = code.final(row.answer_text) if task.type == "T6" else (set(), set())
    final = set()
    if task.type == "T6" and len(answers) == 1 and answers[0] is events[-1] and not row.error:
        # The benchmark compares leaf names. Attribution also checks the qualifier,
        # so "unrelated.x" cannot inherit credit for "actual.x".
        submitted = answer_items(task.type, None, row.answer_text) or []
        logged = [c for c in answers[0].claims if c.verdict == "final"]
        final = {key for key in hits if any(matches(c.item, key) and c.item in submitted for c in logged)}
    board = [c for e in events if e.kind == "claim" and e.dst == "board" for c in e.claims]
    prompts = sorted(deliveries, key=lambda prompt: prompt["step"])
    seen: dict[tuple[str, int], set[Address]] = defaultdict(set)
    for event in events if task.type == "T6" and row.group == "C" else ():
        if expert_load(event):
            seen[event.dst, event.step].update(event.addresses)
        if not (event.kind == "claim" and event.dst == "board" and event.src in regions
                and event.call_run_id == expert_run and event.step < end):
            continue
        for claim in event.claims:
            if claim.polarity != "positive" or claim.verdict != "proposed":
                continue
            item = next((t for t in code.truth if matches(claim.item, t.item)), None)
            if item is None:
                continue
            key = item.item
            stages["proposed"].add(key)
            if (owners[item.primary.location] != event.src
                    or not _cited(item, claim, seen[event.src, event.step])):
                continue
            stages["grounded"].add(key)
            # Do not credit an item independently seen by the main model before
            # the proposal or in the same request as its first delivery.
            first = min((e.step for e in reads if any(a.overlaps(item.primary) for a in e.addresses)),
                        default=end + 1)
            if first <= event.step:
                continue
            stages["novel"].add(key)
            step = _receipt(prompts, event, claim, end)
            if step is None or first <= step:
                continue
            stages["delivered"].add(key)
            if not _read_after(row, reads, item, step, end):
                continue
            stages["rechecked"].add(key)
            if key not in final or any(matches(c.item, key) and
                                       (c.verdict in _INVALID or c.polarity == "negative") for c in board):
                continue
            stages["adopted"].add(key)
            adopted_regions.add(event.src)
    combined = main | experts
    linked = 0
    if solo is not None and task.type == "T6" and not solo.error and not row.error:
        linked = len(stages["adopted"] - code.final(solo.answer_text)[0])
    return dict(truth_items=len(code.by_name), expert_calls=len(loads),
                expert_regions=len({e.dst for e in loads}), adopted_regions=len(adopted_regions),
                main_visible=sum(_covers(main, t.primary) for t in code.truth),
                expert_visible=sum(_covers(experts, t.primary) for t in code.truth),
                visible=sum(_covers(combined, t.primary) for t in code.truth),
                final_hits=len(hits), false_positives=len(extra), linked=linked,
                **{k: len(v) for k, v in stages.items()}, **_estimate(repo, set(owners), main, experts))
