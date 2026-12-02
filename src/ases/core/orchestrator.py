"""ASES core (group C): solve tasks with many small-window LLM calls over a lossless index.

Every LLM call made here fits in `window` tokens (estimated before sending; the gateway enforces
the hard cap). The orchestrator never sees the whole repository: it sees a repo map, its own
scratchpad (which it rewrites every step), and the last few tool observations. Exact source,
constants and call edges come from deterministic tools (`read_symbol`, `grep`, `callers`, ...),
so numbers are always read from the code itself, not from paraphrases.

Flows
- QA (T2/T6/R6): read/trace loop → `answer`.
- Edit (T1/T3/T4/R4): tests → trace → `replace` (exact edit applied deterministically) or `delegate`
  (a Pi worker edits one file) → `run_tests` → `done`.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ases import tokens
from ases.bench.real.suite import check_repair
from ases.bench.schema import QA_TYPES, Task
from ases.config import SWEEP_MIN_REGIONS
from ases.core import tools
from ases.core.experts import ask_region
from ases.core.protocol import Action, parse_action
from ases.core.region_directory import LIST_REGIONS_TOOL, list_regions, region_directory
from ases.core.sweep import sweep
from ases.gateway.client import ContextOverflow, LLMClient
from ases.index import codegraph, partition, repomap

MAX_OUTPUT = 1500          # tokens reserved for each orchestrator reply


@dataclass(frozen=True)
class Budgets:
    """Per-call budgets derived from the window (10K baseline, scales up to large windows)."""
    obs_keep: int
    obs_max: int
    scratch_max: int
    map_max: int
    region_cap: int

    @staticmethod
    def for_window(window: int) -> "Budgets":
        if window <= 16000:
            return Budgets(obs_keep=2, obs_max=1600, scratch_max=700, map_max=3000,
                           region_cap=max(2000, window // 2))
        usable = window - MAX_OUTPUT - 1000
        # Large windows keep every observation that fits (the token budget in _compose trims the
        # oldest first); a count cap of 6 made C forget the start of 8-hop chains and loop (R1).
        return Budgets(obs_keep=200, obs_max=min(12000, usable // 10), scratch_max=1500,
                       map_max=min(20000, usable // 5), region_cap=int(window * 0.6))


@dataclass
class SolveOutcome:
    answer_text: str
    meta: dict = field(default_factory=dict)


@dataclass
class Index:
    graph: codegraph.CodeGraph
    repo_map: str
    regions: list[partition.Region]
    budgets: "Budgets"


def build_index(workdir: Path, *, llm: LLMClient | None, run_id: str, window: int,
                cards_dir: Path | None = None, include_tests: bool = False) -> Index:
    b = Budgets.for_window(window)
    graph = codegraph.build(workdir, include_tests=include_tests)
    cards: dict[str, str] = {}
    if llm is not None and cards_dir is not None:
        from ases.index.cards import build_cards
        cards = build_cards(graph, llm, run_id=f"{run_id}.index", window=window, cache_dir=cards_dir)
    regions = partition.regions(graph, cap_tokens=b.region_cap)
    return Index(graph=graph, repo_map=repomap.render(graph, cards, budget_tokens=b.map_max),
                 regions=regions, budgets=b)


# --------------------------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------------------------
COMMON_RULES = """\
You cannot see the whole repository at once. You see: a repository map, your own SCRATCHPAD
(your only long-term memory — you must rewrite it every turn), and the latest tool observations
(older observations disappear). Never guess code you have not read: every number, constant,
branch and call you rely on must come from a tool observation. Constants with the same name
exist in several modules — always use the value bound in the module/scope that the code uses.

Reply with exactly ONE JSON object and nothing else:
{"scratchpad": "<updated notes: facts so far with file:line evidence and remaining plan, <=250 words>",
 "action": "<tool name>", "args": {...}}
"""

QA_TOOLS = """\
Tools:
- read_symbol {"symbol": "pkg.module.func"}  -> exact source + constants used (with values) + callees
- grep {"pattern": "<python regex>"}           -> matching lines file:line
- callers {"symbol": "pkg.module.func"}        -> who calls it
- calc {"expr": "(4480 - 59) * 87 // 100"}      -> exact integer arithmetic (Python semantics: // floors)
{ask_region}- answer {"value": <integer, string, or list of strings>, "derivation": "<reasoning with file:line>"}
For numeric questions, work like a careful interpreter: follow the call chain from the entry point, apply each
operation in order to the running value, and record intermediate values in the scratchpad.
Never do arithmetic in your head: compute every intermediate value with calc (you may batch
the whole chain into one calc expression once you have read all steps).
"""

EDIT_TOOLS = """\
Tools:
- read_symbol {"symbol": "pkg.module.func"}  -> exact source + constants used (with values) + callees
- grep {"pattern": "<python regex>"}           -> matching lines file:line
- callers {"symbol": "pkg.module.func"} / impact {"symbol": "..."} -> direct / transitive callers
- run_tests {}                                  -> runs the test suite, returns failures
- replace {"file": "relpath.py", "old": "<exact existing text>", "new": "<replacement>"}
      exact single-occurrence replacement applied by the system (copy `old` verbatim from read_symbol output, including indentation)
{delegate}- done {"summary": "..."}                       -> finish (only after run_tests passes)
Fix the root cause, not the test. Keep all existing tests passing. Make minimal edits.
"""


ASK_REGION_TOOL = ('- ask_region {"region": "r3", "question": "..."} -> a helper that reads that whole '
                   "region answers (verify its claims with read_symbol)\n")
AUDIT_GUIDANCE = (
    "For questions about the whole repository (find all X): ask_region each region exactly once "
    "(ask the expert to quote, for every candidate, the deviating line and the corresponding line of "
    "a sibling of the same kind); record every region's candidates in the scratchpad. An expert "
    "candidate is only a lead: confirm it with read_symbol on the candidate AND on one sibling of the "
    "same kind, and keep it only if a concrete line differs in behaviour. When all regions are done "
    "and the leads are checked, answer.")
SWEEP_TOOL = ('- sweep {"question": "..."} -> ask every region and combine their evidence in one observation\n')
SWEEP_AUDIT_GUIDANCE = (
    "For questions about the whole repository (find all X): use sweep once instead of ask_region "
    "per region. Ask for the deviating line and the corresponding line of a sibling of the same "
    "kind for each candidate. Then verify each lead with read_symbol on the candidate AND on a "
    "sibling of the same kind. Keep only concrete differences in behaviour, then answer.")
LOCALISATION_GUIDANCE = (
    "Include the failing tests and assertion details when asking an expert to search for changed "
    "functions. Where a function has no comparable sibling, check the suspect line against the "
    "behavior expected by the reported test."
)
FINAL_STEP_NOTE = ("SYSTEM: this is your last step. Reply now with the answer action, using what your "
                   "scratchpad and observations already establish.")
DELEGATE_TOOL = ('- delegate {"file": "relpath.py", "instruction": "..."}  -> a coding agent edits '
                 "that one file\n")


def _system(kind: str, multi_agent: bool = True, *, sweeping: bool = False,
            paged_regions: bool = False) -> str:
    """`multi_agent=False` is the C1 ablation: same tools and loop, no helper agents."""
    role = ("You are the orchestrator of ASES, answering questions about a Python repository."
            if kind == "qa" else
            "You are the orchestrator of ASES, changing a Python repository to complete a task.")
    region_tools = ASK_REGION_TOOL if multi_agent else ""
    if sweeping and multi_agent:
        region_tools += SWEEP_TOOL
    if paged_regions:
        region_tools += LIST_REGIONS_TOOL
    tools_text = (QA_TOOLS if kind == "qa" else EDIT_TOOLS).replace(
        "{ask_region}", region_tools).replace(
        "{delegate}", DELEGATE_TOOL if multi_agent else "")
    if kind == "qa" and multi_agent:
        tools_text += (SWEEP_AUDIT_GUIDANCE if sweeping else AUDIT_GUIDANCE) + "\n"
    return f"{role}\n\n{COMMON_RULES}\n{tools_text}"


# --------------------------------------------------------------------------------------------
# Generic step loop
# --------------------------------------------------------------------------------------------
@dataclass
class LoopState:
    task_text: str
    scratchpad: str = ""
    observations: list[str] = field(default_factory=list)
    steps: int = 0
    trace: list[dict] = field(default_factory=list)


def _compose(system: str, repo_map: str, st: LoopState, window: int, b: "Budgets") -> list[dict]:
    """Assemble the prompt under budget: drop old observations, then shrink the map."""
    budget = window - MAX_OUTPUT - 200
    obs = st.observations[-b.obs_keep:]
    the_map = repo_map
    while True:
        # Stable parts first, append-only observations next, the rewritten scratchpad last: this
        # keeps the provider's prefix cache valid from one step to the next.
        user = (f"# Repository map\n{the_map}\n\n# Task\n{st.task_text}\n\n"
                + "".join(f"# Observation {i + 1} (most recent last)\n{o}\n\n" for i, o in enumerate(obs))
                + f"# SCRATCHPAD (yours, from last turn)\n{st.scratchpad or '(empty)'}\n\n"
                + f"# Step {st.steps + 1}. Reply with one JSON object.")
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if tokens.estimate(system) + tokens.estimate(user) <= budget:
            return msgs
        if len(obs) > 1:
            obs = obs[1:]
        elif len(the_map) > 400:
            the_map = tokens.truncate_to(the_map, max(100, tokens.estimate(the_map) * 2 // 3),
                                         marker="\n[...map truncated]")
        elif obs and tokens.estimate(obs[0]) > 200:
            obs = [tokens.truncate_to(obs[0], max(200, tokens.estimate(obs[0]) // 2))]
        elif obs:
            obs = []
        else:
            raise ValueError("Task and instructions exceed the available context window")


def _llm_action(llm: LLMClient, msgs: list[dict], *, run_id: str, window: int) -> Action:
    try:
        res = llm.chat(msgs, run_id=run_id, window=window, max_tokens=MAX_OUTPUT, json_mode=True)
    except ContextOverflow:
        return Action("invalid", {"error": "context overflow; observations were trimmed"})
    return parse_action(res.text)


def _remember(st: LoopState, action: Action, b: "Budgets") -> None:
    pad = action.scratchpad
    if isinstance(pad, str) and pad.strip():
        st.scratchpad = tokens.truncate_to(pad.strip(), b.scratch_max)


def _observation_head(action: Action) -> str:
    return f"[{action.action} {json.dumps(action.args, ensure_ascii=False)[:200]}]\n"


def _observe(st: LoopState, action: Action, text: str, b: "Budgets") -> None:
    st.observations.append(tokens.truncate_to(_observation_head(action) + text, b.obs_max))
    st.trace.append({"step": st.steps, "action": action.action,
                     "args": {k: (v if len(str(v)) < 300 else str(v)[:300]) for k, v in action.args.items()}})


def _common_tool(action: Action, idx: Index, workdir: Path, llm: LLMClient, run_id: str,
                 window: int, multi_agent: bool = True, *, paged_regions: bool = False) -> str | None:
    a, g = action.args, idx.graph
    if action.action == "read_symbol":
        return tools.read_symbol(g, str(a.get("symbol", "")), max_tokens=idx.budgets.obs_max - 100)
    if action.action == "grep":
        return tools.grep(workdir, str(a.get("pattern", "")), max_hits=25)
    if action.action == "calc":
        return tools.calc(str(a.get("expr", a.get("expression", ""))))
    if action.action in ("callers", "impact"):
        sym = str(a.get("symbol", ""))
        if sym not in g.symbols:
            cands = g.resolve(sym)
            if not cands:
                return f"Unknown symbol {sym!r}."
            sym = cands[0]
        ids = g.callers(sym) if action.action == "callers" else g.impact(sym)
        lines = [f"{s} @ {g.symbols[s].file}:{g.symbols[s].lineno}" for s in ids if s in g.symbols]
        return f"{action.action} of {sym}:\n" + ("\n".join(lines) or "(none)")
    if action.action == "ask_region" and multi_agent:
        return ask_region(idx, workdir, str(a.get("region", "")), str(a.get("question", "")),
                          llm=llm, run_id=run_id, window=window)
    if action.action == "list_regions" and paged_regions:
        return list_regions(idx.regions, a.get("page"), idx.budgets.obs_max)
    return None


# --------------------------------------------------------------------------------------------
# QA flow
# --------------------------------------------------------------------------------------------
def solve_qa(task: Task, workdir: Path, idx: Index, *, llm: LLMClient, run_id: str, window: int,
             max_steps: int | None = None, multi_agent: bool = True) -> SolveOutcome:
    sweeping = multi_agent and len(idx.regions) > SWEEP_MIN_REGIONS
    step_limit = max_steps or 20 + (0 if sweeping else len(idx.regions))
    region_list, paged = region_directory(idx.regions, idx.budgets.map_max // 2)
    system = _system("qa", multi_agent, sweeping=sweeping, paged_regions=paged)
    if task.type == "R6" and multi_agent:
        system += "\n" + LOCALISATION_GUIDANCE
    task_text = task.prompt
    if paged:
        task_text += f"\n\nRegions\n{region_list}"
    elif multi_agent:
        task_text += f"\n\n(Regions for ask_region — {region_list})"
    st = LoopState(task_text=task_text)
    sweep_meta: dict[str, int] = {}
    while st.steps < step_limit:
        if st.steps == step_limit - 1:
            # Graceful finish: a run that found the answer must not lose it to the step limit.
            st.observations.append(FINAL_STEP_NOTE)
        msgs = _compose(system, idx.repo_map, st, window, idx.budgets)
        action = _llm_action(llm, msgs, run_id=run_id, window=window)
        _remember(st, action, idx.budgets)
        if action.action == "answer":
            value = action.args.get("value")
            deriv = str(action.args.get("derivation", ""))
            st.trace.append({"step": st.steps, "action": "answer", "value": value})
            rendered = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
            return SolveOutcome(f"{deriv}\nANSWER={rendered}",
                                {"steps": st.steps + 1, "trace": st.trace, **sweep_meta})
        if action.action == "sweep" and sweeping:
            result = sweep(idx, workdir, str(action.args.get("question", "")), llm=llm, run_id=run_id,
                           window=window, observation_budget=idx.budgets.obs_max
                           - tokens.estimate(_observation_head(action)))
            out = result.text
            sweep_meta["sweep_batches"] = max(sweep_meta.get("sweep_batches", 0), result.batches)
            if not max_steps:
                step_limit = 20 + 2 * sweep_meta["sweep_batches"]
        else:
            out = _common_tool(action, idx, workdir, llm, run_id, window, multi_agent, paged_regions=paged)
        if out is None:
            out = (f"Invalid or unknown action {action.action!r}: {action.args.get('error', '')}. "
                   "Reply with one JSON object using the listed tools.")
        _observe(st, action, out, idx.budgets)
        st.steps += 1
    return SolveOutcome("ANSWER=none", {"steps": st.steps, "trace": st.trace, "error": "step limit", **sweep_meta})


# --------------------------------------------------------------------------------------------
# Edit flow
# --------------------------------------------------------------------------------------------
def _git(workdir: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=workdir, capture_output=True, text=True).stdout


def _apply_replace(workdir: Path, file: str, old: str, new: str) -> str:
    path = (workdir / file).resolve()
    if not path.is_relative_to(workdir.resolve()) or not path.is_file():
        return f"replace failed: no such file {file!r}"
    text = path.read_text()
    n = text.count(old) if old else 0
    if n != 1:
        return (f"replace failed: `old` occurs {n} times in {file} (must be exactly once). "
                "Copy it verbatim from read_symbol output, with indentation, and include enough context.")
    path.write_text(text.replace(old, new, 1))
    diff = _git(workdir, "diff", "--", file)
    return "replace applied. Diff:\n" + tokens.truncate_to(diff, 800)


def _delegate(workdir: Path, file: str, instruction: str, pi, run_id: str, window: int,
              graph: codegraph.CodeGraph, n: int = 1) -> str:
    if pi is None:
        return "delegate unavailable in this environment; use replace."
    from ases.agents.pi import scaled
    ctx = "\n".join(f"- {s.id}: {s.signature}" for s in graph.symbols.values()
                    if s.file == file and s.kind in ("function", "method", "class"))
    prompt = (f"Edit ONLY the file {file}.\nInstruction: {instruction}\n\n"
              f"Symbols in that file:\n{tokens.truncate_to(ctx, 1500)}\n\n"
              "Read the parts of the file you need, make the edit, keep the code style. "
              "Do not modify other files. Reply with a one-line summary.")
    result = pi.run(workdir, prompt, scaled(window), run_id=f"{run_id}.w{n}")
    diff = _git(workdir, "diff", "--", file)
    return (f"worker finished (exit={result.exit_code}): {tokens.truncate_to(result.final_text, 200)}\n"
            f"Diff of {file}:\n{tokens.truncate_to(diff, 900)}")


def solve_edit(task: Task, workdir: Path, idx: Index, *, llm: LLMClient, pi, run_id: str,
               window: int, max_steps: int = 30, multi_agent: bool = True) -> SolveOutcome:
    def run_tests() -> tools.TestRun:
        if task.type == "R4":
            ok, detail = check_repair(task, workdir)
            return tools.TestRun(ok, detail, detail)
        return tools.run_tests(workdir)

    _git(workdir, "init", "-q")
    _git(workdir, "add", "-A")
    _git(workdir, "-c", "user.email=ases@local", "-c", "user.name=ases", "commit", "-qm", "base")
    system = _system("edit", multi_agent)
    workers = 0
    first = run_tests()
    st = LoopState(task_text=task.prompt)
    st.observations.append("[run_tests (initial)]\n" + (
        "All tests pass." if first.ok else tools_summary(first, idx.budgets)))
    last_ok = first.ok
    edited = False
    while st.steps < max_steps:
        msgs = _compose(system, idx.repo_map, st, window, idx.budgets)
        action = _llm_action(llm, msgs, run_id=run_id, window=window)
        _remember(st, action, idx.budgets)
        a = action.args
        if action.action == "done":
            res = run_tests()
            if res.ok and edited:
                return SolveOutcome(str(a.get("summary", "done")),
                                    {"steps": st.steps + 1, "trace": st.trace})
            out = ("Cannot finish: " + ("tests are failing.\n" + tools_summary(res, idx.budgets) if not res.ok
                                        else "no edit has been made yet."))
        elif action.action == "run_tests":
            res = run_tests()
            last_ok = res.ok
            out = "All tests pass." if res.ok else tools_summary(res, idx.budgets)
        elif action.action == "replace":
            out = _apply_replace(workdir, str(a.get("file", "")), str(a.get("old", "")),
                                 str(a.get("new", "")))
            edited = edited or out.startswith("replace applied")
            if edited:
                idx.graph = codegraph.build(workdir, include_tests=task.type == "R4")
        elif action.action == "delegate" and multi_agent:
            workers += 1
            out = _delegate(workdir, str(a.get("file", "")), str(a.get("instruction", "")), pi,
                            run_id, window, idx.graph, workers)
            edited = edited or bool(_git(workdir, "diff", "--stat").strip())
            idx.graph = codegraph.build(workdir, include_tests=task.type == "R4")
        else:
            out = _common_tool(action, idx, workdir, llm, run_id, window, multi_agent)
            if out is None:
                out = (f"Invalid or unknown action {action.action!r}: {a.get('error', '')}. "
                       "Reply with one JSON object using the listed tools.")
        _observe(st, action, out, idx.budgets)
        st.steps += 1
    return SolveOutcome("step limit reached", {"steps": st.steps, "trace": st.trace,
                                               "error": "step limit", "tests_ok": last_ok})


def tools_summary(res, b: "Budgets") -> str:
    return tokens.truncate_to(res.summary or res.raw_tail, b.obs_max - 200)


# --------------------------------------------------------------------------------------------
# Entry point used by the runners
# --------------------------------------------------------------------------------------------
def solve(task: Task, workdir: Path, *, llm: LLMClient, pi, run_id: str, window: int,
          cards_dir: Path | None = None, multi_agent: bool = True,
          on_region_count: Callable[[int], None] | None = None) -> SolveOutcome:
    index_options = {"include_tests": True} if task.repo and task.repo.get("kind") == "real" else {}
    idx = build_index(workdir, llm=llm if cards_dir else None, run_id=run_id, window=window,
                      cards_dir=cards_dir, **index_options)
    if on_region_count is not None:
        on_region_count(len(idx.regions))
    if task.type in QA_TYPES:
        out = solve_qa(task, workdir, idx, llm=llm, run_id=run_id, window=window,
                       multi_agent=multi_agent)
    else:
        out = solve_edit(task, workdir, idx, llm=llm, pi=pi, run_id=run_id, window=window,
                         multi_agent=multi_agent)
    out.meta.update(cards=cards_dir is not None, multi_agent=multi_agent,
                    regions=len(idx.regions), map_tokens=tokens.estimate(idx.repo_map))
    return out
