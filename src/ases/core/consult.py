"""Run bounded rounds of v2 experts with addressed premises from the preceding round."""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

from ases import tokens
from ases.core import expert_messages
from ases.core.blackboard import Blackboard, Entry
from ases.core.consult_sources import ScopedRegion, SourceChunk, scoped_regions, source_chunks
from ases.core.context_sources import log_address
from ases.core.handoff import HandoffRecorder
from ases.core.messages import Claim, ContextMessage, Coverage
from ases.core.sweep import Candidate, expert_concurrency, lead_batches, merge_candidates, reduce_candidates
from ases.core.trace import TraceRecorder, prompt_budget
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMClient, LLMError
from ases.knowledge.address import Address
from ases.knowledge.spans import SourceReader

if TYPE_CHECKING:
    from ases.core.orchestrator import Index

CONSULT_TOOL = '''- consult {"question": "...", "rounds": [{"scope": "docs", "ask": "..."},
  {"scope": "config", "ask": "..."}, {"scope": "code", "ask": "..."}]}
  -> Experts work in order of rounds and pass their addressed premises forward. Use a node or region ID,
     or the kinds docs, config and code with the knowledge index. Join scopes with commas.
     Omit rounds for a policy audit: extract current rules, check code and settings, then reduce candidates.
     Check addressed findings and resolve conflicts via read and board.
'''
_SYSTEM = expert_messages.SYSTEM + """
Premises come from other experts. Carry forward facts needed by the next round, with their exact
addresses. Use rule_ids (a list of strings on each claim) to name the rules you extract or apply.
To dispute a premise, give the counterevidence in a claim with refutes set to its board ID and
kind set to refute. Each claim should state a concrete fact, result or unresolved dependency.
"""
_AUDIT_LEAD = """Reduce audit candidates against the stated rules and addressed evidence. Keep candidates
that are supported or still need verification. Drop only clearly inapplicable or disproved items.
The evidence addresses, rule_ids and details are from the experts. Use only exact names from the batch.
Reply with one JSON object {"keep": ["item"], "drop": [{"candidate": "item", "reason": "..."}]}.
"""
_PREMISE_ID = re.compile(r"^- (c[0-9]+)(?= )", re.MULTILINE)
_MARGIN = 128


@dataclass(frozen=True)
class ConsultRound:
    scope: str
    ask: str


_AUDIT_ROUNDS = (
    ConsultRound("docs", "Extract applicable rules, with rule identifiers, exact constraints, their scope and "
                 "original addresses. Exclude retired or superseded rules. Identify referenced settings and code."),
    ConsultRound("code+config", "Check behaviour with the effective settings against the addressed rules. "
                 "Report each responsible function or setting as a separate item, with the rule IDs and exact "
                 "addresses. Include conditional findings with the evidence still needed. Refute incorrect premises."),
)


@dataclass(frozen=True)
class ConsultResult:
    text: str
    entries: tuple[Entry, ...] = ()
    calls: int = 0
    stats: dict[str, int] = field(default_factory=dict)


def _bounded(plan: tuple[ConsultRound, ...], cap: int | None) -> tuple[ConsultRound, ...]:
    """Keep early dependencies. Co-read the tail instead of dropping its sources."""
    if cap is None or len(plan) <= cap:
        return plan
    tail = plan[cap - 1:]
    scope = ",".join(phase.scope for phase in tail)
    instructions = "\n".join(f"- [{phase.scope}] {phase.ask}" for phase in tail)
    ask = ("Consider these steps together using the sources available here. "
           "Report missing dependencies instead of assuming earlier findings.\n" + instructions)
    return (*plan[:cap - 1], ConsultRound(scope, ask))


def _plan(rounds: object) -> tuple[ConsultRound, ...]:
    if rounds is None or rounds == []:
        return _AUDIT_ROUNDS
    if not isinstance(rounds, list):
        raise ValueError("Consult rounds must be a list of scope/ask objects.")
    result = []
    for value in rounds:
        if not isinstance(value, dict) or not all(isinstance(value.get(key), str) and value[key].strip()
                                                   for key in ("scope", "ask")):
            raise ValueError("Each consult round needs nonempty scope and ask strings.")
        result.append(ConsultRound(value["scope"], value["ask"]))
    return tuple(result)


def _as_message(entries: tuple[Entry, ...], src: str) -> ContextMessage:
    claims = [Claim(entry.id, entry.claim, list(entry.addresses), entry.confidence, entry.basis,
                    entry.item, entry.polarity, entry.rule_ids, entry.refutes) for entry in entries]
    return ContextMessage(src, "next context", "finding", claims)


def _shown(text: str, entries: tuple[Entry, ...]) -> tuple[Entry, ...]:
    ids = set(_PREMISE_ID.findall(text))
    return tuple(entry for entry in entries if entry.id in ids)


@dataclass
class _Session:
    reader: SourceReader
    board: Blackboard
    llm: LLMClient
    run_id: str
    window: int
    limit: int
    recorder: HandoffRecorder | None
    step: int
    trace: TraceRecorder | None = None
    calls: int = 0
    replies: int = 0
    premises_sent: int = 0
    premises_available: int = 0
    stopped: bool = False
    failures: list[str] = field(default_factory=list)

    @property
    def output(self) -> int:
        return min(1_000, max(1, self.window // 5))

    def _ask(self, chunk: SourceChunk, prefix: str, number: int,
             premises: tuple[Entry, ...]) -> ContextMessage | Exception:
        src = f"expert:consult:{self.step}:{number}:{chunk.region}:{chunk.part}"
        call_run = f"{self.run_id}.consult"
        user = prefix + chunk.text
        started = time.time()
        lane = self.trace.lane("expert:consult") if self.trace is not None else 1
        t_compose = self.trace.now() if self.trace is not None else 0
        if self.trace is not None:
            self.trace.record("expert_compose", "expert", dur_us=self.trace.now() - t_compose, args={
                "region": chunk.region, "loaded_addresses": [str(a) for a in chunk.log_addresses()],
                "unseen": chunk.unseen, "total_tokens": tokens.estimate(_SYSTEM) + tokens.estimate(user),
                "round": number},
                agent=f"expert:consult:{chunk.region}", tid=lane)
        prompt_tokens = tokens.estimate(_SYSTEM) + tokens.estimate(user)
        budget = prompt_budget(prompt_tokens, self.window, self.output)
        expert_input = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}]
        if not budget["ok"]:
            if self.trace is not None:
                self.trace.record("expert_llm_call", "llm", dur_us=0, args={
                    "run_id": call_run, "region": chunk.region, "round": number,
                    "input": expert_input, "output": "", "error": "preflight_overflow", **budget},
                    agent=f"expert:consult:{chunk.region}", trigger=f"consult_round_{number}", tid=lane)
            return ContextOverflow("predicted context overflow")
        t_llm = self.trace.now() if self.trace is not None else 0
        try:
            reply = self.llm.chat(expert_input, run_id=call_run, window=self.window,
                                  max_tokens=self.output, json_mode=True)
        except (BudgetExhausted, ContextOverflow, LLMError, OSError, RecursionError) as exc:
            if self.trace is not None:
                self.trace.record("expert_llm_call", "llm", dur_us=self.trace.now() - t_llm, args={
                    "run_id": call_run, "region": chunk.region, "round": number,
                    "input": expert_input, "output": "", "error": type(exc).__name__, **budget},
                    agent=f"expert:consult:{chunk.region}", trigger=f"consult_round_{number}", tid=lane)
            return exc
        if self.trace is not None:
            usage = getattr(reply, "usage", {}) or {}
            self.trace.record("expert_llm_call", "llm", dur_us=self.trace.now() - t_llm, args={
                "run_id": call_run,
                "region": chunk.region,
                "prompt_tokens": usage.get("prompt_tokens", prompt_tokens),
                "completion_tokens": usage.get("completion_tokens", tokens.estimate(reply.text)),
                "round": number,
                "input": expert_input,
                "output": reply.text,
                "window": budget["window"], "max_tokens": budget["max_tokens"],
                "reasoning_reserve": budget["reasoning_reserve"]},
                agent=f"expert:consult:{chunk.region}", trigger=f"consult_round_{number}", tid=lane)

        if self.recorder is not None:
            self.recorder.record("load", step=self.step, ts=started, src="repository", dst=src,
                                 call_run_id=call_run, addresses=chunk.log_addresses(),
                                 unseen=map(log_address, chunk.unseen))
            if premises:
                self.recorder.record("claim", step=self.step, ts=started, src=f"consult:{number - 1}", dst=src,
                                     call_run_id=call_run, claims=(entry.handoff("retained") for entry in premises))

        coverage = Coverage(chunk.seen, chunk.unseen)
        message = ContextMessage.from_model(reply.text, src=src, dst="board", coverage=coverage)
        loaded = chunk.spans()
        premise_ids = {entry.id for entry in premises}

        def seen(value: str) -> bool:
            address = Address.parse(value)
            return self.reader.covered(address, loaded.get(self.reader.coverage_key(address), ()))

        claims = []
        for claim in message.claims:
            target = claim.refutes or (claim.id if message.kind == "refute" else "")
            refutes = target if target in premise_ids else ""
            shared_rules = set(claim.rule_ids)
            inherited = (address for premise in premises if shared_rules.intersection(premise.rule_ids)
                         for address in premise.addresses)
            addresses = list(dict.fromkeys((*claim.addresses, *inherited)))
            basis = claim.basis if addresses and all(map(seen, addresses)) else "inferred"
            claims.append(replace(claim, addresses=addresses, basis=basis, refutes=refutes))
        return replace(message, claims=claims, requests=[value for value in message.requests if not seen(value)])

    def ask_round(self, round_: ConsultRound, regions: list[ScopedRegion], question: str, number: int,
                  previous: tuple[Entry, ...], pool: ThreadPoolExecutor, concurrency: int) -> tuple[Entry, ...]:
        heading = f"# Question\n{question}\n\n# Round {number} ask\n{round_.ask}\n\n"
        premise_heading = f"# Premises from round {number - 1}\n" if number > 1 else "# Premises\n"
        source_heading = "\n\n# Source\n"
        room = (self.window - self.output - _MARGIN - tokens.estimate(_SYSTEM)
                - tokens.estimate(heading + premise_heading + source_heading))
        if room < 48:
            self.failures.append(f"Round {number}: question and instructions leave too little source budget")
            self.stopped = True
            return ()
        premises = _as_message(previous, f"round {number - 1}").render(room // 2, trace=self.trace) if previous else "(none)"
        prefix = heading + premise_heading + premises + source_heading
        shown = _shown(premises, previous)
        room -= tokens.estimate(premises)
        if self.trace is not None:
            self.trace.instant("premises", "expert", args={
                "round": number, "premise_count": len(shown),
                "premise_ids": [entry.id for entry in shown]},
                agent="expert:consult")
        chunks = source_chunks(regions, self.reader, room, self.failures)
        messages = []

        def ask(chunk: SourceChunk) -> ContextMessage | Exception:
            return self._ask(chunk, prefix, number, shown)

        while not self.stopped:
            available = self.limit - self.calls
            batch = list(islice(chunks, max(1, min(available, concurrency))))
            if not batch:
                break
            if not available:
                self.failures.append(f"Round {number}: consult call limit reached with source remaining")
                self.stopped = True
                break
            self.calls += len(batch)
            for chunk, result in zip(batch, pool.map(ask, batch), strict=True):
                if isinstance(result, ContextMessage):
                    self.replies += 1
                    self.premises_sent += len(shown)
                    self.premises_available += len(previous)
                    messages.append(result)
                else:
                    self.failures.append(f"Round {number} {chunk.region}/{chunk.part}: {type(result).__name__}")
                    self.stopped |= isinstance(result, BudgetExhausted)
        return self.board.receive(messages, self.reader, step=self.step)

    def reduce_audit(self, entries: tuple[Entry, ...], question: str) -> set[str]:
        # Leave conflicts for review with primary source and merge all other witnesses by exact item.
        disputed = {entry.item for entry in entries if entry.status == "conflict"}
        candidates = merge_candidates([
            Candidate(entry.item, entry.addresses, (entry.author,), entry.rule_ids, (entry.claim,))
            for entry in entries if entry.item and entry.item not in disputed and entry.polarity != "negative"
        ])
        dropped = set()
        system = _AUDIT_LEAD + f"\nAudit question: {question}"
        for batch, payload in lead_batches(list(candidates.values()), self.window, system=system, output=self.output):
            if payload is None:
                self.failures.append(f"Lead: {batch[0].candidate} exceeds the reduction budget")
                continue
            if self.calls == self.limit:
                self.failures.append("Lead: consult call limit reached with candidates remaining")
                break
            self.calls += 1
            try:
                decision = reduce_candidates(batch, payload, self.llm, self.run_id, self.window, self.recorder,
                                             self.step, system=system, output=self.output,
                                             call_run_id=f"{self.run_id}.consult", stop_on_budget=True,
                                             trace=self.trace)
            except BudgetExhausted:
                self.failures.append("Lead: BudgetExhausted")
                break
            dropped.update(decision.dropped)
            if decision.error or decision.invented:
                self.failures.append(f"Lead: {decision.error or f'{decision.invented} invented names'}")
        return dropped


def consult(idx: Index, workdir: Path, question: str, rounds: object = None, *, llm: LLMClient, run_id: str,
            window: int, observation_budget: int, board: Blackboard, max_calls: int,
            recorder: HandoffRecorder | None = None, step: int = 0, omit: tuple[Path, ...] = (),
            allow_nodes: bool = True, trace: TraceRecorder | None = None,
            round_cap: int | None = None) -> ConsultResult:
    """Post each round in source order, then pass its claims to the next round within the window."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Consult requires a nonempty question.")
    if round_cap is not None and (type(round_cap) is not int or not 1 <= round_cap <= 3):
        raise ValueError("Expert round cap must be 1, 2 or 3.")
    if max_calls <= 0:
        return ConsultResult(tokens.truncate_to("Consult call limit reached.", observation_budget),
                             stats={"blocked": 1} if round_cap is not None else {})
    plan = _plan(rounds)
    selections = [scoped_regions(idx, phase.scope, allow_nodes=allow_nodes) for phase in plan]
    for phase, regions in zip(plan, selections, strict=True):
        if not regions:
            raise ValueError(f"No indexed source matches consult scope {phase.scope!r}.")
    # Validate each original scope before union: a missing input must remain an error.
    audit = plan is _AUDIT_ROUNDS
    requested = len(plan)
    plan = _bounded(plan, round_cap)
    if len(plan) < requested:
        selections = [*selections[:len(plan) - 1], scoped_regions(idx, plan[-1].scope, allow_nodes=allow_nodes)]
    concurrency = min(expert_concurrency(), max_calls)
    view = idx.knowledge
    reader = SourceReader(workdir, idx.graph, omit=(*omit, *(view.omit if view else ())), large_python=view is None,
                          strict_lines=True, extended=view is not None)
    session = _Session(reader, board, llm, run_id, window, max_calls, recorder, step, trace=trace)
    entries: tuple[Entry, ...] = ()
    completed = 0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for number, (phase, regions) in enumerate(zip(plan, selections, strict=True), 1):
            posted = session.ask_round(phase, regions, question, number, entries, pool, concurrency)
            if posted or not session.stopped:
                entries = posted
            if session.stopped:
                break
            completed += 1

    expert_calls = session.calls
    dropped = session.reduce_audit(entries, question) if audit and not session.stopped else set()
    stats = {}
    if round_cap is not None:
        stats = {"requested": requested, "planned": len(plan), "completed": completed,
                 "expert_calls": expert_calls, "expert_replies": session.replies,
                 "lead_calls": session.calls - expert_calls, "failures": len(session.failures),
                 "premises_sent": session.premises_sent, "premises_available": session.premises_available}
        if trace is not None:
            trace.instant("consult_plan", "expert", args={"step": step, "cap": round_cap, **stats},
                          agent="expert:consult")
    entries = tuple(board.entries[entry.id] for entry in entries if entry.item not in dropped)
    summary = f"Consult completed {completed}/{len(plan)} expert rounds ({session.calls} calls). See board for all claims."
    if requested > len(plan):
        summary += f" Combined the last {requested - len(plan) + 1} steps into one round."
    if dropped:
        summary += "\nDropped by lead: " + ", ".join(sorted(dropped))
    if session.failures:
        summary += "\nIncomplete coverage or reduction: " + "; ".join(session.failures)
    header = tokens.truncate_to(summary, observation_budget // 2, marker="…")
    detail = _as_message(entries, "consult").render(observation_budget - tokens.estimate(header + "\n"), trace=trace)
    if tokens.estimate(header + "\n" + detail) > observation_budget:
        return ConsultResult(header, calls=session.calls, stats=stats)
    return ConsultResult(header + "\n" + detail, _shown(detail, entries), session.calls, stats)
