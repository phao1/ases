"""ASES core (group C): solve tasks with many small-window LLM calls over a lossless index.

Every LLM call made here fits in `window` tokens (estimated before sending; the gateway enforces
the hard cap). The orchestrator never sees the whole repository: it sees a repo map, its own
scratchpad (which it rewrites every step), and the last few tool observations. Exact source,
constants and call edges come from deterministic tools (`read_symbol`, `grep`, `callers`, ...),
so numbers are always read from the code itself, not from paraphrases.

Flows
- QA (T2/T6/T7/T8/R6): read/trace loop → `answer`.
- Edit (T1/T3/T4/R4): tests → trace → `replace` (exact edit applied deterministically) or `delegate`
  (a Pi worker edits one file) → `run_tests` → `done`.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from difflib import unified_diff
from pathlib import Path
from threading import Event

from ases import tokens
from ases.agents.isolation import Isolation
from ases.agents.kernels import Kernel
from ases.bench.real.suite import check_repair
from ases.bench.schema import QA_TYPES, SYNTHDOCS_TYPES, Task
from ases.config import Budget, SWEEP_MIN_REGIONS
from ases.core import git_patch, repository_tools, source_trace, tools
from ases.core.answer_review import AUDIT_TYPES, AnswerReview, Disputes
from ases.core.bash import BashResult
from ases.core.call_budget import CallBudget, account
from ases.core.consult import CONSULT_TOOL, consult
from ases.core.context_sources import log_address
from ases.core.edit_opening import OpeningReport, opening_review
from ases.core.edit_plan import EditPlan
from ases.core.edit_recovery import SUITE_GUIDANCE, EditRecovery
from ases.core.expert_messages import STRUCTURED_ADDRESSES
from ases.core.experts import ask_region
from ases.core.grep import GREP_TOOL, TOOLS_VERSION, GrepResult, search
from ases.core.handoff import Address, Claim, HandoffRecorder
from ases.core.handoff_context import OrchestratorHandoff, PromptView, evidence_addresses, text_claims, worker_claims
from ases.core.messages import ProtocolVersion
from ases.core.protocol import Action, parse_action
from ases.core.protocol_run import ProtocolRun, ToolResult, answer_items, board_tools, protocol_run
from ases.core.question_split import QuestionSplit, split_for_question
from ases.core.region_directory import LIST_REGIONS_TOOL, list_regions, region_directory
from ases.core.review_source import ReviewSource
from ases.core.sweep import sweep
from ases.core.techniques import Techniques
from ases.core.trace import TraceRecorder
from ases.core.working_set import WorkingSet
from ases.gateway.chat import estimate_prompt
from ases.gateway.output import call_scope
from ases.gateway.client import ReasoningOverflow, BudgetExhausted, ContextOverflow, LLMClient, LLMError
from ases.index import codegraph, partition, repomap
from ases.java_source import decode_java, normalize_newlines
from ases.knowledge import IndexProfile, resolve
from ases.knowledge.address import Address as SourceAddress
from ases.knowledge.graph import build as build_knowledge_graph
from ases.knowledge.logs import is_log
from ases.knowledge.resolve import resolve_page
from ases.knowledge.spans import SourceFile
from ases.knowledge.view import KnowledgeView, build_view
from ases.platform import run_git
from ases.repository import MAX_SOURCE_BYTES, repo_path

MAX_OUTPUT = 1500          # tokens reserved for each orchestrator reply
ActionObserver = Callable[[Action, str | None], None]
BashTool = Callable[[Path, dict, int, tuple[Path, ...]], BashResult]


@dataclass(frozen=True)
class EditOptions:
    tool_mode: bool = False
    bash: BashTool | None = None
    defer_index: bool = False
    show_map: bool = True
    tool_names: Mapping[str, str] | None = None
    on_split: Callable[[], None] | None = None
    recovery: EditRecovery | None = None
    on_opening: Callable[[OpeningReport], None] | None = None


class PromptOverflow(ValueError):
    """The fixed parts of a prompt exceed the available context."""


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
    answer: int | str | list[str] | None = None
    scratchpad: str = ""


@dataclass
class Index:
    graph: codegraph.CodeGraph
    repo_map: str
    regions: list[partition.Region]
    budgets: "Budgets"
    knowledge: KnowledgeView | None = None
    omit: tuple[Path, ...] = ()
    question_splits: dict[str, QuestionSplit] = field(default_factory=dict, init=False, repr=False, compare=False)

    @property
    def profile(self) -> IndexProfile:
        return "knowledge" if self.knowledge is not None else "code"


def index_for_window(graph: codegraph.CodeGraph, window: int, *, cards: dict[str, str] | None = None,
                     omit: tuple[Path, ...] = ()) -> Index:
    b = Budgets.for_window(window)
    regions = partition.regions(graph, cap_tokens=b.region_cap)
    return Index(graph=graph, repo_map=repomap.render(graph, cards, budget_tokens=b.map_max),
                 regions=regions, budgets=b, omit=omit)


def _flat_map(idx: Index) -> str:
    return region_directory(idx.regions, idx.budgets.map_max)[0]


def _tree_depth(tree: object) -> int:
    """Longest root->leaf depth of a KnowledgeTree (iterative, cycle-safe)."""
    nodes = getattr(tree, "nodes", {}) or {}
    root = getattr(tree, "root", None)
    if root is None or root not in nodes:
        return 0
    depth, stack, seen = 0, [(root, 0)], set()
    while stack:
        node_id, level = stack.pop()
        if node_id in seen:
            continue
        seen.add(node_id)
        depth = max(depth, level)
        node = nodes.get(node_id)
        for child in getattr(node, "children", ()) or ():
            stack.append((child, level + 1))
    return depth


def index_trace_args(index: "Index", *, event: str, trigger: str, window: int = 0) -> dict:
    """Structured summary of an index build/cache decision (design §3)."""
    args = {
        "event": event, "trigger": trigger, "index_profile": index.profile, "window": window,
        "files": len(getattr(index.graph, "files", {}) or {}),
        "symbols": len(getattr(index.graph, "symbols", {}) or {}),
        "regions": [{"id": r.id, "files": len(r.files), "tokens": r.tokens, "oversized": r.oversized}
                    for r in index.regions],
    }
    tree = getattr(index.knowledge, "tree", None) if index.knowledge is not None else None
    if tree is not None:
        args["tree_nodes"] = len(getattr(tree, "nodes", {}) or {})
        args["tree_depth"] = _tree_depth(tree)
    return args


def trace_index(trace: "TraceRecorder | None", index: "Index", *, event: str = "index",
                trigger: str = "solve", window: int = 0) -> None:
    """Emit one ``index`` event (build/rebuild/cache-hit) with counts and partition detail."""
    if trace is not None:
        trace.instant("index", "index", args=index_trace_args(index, event=event, trigger=trigger, window=window),
                      agent="orchestrator")


def _indexed_techniques(techniques: Techniques, idx: Index, protocol: ProtocolVersion | None, *,
                        multi_agent: bool, qa: bool) -> Techniques:
    selected = techniques.with_aliases(protocol=protocol).for_run(default_index=idx.profile,
                                                                 multi_agent=multi_agent, qa=qa,
                                                                 regions=len(idx.regions))
    if selected.index != idx.profile:
        raise ValueError(f"index={selected.index} contradicts the supplied {idx.profile} index")
    return selected


def build_index(workdir: Path, *, llm: LLMClient | None, run_id: str, window: int,
                cards_dir: Path | None = None, include_tests: bool = False,
                paths: Collection[Path] | None = None, profile: IndexProfile = "code",
                halo_tokens: int = 0, summaries: bool = False, previous: Index | None = None,
                omit: tuple[Path, ...] = (), trace: "TraceRecorder | None" = None,
                trigger: str = "solve") -> Index:
    if profile == "knowledge":
        if cards_dir is not None:
            cards_dir = cards_dir.resolve()
            root = workdir.resolve()
            if cards_dir == root:
                cards_dir = cards_dir / ".ases" / "knowledge-summaries"
            if cards_dir.is_relative_to(root):
                omit = tuple(dict.fromkeys((*omit, cards_dir)))
        graph = build_knowledge_graph(workdir, paths=paths, omit=omit, include_tests=include_tests)
        b = Budgets.for_window(window)
        view = build_view(graph, region_cap=b.region_cap, window=window, run_id=run_id,
                          halo_tokens=halo_tokens, omit=omit, summaries=summaries, llm=llm,
                          summary_cache=cards_dir, previous=previous.knowledge if previous else None)
        idx = Index(graph.code, view.tree.render(b.map_max), view.regions, b, view)
        trace_index(trace, idx, event="index_build", trigger=trigger, window=window)
        return idx
    if profile != "code":
        raise ValueError("Unknown index profile")
    graph = codegraph.build(workdir, include_tests=include_tests, paths=paths)
    cards: dict[str, str] = {}
    if llm is not None and cards_dir is not None:
        from ases.index.cards import build_cards
        cards = build_cards(graph, llm, run_id=f"{run_id}.index", window=window, cache_dir=cards_dir)
    idx = index_for_window(graph, window, cards=cards, omit=omit)
    trace_index(trace, idx, event="index_build", trigger=trigger, window=window)
    return idx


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
{grep_tool}
- callers {"symbol": "pkg.module.func"}        -> who calls it
- calc {"expr": "(4480 - 59) * 87 // 100"}      -> exact integer arithmetic (Python semantics: // floors)
{ask_region}- answer {"value": <integer, string, or list of strings>, "derivation": "<reasoning with file:line>"}
For numeric questions, work like a careful interpreter: follow the call chain from the entry point, apply each
operation in order to the running value, and record intermediate values in the scratchpad.
Never do arithmetic in your head: compute every intermediate value with calc (you may batch
the whole chain into one calc expression once you have read all steps).
""".replace("{grep_tool}", GREP_TOOL)

EDIT_TOOLS = """\
Tools:
- read_symbol {"symbol": "pkg.module.func"}  -> exact source + constants used (with values) + callees
{grep_tool}
- callers {"symbol": "pkg.module.func"} / impact {"symbol": "..."} -> direct / transitive callers
- run_tests {}                                  -> runs the test suite, returns failures
- replace {"file": "relpath.py", "old": "<exact existing text>", "new": "<replacement>"}
      exact single-occurrence replacement applied by the system (copy `old` verbatim from read_symbol output, including indentation)
{delegate}- done {"summary": "..."}                       -> finish (only after run_tests passes)
Fix the root cause, not the test. Keep all existing tests passing. Make minimal edits.
""".replace("{grep_tool}", GREP_TOOL)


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
EXPAND_TOOL = ('- expand {"node": "node ID from the map", "page": 1} '
               '-> child outlines and their addresses (page optional)\n')
KNOWLEDGE_READ_TOOL = '- read {"address": "path#heading", "page": 1} -> numbered original source (page optional)\n'
ADDRESS_GUIDANCE = """\
Cite evidence by address: path:L10-42, path#heading/sub-heading, sym:pkg.mod.func, key:path#a.b.c, or path.
"""
BASH_TEST_GUIDANCE = ("Run relevant tests with Bash. Reproduce the problem first. "
                      "After editing, done requires a passing full suite without pipes or filters.\n")


def _system(kind: str, multi_agent: bool = True, *, sweeping: bool = False,
            paged_regions: bool = False, user_task: bool = False, knowledge: bool = False,
            protocol: ProtocolVersion = "v1", consulting: bool = True, verifying: bool = True,
            hierarchy: bool = True, file_tools: bool = False, java: bool = False, can_delegate: bool = True,
            tool_mode: bool = False, can_bash: bool = False, manual_tests: bool = False,
            tool_names: Mapping[str, str] | None = None) -> str:
    """`multi_agent=False` is the C1 ablation: same tools and loop, no helper agents."""
    role = ("You are the orchestrator of ASES, answering questions about a Python repository."
            if kind == "qa" else
            "You are the orchestrator of ASES, changing a Python repository to complete a task.")
    region_tools = ASK_REGION_TOOL if multi_agent else ""
    if knowledge:
        example = '"region ID from the tree"' if hierarchy else '"region ID from the map"'
        region_tools = region_tools.replace('"r3"', example).replace(
            "verify its claims with read_symbol", "verify its claims with read")
    if not verifying:
        region_tools = region_tools.replace(" (verify its claims with read_symbol)", "").replace(
            " (verify its claims with read)", "")
    if sweeping and multi_agent:
        region_tools += SWEEP_TOOL
    if paged_regions:
        region_tools += LIST_REGIONS_TOOL
    tools_text = (QA_TOOLS if kind == "qa" else EDIT_TOOLS).replace(
        "{ask_region}", region_tools).replace(
        "{delegate}", DELEGATE_TOOL if multi_agent and can_delegate else "")
    if kind == "qa" and multi_agent and not knowledge:
        guidance = SWEEP_AUDIT_GUIDANCE if sweeping else AUDIT_GUIDANCE
        if not verifying:
            end = " Then verify" if sweeping else " An expert candidate"
            guidance = guidance.split(end, 1)[0] + " Combine the findings in your answer."
        tools_text += guidance + "\n"
    rules = COMMON_RULES
    if knowledge:
        role = role.replace("a Python repository", "a repository containing code, documents and configuration")
        rules = rules.replace("file:line evidence", "source addresses")
        tools_text = tools_text.replace("reasoning with file:line", "reasoning with source addresses")
        tools_text += "\n" + (EXPAND_TOOL if hierarchy else "") + KNOWLEDGE_READ_TOOL
        if hierarchy and verifying:
            tools_text += "Browse from the map to an outline, then read the original source before drawing conclusions.\n"
        elif hierarchy:
            tools_text += "Browse from the map to an outline to locate source addresses.\n"
        elif verifying:
            tools_text += "Read the original source before drawing conclusions.\n"
        tools_text += ADDRESS_GUIDANCE
        if multi_agent:
            if kind == "edit":
                tools_text += region_tools
            location = "hierarchy" if hierarchy else "map"
            tools_text += f"Use the region identifier shown in the {location} when calling ask_region.\n"
            if sweeping:
                tools_text += "Use sweep to search for similar implementation findings across regions."
                tools_text += " Verify leads with read.\n" if verifying else "\n"
        elif kind == "edit" and paged_regions:
            tools_text += LIST_REGIONS_TOOL
    if user_task or file_tools:
        role = role.replace("a Python repository", "a repository")
        tools_text += "\n" + repository_tools.QA_FILE_TOOLS
        if file_tools and protocol == "v1":
            tools_text += KNOWLEDGE_READ_TOOL + ADDRESS_GUIDANCE
        if kind == "edit" and user_task:
            tools_text += '- create_file {"file": "relative/path", "content": "..."} -> create a new text file\n'
    if protocol == "v2":
        rules = rules.replace("your own SCRATCHPAD\n(your only long-term memory — you must rewrite it every turn),",
                              "the shared BOARD, your own SCRATCHPAD,")
        rules = rules.replace("updated notes: facts so far with file:line evidence and remaining plan",
                              "updated plan and working notes. Store source-backed facts on the board")
        rules = rules.replace("updated notes: facts so far with source addresses and remaining plan",
                              "updated plan and working notes. Store source-backed facts on the board")
        tools_text = tools_text.replace("record every region's candidates in the scratchpad",
                                        "check every region's candidates on the board")
        if not knowledge:
            tools_text += ('- read {"address": "path:L10-42", "page": 1} -> numbered original source. '
                           'Also accepts path, sym:pkg.mod.func, path#heading or key:path#a.b.\n')
            if kind == "edit" and multi_agent:
                tools_text += region_tools.removesuffix(LIST_REGIONS_TOOL)
        tools_text += board_tools(verifying)
        if multi_agent and consulting:
            help_text = CONSULT_TOOL
            if knowledge and not hierarchy:
                help_text = help_text.replace("a node or region ID", "a region ID")
            if file_tools:
                help_text = ('- consult {"question": "...", "rounds": [{"scope": "r0", "ask": "..."}]}\n'
                             '  -> Pass addressed premises between rounds over code regions. '
                             'Use the file tools for docs and settings.\n')
            if not verifying:
                help_text = help_text.replace("Check addressed findings and resolve conflicts", "Resolve conflicts")
            tools_text += help_text
    if java:
        if knowledge:
            role = role.replace("containing code", "containing Java source and other code")
        else:
            role = role.replace("a repository" if user_task or file_tools else "a Python repository",
                                "a repository with Java source")
        tools_text = (tools_text.replace("relpath.py", "relpath.java")
                      .replace("pkg.module.func", "pkg.Type.method").replace("pkg.mod.func", "pkg.Type.method")
                      .replace("<python regex>", "<regular expression>")
                      .replace("matching lines file:line", "matching source and Java configuration lines file:line")
                      .replace("Python semantics: // floors", "// floors")
                      .replace("the Python symbol map", "the symbol map"))
        tools_text += "For a Java method with overloads, use one of the full IDs returned by read_symbol.\n"
    if tool_mode:
        rules = rules.split("\nReply with exactly ONE JSON object", 1)[0]
        rules += ("\nCall exactly one function per turn. Use its scratchpad argument for your updated plan and "
                  "working notes. Store source-backed facts on the board when available.\n")
        tools_text = ("Browse from the map to an outline, then read the original source. "
                      "Fix the root cause in small edits. Keep tests passing.\n")
        if knowledge or protocol == "v2":
            tools_text += ADDRESS_GUIDANCE
        if tool_names is not None:
            if not multi_agent:
                role = role.replace("the orchestrator of ASES", "ASES")
            if "read_symbol" not in tool_names:
                rules = rules.replace("a repository map, ", "")
                if "expand" in tool_names:
                    tools_text = tools_text.replace("Browse from the map", "Browse from node root")
            if "board" not in tool_names:
                rules = rules.replace(" Store source-backed facts on the board when available.", "")
            if "expand" not in tool_names:
                tools_text = tools_text.replace("Browse from the map to an outline, then read the original source.",
                                                "Inspect the relevant source.")
            if "read" not in tool_names:
                rules = rules.replace("you have not read", "you have not inspected")
                tools_text = tools_text.replace(ADDRESS_GUIDANCE, "Cite evidence by file path and line range.\n")
                if "board" in tool_names and verifying:
                    tools_text += "Use Read to inspect each claim's evidence before reviewing the claim on the board.\n"
            if "list_regions" in tool_names:
                tools_text += "Use list_regions to page through the repository directory.\n"
            if "ask_region" in tool_names and paged_regions:
                tools_text += "Use region IDs from that directory when calling ask_region.\n"
        if multi_agent and (tool_names is None or "ask_region" in tool_names):
            tools_text += "For cross-component work use ask_region and verify its evidence.\n"
        if manual_tests:
            tools_text += BASH_TEST_GUIDANCE
    elif can_bash:
        tools_text += '- bash {"command": "...", "timeout": 120} -> run a shell command (timeout optional)\n'
        if manual_tests:
            tools_text = re.sub(r"^- run_tests .*\n", "", tools_text, flags=re.MULTILINE)
            tools_text = tools_text.replace("finish (only after run_tests passes)", "finish")
            tools_text += BASH_TEST_GUIDANCE
    return f"{role}\n\n{rules}\n{tools_text}"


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
    obs_actions: list[str] = field(default_factory=list)
    evicted: set[int] = field(default_factory=set)
    working: WorkingSet = field(default_factory=WorkingSet)


def _compose_segments(system: str, the_map: str, st: LoopState, obs: list[str], kept: list[int],
                      board: object | None, map_shrunk: bool, window: int, budget: int, *,
                      offset: int = 0) -> dict:
    """Token account for one assembled prompt (segment-attributed; sums to ``total_tokens``)."""
    items = [{"index": index, "global_index": index, "tokens": tokens.estimate(text), "kept": True,
              "action": st.obs_actions[index] if index < len(st.obs_actions) else ""}
             for index, text in zip(kept, obs, strict=True)]
    segments = [
        {"kind": "system", "tokens": tokens.estimate(system), "kept": True},
        {"kind": "map", "tokens": tokens.estimate(the_map), "kept": True, "truncated": map_shrunk},
        {"kind": "task", "tokens": tokens.estimate(st.task_text), "kept": True},
        {"kind": "observations", "tokens": sum(item["tokens"] for item in items), "kept": True, "items": items},
    ]
    if board is not None:
        segments.append({"kind": "board", "tokens": tokens.estimate(board.text), "kept": True})
    segments.append({"kind": "scratchpad", "tokens": tokens.estimate(st.scratchpad or "(empty)"), "kept": True})
    total = sum(segment["tokens"] for segment in segments)
    return {"window": window, "budget": budget, "total_tokens": total, "segments": segments, "offset": offset}


def _prompt_size(messages: list[dict], *, tool_mode: bool) -> int:
    return estimate_prompt({"messages": messages}) if tool_mode else sum(tokens.estimate(m["content"]) for m in messages)


def _compose(system: str, repo_map: str | None, st: LoopState, window: int, b: "Budgets", *,
             view: PromptView | None = None, context: ProtocolRun | None = None,
             tool_mode: bool = False, recovery: EditRecovery | None = None,
             trace: TraceRecorder | None = None) -> list[dict]:
    """Preserve cited observations under the selected policy and enforce the final wire budget."""
    budget = window - MAX_OUTPUT - 200
    working = st.working
    working.sync(st.observations, st.obs_actions)
    limit = b.obs_keep
    the_map = repo_map
    board_budget = min(window // 6, b.obs_max)
    board = context.board.render(board_budget) if context is not None else None
    instruction = "Call exactly one function." if tool_mode else "Reply with one JSON object."
    if recovery is not None and (recovery.verify_now or recovery.cutoffs or recovery.focused
                                 or recovery.closing or recovery.repeated_read):
        instruction = recovery.instruction()
        if recovery.compact:
            # Keep the recovery anchor and any pinned observations, retaining their source indices.
            limit = min(limit, len(recovery.streak) + 2)
    if recovery is not None and recovery.behavior is not None and not recovery.verify_now and not recovery.closing:
        guidance = recovery.behavior.guidance(st.steps, recovery.last_change_step,
                                             suite_passed=recovery.verified_test_step == st.steps)
        if guidance:
            instruction += " " + guidance
    history = recovery.history if recovery is not None and not recovery.compact else None
    kept = working.choose(limit, st.scratchpad, board.text if board else "")
    obs = [st.observations[i] for i in kept]
    catalog_budget = 0 if tool_mode else min(300, budget // 12)
    initial = set(kept)
    started = trace.now() if trace is not None else 0
    if trace is not None:
        # Only report observations that leave the working set this step (not the whole backlog).
        for index in range(len(st.observations)):
            if index in initial or index in st.evicted:
                continue
            st.evicted.add(index)
            trace.record("evict", "context", args={"index": index, "address": str(working.keys[index]),
                                                   "reason": "lru" if working.space.addressed else "fifo_obs_keep",
                                                   "tokens": tokens.estimate(st.observations[index]),
                                                   "action": st.obs_actions[index] if index < len(st.obs_actions) else ""},
                         agent="orchestrator")
    map_shrunk = False
    map_evicted = False
    obs_truncated = False
    while True:
        # Stable parts first, append-only observations next, the rewritten scratchpad last: this
        # keeps the provider's prefix cache valid from one step to the next.
        catalog, summaries = working.catalog(kept, catalog_budget)
        prefix = (f"# Repository map\n{the_map}\n\n" if the_map is not None else "") + f"# Task\n{st.task_text}\n\n"
        user = (prefix + "".join(f"# Observation {i + 1} (most recent last)\n{o}\n\n" for i, o in enumerate(obs))
                + (f"# BOARD\n{board.text}\n\n" if board is not None else "")
                + catalog + f"# SCRATCHPAD (yours, from last turn)\n{st.scratchpad or '(empty)'}\n\n"
                + f"# Step {st.steps + 1}. {instruction}")
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if _prompt_size(msgs, tool_mode=tool_mode) <= budget:
            # Fit the original suffix first. Replacing a page must not bring
            # even older, already evicted observations back into the prompt.
            if history is not None:
                projected = [text if working.keys[i] in working.space.pinned else history.project([text], i)[0]
                             for i, text in zip(kept, obs, strict=True)]
                history = None
                if projected != obs:
                    obs = projected
                    continue
            if view is not None:
                view.observations = obs
                view.indices = kept.copy()
                view.offset = kept[0] if kept else len(st.observations)
                view.scratchpad = st.scratchpad
                view.has_map = bool(the_map)
                if board is not None:
                    view.board_claims = [entry.handoff("retained") for entry in board.entries]
            if trace is not None:
                st.evicted.difference_update(kept)
                offset = kept[0] if kept else len(st.observations)
                info = _compose_segments(system, the_map or "", st, obs, kept, board, map_shrunk,
                                         window, budget, offset=offset)
                working.snapshot(info, system, the_map or "", st.task_text, board.text if board else "",
                                 st.scratchpad or "(empty)", kept, obs, catalog, summaries, prefix, trace)
                trace.record("compose", "context", dur_us=trace.now() - started, args=info,
                             agent="orchestrator")
                trace.instant("window", "context",
                              args={"used": info["total_tokens"], "budget": budget, "window": window},
                              agent="orchestrator")
            return msgs
        victim = working.victim(kept)
        if catalog:
            catalog_budget = 0
        elif len(obs) > 1 and victim is not None:
            dropped = kept.pop(victim)
            obs.pop(victim)
            if trace is not None and dropped not in st.evicted:
                st.evicted.add(dropped)
                trace.record("evict", "context", args={"index": dropped, "address": str(working.keys[dropped]),
                                                       "reason": "token_budget",
                                                       "tokens": tokens.estimate(st.observations[dropped]),
                                                       "action": st.obs_actions[dropped] if dropped < len(st.obs_actions) else ""},
                             agent="orchestrator")
        elif the_map and (len(the_map) > 400 or tool_mode and not obs or victim is None and obs):
            before_map = tokens.estimate(the_map)
            smaller = before_map * 2 // 3
            the_map = tokens.truncate_to(the_map, smaller if tool_mode or victim is None and obs else max(100, smaller),
                                         marker="\n[...map truncated]")
            map_shrunk = True
            if trace is not None and not map_evicted:
                map_evicted = True
                trace.record("evict", "context", args={"reason": "map_shrink", "before_tokens": before_map,
                                                       "after_tokens": tokens.estimate(the_map)},
                             agent="orchestrator")
        elif obs and victim is not None and tokens.estimate(obs[0]) > 200:
            before_obs = tokens.estimate(obs[0])
            idx0 = kept[0]
            obs = [tokens.truncate_to(obs[0], max(200, tokens.estimate(obs[0]) // 2))]
            if trace is not None and not obs_truncated:
                obs_truncated = True
                trace.record("evict", "context", args={"reason": "obs_truncated", "index": idx0,
                                                       "before_tokens": before_obs,
                                                       "after_tokens": tokens.estimate(obs[0]),
                                                       "action": st.obs_actions[idx0] if idx0 < len(st.obs_actions) else ""},
                             agent="orchestrator")
        elif obs and victim is not None:
            dropped = kept.pop(0)
            obs = []
            if trace is not None and dropped not in st.evicted:
                st.evicted.add(dropped)
                trace.record("evict", "context", args={"index": dropped, "address": str(working.keys[dropped]),
                                                       "reason": "token_budget",
                                                       "tokens": tokens.estimate(st.observations[dropped]),
                                                       "action": st.obs_actions[dropped] if dropped < len(st.obs_actions) else ""},
                             agent="orchestrator")
        elif board is not None and context is not None and board_budget > 0:
            board_budget //= 2
            board = context.board.render(board_budget)
            if trace is not None:
                trace.instant("evict", "context",
                              args={"reason": "board_budget", "budget": board_budget},
                              agent="orchestrator")
        else:
            if trace is not None:
                trace.instant("context.overflow", "context", args={"budget": budget, **working.space.account()})
            raise PromptOverflow("Task and instructions exceed the available context window")


def _llm_action(llm: LLMClient, msgs: list[dict], *, run_id: str, window: int,
                stop_on_overflow: bool = False, on_delivered: Callable[[], None] | None = None,
                tool_mode: bool = False,
                trace: TraceRecorder | None = None, agent: str = "orchestrator",
                trigger: str | None = None) -> Action:
    started = trace.now() if trace is not None else 0
    try:
        with call_scope(agent) as request_id:
            res = llm.chat(msgs, run_id=run_id, window=window, max_tokens=MAX_OUTPUT, json_mode=not tool_mode)
    except (ContextOverflow, ReasoningOverflow) as exc:
        if trace is not None:
            trace.record("llm_call", "llm", dur_us=trace.now() - started,
                         args={"overflow": True, "input": msgs, "run_id": run_id, "request_id": request_id,
                               "error": "reasoning_overflow" if isinstance(exc, ReasoningOverflow) else "context_overflow"},
                         agent=agent, trigger=trigger)
        if stop_on_overflow or isinstance(exc, ReasoningOverflow):
            raise
        return Action("invalid", {"error": "context overflow; observations were trimmed"})
    except (LLMError, BudgetExhausted, OSError, RecursionError) as exc:
        if trace is not None:
            trace.record("llm_call", "llm", dur_us=trace.now() - started,
                         args={"run_id": run_id, "request_id": request_id, "input": msgs,
                               "error": type(exc).__name__}, agent=agent, trigger=trigger)
        raise
    if on_delivered is not None:
        on_delivered()
    if trace is not None:
        usage = getattr(res, "usage", {}) or {}
        prompt_tokens = usage.get("prompt_tokens",
                                  tokens.estimate("".join(str(m.get("content", "")) for m in msgs)))
        trace.record("llm_call", "llm", dur_us=trace.now() - started, args={
            "run_id": run_id, "request_id": request_id,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": usage.get("completion_tokens", tokens.estimate(getattr(res, "text", ""))),
            "cache_hit": usage.get("prompt_cache_hit_tokens"),
            "cache_miss": usage.get("prompt_cache_miss_tokens"),
            "input": msgs,
            "output": getattr(res, "text", ""),
        }, agent=agent, trigger=trigger)
    action = parse_action(res.text)
    if tool_mode and action.action == "invalid" and not res.text.lstrip().startswith(("{", "[", "```")):
        if prose := res.text.strip():
            return Action("prose", {"summary": prose})
    if trace is not None and action.action == "invalid":
        trace.instant("decision_parse", "parse",
                      args={"reason": action.args.get("error"), "output_head": res.text[:200]},
                      agent=agent, trigger=trigger)
    return action


def _remember(st: LoopState, action: Action, b: "Budgets") -> None:
    pad = action.scratchpad
    if isinstance(pad, str) and pad.strip():
        st.scratchpad = tokens.truncate_to(pad.strip(), b.scratch_max)


def _observation_head(action: Action) -> str:
    args = action.args
    if action.action == "grep":
        # Keep the budget and the page boundaries stable as the page argument changes.
        args = {key: args[key] for key in sorted(args) if key != "page"}
    return f"[{action.action} {json.dumps(args, ensure_ascii=False)[:200]}]\n"


def grep_observation(action: Action, workdir: Path, budgets: Budgets, *, all_sources: bool = False,
                     omit: tuple[Path, ...] = (), skip_logs: bool = False) -> GrepResult:
    return search(workdir, action.args, max_tokens=budgets.obs_max, heading=_observation_head(action),
                  all_sources=all_sources, omit=omit, skip_logs=skip_logs)


def _activity(on_event: Callable[[dict], None] | None, kind: str, detail: str) -> None:
    if on_event is not None:
        on_event({"type": "activity", "kind": kind, "detail": detail[:300]})


def _action_event(on_event: Callable[[dict], None] | None, action: Action) -> None:
    if on_event is not None:
        _activity(on_event, action.action,
                  f"{action.action} {json.dumps(action.args, ensure_ascii=False)}")


def _take_turn(system: str, idx: Index, st: LoopState, *, llm: LLMClient, run_id: str, window: int,
               stop_on_overflow: bool, on_event: Callable[[dict], None] | None,
               handoff: OrchestratorHandoff | None, context: ProtocolRun | None = None,
               flat_map: str | None = None, tool_mode: bool = False,
               show_map: bool = True, recovery: EditRecovery | None = None,
               trace: TraceRecorder | None = None, trigger: str | None = None) -> tuple[Action, PromptView | None]:
    history = recovery.history if recovery is not None else None
    view = PromptView() if handoff is not None or context is not None or history is not None else None
    delivered = None
    if view is not None:
        def delivered() -> None:
            if history is not None:
                history.delivered(view.observations, view.offset, view.indices)
            if context is not None:
                context.delivered(view, st.steps, started, graph=idx.graph)
            if handoff is not None:
                handoff.prompt(view, st.steps, started)
    retries = 3 if tool_mode and stop_on_overflow else 0
    compose_window = window
    while True:
        repo_map = (idx.repo_map if flat_map is None else flat_map) if show_map else None
        msgs = _compose(system, repo_map, st, compose_window,
                        idx.budgets, view=view, context=context, tool_mode=tool_mode, recovery=recovery, trace=trace)
        if recovery and recovery.plan and view:
            recovery.plan.prepare(st.steps + 1, view, ordinary=not (recovery.closing or recovery.verify_now))
        started = time.time() if view is not None else 0.0
        try:
            action = _llm_action(llm, msgs, run_id=run_id, window=window, stop_on_overflow=stop_on_overflow,
                                 on_delivered=delivered, tool_mode=tool_mode, trace=trace, trigger=trigger)
            break
        except ContextOverflow:
            if not retries:
                raise
            compose_window = _prompt_size(msgs, tool_mode=tool_mode) * 85 // 100 + MAX_OUTPUT + 200
            retries -= 1
    if trace is not None and action.action != "invalid":
        trace.instant("decision", "decision", args={
            "step": st.steps,
            "action": action.action,
            "args": {k: (v if len(str(v)) < 300 else str(v)[:300]) for k, v in action.args.items()},
            "scratchpad": action.scratchpad,
            "trigger": trigger,
        }, agent="orchestrator", trigger=trigger)
    _action_event(on_event, action)
    _remember(st, action, idx.budgets)
    if handoff is not None and isinstance(action.scratchpad, str):
        handoff.notes(st.steps, action.scratchpad)
    return action, view


def _observe(st: LoopState, action: Action, result: str | ToolResult, b: "Budgets",
             handoff: OrchestratorHandoff | None = None, context: ProtocolRun | None = None,
             sources: source_trace.SourceTrace | None = None, trace: TraceRecorder | None = None) -> None:
    heading = _observation_head(action)
    if isinstance(result, ToolResult):
        if context is not None:
            context.observe(len(st.observations), action.action, heading, result)
        text = result.text
    else:
        text = result
    tracked_by_protocol = context is not None and (
        action.action in {"read", "read_symbol", "ask_region", "sweep", "consult"}
        or action.action == "read_file" and isinstance(result, ToolResult)
    )
    if handoff is not None and not tracked_by_protocol:
        handoff.observe(len(st.observations), action.action, heading, result if isinstance(result, ToolResult) else None)
    st.working.sync(st.observations, st.obs_actions)
    projected_budget = b.obs_max
    if st.working.space.addressed and action.action in {"ask_region", "consult", "sweep", "delegate"}:
        projected_budget = min(projected_budget, 768)
    rendered = tokens.truncate_to(heading + text, projected_budget)
    item = st.working.observe(len(st.observations), action.action, rendered, action.args, full=heading + text)
    if trace is not None:
        trace.instant("context.handoff" if item.kind == "agent" else "context.observe", "context",
                      args={**item.metadata(), "step": st.steps, "projected_tokens": tokens.estimate(rendered),
                            "archive_id": trace.space.archive.id if trace.space.archive else None,
                            "truncated": rendered != item.content}, agent=action.action)
    if item.kind == "agent" and handoff is not None:
        handoff.recorder.record("claim", step=st.steps, src=action.action, dst="orchestrator",
                                context_address=str(item.address), addresses=map(log_address, map(str, item.refs)))
    st.observations.append(rendered)
    st.obs_actions.append(action.action)
    # A truncated pattern or selector can replay a different grep. Keep these arguments as JSON.
    args = (action.args.copy() if action.action == "grep" else
            {k: (v if len(str(v)) < 300 else str(v)[:300]) for k, v in action.args.items()})
    st.trace.append({"step": st.steps, "action": action.action, "args": args,
                     "tokens": tokens.estimate(heading + text)})
    if sources is not None:
        sources.observe(st.trace[-1], action, st.observations[-1].removeprefix(heading))


def source_tool(action: Action, idx: Index, workdir: Path, budget: int, *, context: ProtocolRun | None,
                recorder: HandoffRecorder | None = None, file_tools: bool = False, user_task: bool = False,
                track_file_reads: bool = False) -> str | ToolResult | None:
    """Deterministic source reads shared with offline replay."""
    a, g, view = action.args, idx.graph, idx.knowledge
    if context is not None and action.action in {"read", "read_symbol"}:
        return context.read(action.action, a, g, budget)
    if action.action == "read" and (view is not None or file_tools):
        options = {"page": a.get("page", 1), "max_tokens": budget, "graph": g, "omit": view.omit if view else (),
                   "extended": view is not None}
        address = a.get("address", "")
        if recorder is None:
            return resolve(workdir, address, **options)
        page, source = resolve_page(workdir, address, **options)
        return ToolResult.source(source, page) if source is not None else page.text
    if (user_task or file_tools) and action.action in {"list_files", "read_file"}:
        omit = context.omit if context is not None else view.omit if view else idx.omit
        try:
            if action.action == "list_files":
                return repository_tools.list_paths(workdir, str(a.get("prefix", "")), int(a.get("page", 1)), omit=omit)
            name, start = str(a.get("file", "")), int(a.get("start_line", 1))
            end = int(a.get("end_line", start + 79))
            if view is not None and is_log(name):
                start = max(1, start)
                address = SourceAddress("log", Path(name).as_posix(), start=start, end=min(max(start, end), start + 239))
                if context is not None:
                    return context.read("read", {"address": str(address)}, g, budget)
                page, source = resolve_page(workdir, address, max_tokens=budget, graph=g, omit=view.omit)
                return ToolResult.source(source, page) if source is not None else page.text
            return repository_tools.read_file(workdir, name, start, end, idx.budgets.obs_max, omit=omit,
                                              track=context is not None and track_file_reads)
        except (TypeError, ValueError, OverflowError):
            return "Provide integer line numbers or a page number."
    if action.action == "read_symbol":
        return tools.read_symbol(g, str(a.get("symbol", "")), max_tokens=idx.budgets.obs_max - 100)
    return None


def _common_tool(action: Action, idx: Index, workdir: Path, llm: LLMClient, run_id: str,
                 window: int, multi_agent: bool = True, *, paged_regions: bool = False,
                 user_task: bool = False, recorder: HandoffRecorder | None = None,
                 step: int = 0, context: ProtocolRun | None = None, techniques: Techniques = Techniques(),
                 file_tools: bool = False, recursive: bool = False, track_file_reads: bool = False,
                 on_split: Callable[[], None] | None = None, advisory: bool = False,
                 trace: TraceRecorder | None = None, working: WorkingSet | None = None) -> str | ToolResult | None:
    a, g = action.args, idx.graph
    view = idx.knowledge
    budget = idx.budgets.obs_max - tokens.estimate(_observation_head(action))
    if action.action == "recall" and working is not None and working.space.addressed:
        return working.recall(a, budget, trace)
    remaining = llm.remaining(1) if isinstance(llm, CallBudget) and llm.split else None
    if (remaining == 0 and action.action == "ask_region" and multi_agent):
        return "Expert call cap reached. No additional source was read."
    if action.action in {"read", "read_symbol", "read_file", "list_files"}:
        return source_tool(action, idx, workdir, budget, context=context, recorder=recorder,
                           file_tools=file_tools, user_task=user_task, track_file_reads=track_file_reads)
    if context is not None:
        if action.action == "board":
            return context.tool(a, g, step=step, budget=budget)
        if action.action == "consult" and techniques.consult == "on":
            limit, _ = Budget().c_task_caps(len(idx.regions))
            try:
                result = consult(idx, workdir, a.get("question"), a.get("rounds"), llm=llm, run_id=run_id,
                                 window=window, observation_budget=budget, board=context.board,
                                 max_calls=remaining if remaining is not None else limit - context.consult_calls,
                                 recorder=recorder, step=step,
                                 omit=context.omit, allow_nodes=view is None or techniques.global_view == "on",
                                 trace=trace)
            except ValueError as exc:
                return f"Consult: {exc}"
            context.consult_calls += result.calls
            return ToolResult(result.text, entries=result.entries)
        if action.action == "ask_region" and multi_agent:
            options = {"recursive": True} if recursive else {}
            if on_split is not None:
                options["on_split"] = on_split
            if remaining == 1 or advisory:
                options["request_limit"] = 0
            result = ask_region(idx, workdir, str(a.get("region", "")), str(a.get("question", "")),
                                llm=llm, run_id=run_id, window=window, recorder=recorder, step=step, protocol="v2",
                                trace=trace, **options)
            if result.message is None:
                return f"Expert failed: {result.error}"
            entries = context.receive((result.message,), g, step=step)
            claims = [replace(claim, id=entry.id, text=entry.claim, item=entry.item)
                      for claim, entry in zip(result.message.claims, entries, strict=True)]
            rendered = replace(result.message, claims=claims).render(budget)
            if tokens.estimate(rendered) > budget:
                return context.board.query("coverage", 1, budget).text
            return ToolResult(rendered, entries=tuple(entry for entry in entries
                                                      if (entry.item or entry.claim).strip() in rendered))
    if action.action == "expand" and view is not None and techniques.global_view == "on":
        return view.tree.expand(str(a.get("node", "")), page=a.get("page", 1), max_tokens=budget)
    if action.action == "grep":
        page = grep_observation(action, workdir, idx.budgets, all_sources=view is not None or user_task or file_tools,
                                omit=context.omit if context is not None else view.omit if view else idx.omit,
                                skip_logs=view is not None)
        return ToolResult(page.text, grep=page)
    if action.action == "calc":
        return tools.calc(str(a.get("expr", a.get("expression", ""))))
    if action.action in ("callers", "impact"):
        sym = str(a.get("symbol", ""))
        if overloads := g.overloads(sym):
            targets = [ident for ident, _ in overloads]
        elif symbol := g.definition(sym):
            targets = [symbol.id]
        else:
            cands = g.resolve(sym)
            if not cands:
                return f"Unknown symbol {sym!r}."
            sym = cands[0]
            targets = [sym]
        query = g.callers if action.action == "callers" else g.impact
        ids = sorted({caller for target in targets for caller in query(target)})
        lines = [f"{s} @ {g.symbols[s].file}:{g.symbols[s].lineno}" for s in ids if s in g.symbols]
        return f"{action.action} of {sym}:\n" + ("\n".join(lines) or "(none)")
    if action.action == "ask_region" and multi_agent:
        options = {"verify": False} if techniques.verify == "off" else {}
        if recursive:
            options["recursive"] = True
        if on_split is not None:
            options["on_split"] = on_split
        return ask_region(idx, workdir, str(a.get("region", "")), str(a.get("question", "")), llm=llm,
                          run_id=run_id, window=window, recorder=recorder, step=step, trace=trace, **options)
    if action.action == "list_regions" and paged_regions:
        return list_regions(idx.regions, a.get("page"), idx.budgets.obs_max)
    return None


# --------------------------------------------------------------------------------------------
# QA flow
# --------------------------------------------------------------------------------------------
def _format_answer(task: Task, value: object, derivation: str) -> tuple[str, str]:
    if isinstance(value, list):
        rendered = json.dumps(value, ensure_ascii=False) if task.type == "T7" else ", ".join(map(str, value))
    else:
        rendered = str(value)
    return rendered, rendered if task.type == "U2" else f"{derivation}\nANSWER={rendered}"


def _review_answer(action: Action, task: Task, value: object, derivation: str, review: AnswerReview, *,
                   resolving: bool, enforce: bool, report_conflicts: bool,
                   report_verification: bool) -> tuple[object, str, dict]:
    _, text = _format_answer(task, value, derivation)
    items = answer_items(task.type, value, text)
    if items is None and task.type in AUDIT_TYPES:
        items = []
    disputes = (review.adjudicate(value, derivation, action.args.get("evidence"), items)
                if resolving else Disputes())
    meta = {}
    if disputes.pairs or resolving and report_conflicts:
        meta["conflicts"] = disputes.counts
    if items is not None and (enforce or disputes.pairs):
        checked = review.check_items(items, disputes, verify=enforce)
        if checked.dropped:
            value = (json.dumps(checked.items, ensure_ascii=False)
                     if task.type == "U2" and isinstance(value, str) and value.lstrip().startswith("[")
                     else checked.items)
            derivation = "\n".join(filter(None, (derivation, "复核排除：" + "、".join(checked.dropped))))
        if enforce and (report_verification or checked.checked or checked.dropped or checked.unverified):
            meta["verification"] = {"checked": checked.checked, "kept": len(set(checked.items)),
                                    "dropped": len(checked.dropped), "unverified": len(checked.unverified)}
    elif disputes.pairs:
        value, derivation = review.reread(disputes, value, derivation)
        if type(value) not in {int, str}:
            value = None
        if task.type in {"T2", "T8"} and (value is None or isinstance(value, str)
                and not re.fullmatch(r"[+-]?[0-9][0-9,_]*", value.strip())):
            value, derivation = None, "复核未能确认数值。"
    if disputes.unresolved:
        undecided = "未决：" + "、".join(review.disputed_items(disputes.unresolved))
        derivation = "\n".join(filter(None, (derivation, undecided)))
    return value, derivation, meta


def solve_qa(task: Task, workdir: Path, idx: Index, *, llm: LLMClient, run_id: str, window: int,
             max_steps: int | None = None, multi_agent: bool = True,
             on_event: Callable[[dict], None] | None = None,
             stop_on_overflow: bool = False, recorder: HandoffRecorder | None = None,
             protocol: ProtocolVersion | None = None, state_dir: Path | None = None,
             techniques: Techniques = Techniques(), max_calls: int | None = None,
             on_region_count: Callable[[int], None] | None = None,
             trace: TraceRecorder | None = None) -> SolveOutcome:
    split = None
    if techniques.split == "question":
        split = split_for_question(idx, task.prompt)
        idx = split.index
    selected = _indexed_techniques(techniques, idx, protocol, multi_agent=multi_agent, qa=True)
    if on_region_count is not None:
        on_region_count(len(idx.regions))
    view = idx.knowledge
    automatic = selected.automatic_review(len(idx.regions))
    recursive = multi_agent and (selected.recursive == "on" or selected.recursive == "auto" and automatic)
    resolving = selected.protocol == "v2" and (selected.resolve == "on" or selected.resolve == "auto" and automatic)
    enforce = (selected.protocol == "v2" and task.type in AUDIT_TYPES and selected.verify == "on"
               and (resolving or selected.resolve == "off" and techniques.verify == "on"))
    if recursive or resolving or enforce:
        llm = account(llm, Budget().c_task_caps(len(idx.regions))[0] if max_calls is None else max_calls)
    sources = source_trace.SourceTrace(idx, hierarchy=selected.global_view == "on") if source_trace.enabled() else None
    with protocol_run(selected.protocol, workdir, run_id, state_dir, recorder, omit=view.omit if view else idx.omit,
                      large_python=view is None, verify=selected.verify == "on", trace=trace) as context:
        outcome = _solve_qa(task, workdir, idx, llm=llm, run_id=run_id, window=window, max_steps=max_steps,
                            multi_agent=multi_agent, on_event=on_event, stop_on_overflow=stop_on_overflow,
                            recorder=recorder, context=context, techniques=selected,
                            file_tools=techniques.index == "code" and task.type in SYNTHDOCS_TYPES,
                            recursive=recursive, resolving=resolving, enforce=enforce,
                            report_verification=selected.resolve != "auto", sources=sources, trace=trace)
        if sources is not None:
            sources.finish(outcome.meta, task.type, outcome.answer, outcome.answer_text,
                           context.board.entries.values() if context else ())
    if context is not None:
        outcome.meta["protocol"] = selected.protocol
    outcome.meta["tools_version"] = TOOLS_VERSION
    outcome.meta["techniques"] = selected.to_dict()
    if split is not None:
        shown = _flat_map(idx) if view is not None and selected.global_view == "off" else idx.repo_map
        outcome.meta.update(split={"mode": "question", "moved_files": split.moved_files,
                                   "top_files": list(split.top_files)},
                            regions=len(idx.regions), map_tokens=tokens.estimate(shown))
    return outcome


def _solve_qa(task: Task, workdir: Path, idx: Index, *, llm: LLMClient, run_id: str, window: int,
              max_steps: int | None, multi_agent: bool, on_event: Callable[[dict], None] | None,
              stop_on_overflow: bool, recorder: HandoffRecorder | None, context: ProtocolRun | None,
              techniques: Techniques, file_tools: bool, recursive: bool, resolving: bool,
              enforce: bool, report_verification: bool, sources: source_trace.SourceTrace | None,
              trace: TraceRecorder | None = None) -> SolveOutcome:
    sweeping = techniques.sweep == "on"
    consulting = techniques.consult == "on"
    verifying = techniques.verify == "on"
    step_limit = max_steps or 20 + (0 if sweeping else len(idx.regions))
    knowledge = idx.knowledge is not None
    flat = knowledge and techniques.global_view == "off"
    flat_map = _flat_map(idx) if flat else None
    region_list, paged = ("", False) if knowledge else region_directory(idx.regions, idx.budgets.map_max // 2)
    user_task = task.type == "U2"
    system = _system("qa", multi_agent, sweeping=sweeping, paged_regions=paged or flat, user_task=user_task,
                     knowledge=knowledge, protocol=techniques.protocol, consulting=consulting,
                     verifying=verifying, hierarchy=not flat, file_tools=file_tools,
                     java=_has_java(idx.graph, workdir))
    if idx.knowledge is not None and idx.knowledge.graph.kinds:
        system += STRUCTURED_ADDRESSES
    if user_task and context is None:
        system += "\nPlace your full final response in the answer action's string value, in the task's requested format."
    elif user_task:
        system += "\nPut your full final response in value using the task's requested format."
    if context is not None:
        system += "\nFor a list answer, use an array of item names when the requested format allows it."
        if verifying:
            system += " Verify each item on the board against its primary source."
    elif verifying and not (multi_agent or knowledge):
        system += "\nCheck each candidate against its primary source before answering."
    if task.type == "R6" and multi_agent:
        system += "\n" + (LOCALISATION_GUIDANCE if verifying else LOCALISATION_GUIDANCE.split(" Where", 1)[0])
    if consulting and not file_tools and task.type == "T7":
        system += "\nUse consult without rounds for the policy audit."
        if verifying:
            system += " Read the cited sources to verify the findings."
    if consulting and not file_tools and task.type == "T8":
        system += "\nUse consult to carry the checkout profile from docs into config and then check the calculation in code."
        system += " Read the cited sources and use calc for the final number." if verifying else " Use calc for the final number."
    task_text = task.prompt
    if paged:
        task_text += f"\n\nRegions\n{region_list}"
    elif multi_agent and not knowledge:
        task_text += f"\n\n(Regions for ask_region — {region_list})"
    st = LoopState(task_text=task_text)
    if trace is not None:
        st.working.space = trace.space
    handoff = OrchestratorHandoff(recorder, has_regions=bool(region_list) and (paged or multi_agent)) if recorder else None
    sweep_meta: dict[str, int] = {}
    last_action = "task_start"
    while st.steps < step_limit:
        if trace is not None:
            trace.instant("step", "context", args={"step": st.steps + 1}, agent="orchestrator")
        if st.steps == step_limit - 1 or isinstance(llm, CallBudget) and llm.split and llm.remaining() == 1:
            # Graceful finish: a run that found the answer must not lose it to the step limit.
            st.observations.append(FINAL_STEP_NOTE if context is None else FINAL_STEP_NOTE.replace(
                "scratchpad and observations", "board, scratchpad and observations"))
            st.obs_actions.append("final_note")
        try:
            action, view = _take_turn(system, idx, st, llm=llm, run_id=run_id, window=window,
                                      stop_on_overflow=stop_on_overflow, on_event=on_event, handoff=handoff,
                                      context=context, flat_map=flat_map, trace=trace, trigger=last_action)
        except BudgetExhausted:
            if not isinstance(llm, CallBudget) or not llm.split:
                raise
            partial = "\n".join(st.observations[-idx.budgets.obs_keep:])
            return SolveOutcome(f"{partial}\nANSWER=none", {"steps": st.steps, "trace": st.trace,
                                                           "error": "budget exhausted", **sweep_meta},
                                scratchpad=st.scratchpad)
        if action.action == "answer":
            value = action.args.get("value")
            deriv = str(action.args.get("derivation", ""))
            review_meta = {}
            if context is not None and isinstance(llm, CallBudget) and (resolving or enforce):
                reader = context.reader(idx.graph)
                review = AnswerReview(context.board, ReviewSource(reader, llm, window, run_id, st.steps, recorder),
                                      task.prompt)
                value, deriv, review_meta = _review_answer(action, task, value, deriv, review, resolving=resolving,
                                                          enforce=enforce, report_conflicts=techniques.resolve == "on",
                                                          report_verification=report_verification)
            st.trace.append({"step": st.steps, "action": "answer", "value": value})
            if sources is not None:
                sources.explicit = action.args.get("evidence")
                if user_task:
                    sources.derivation = deriv
            st.working.finish({**action.args, "value": value, "derivation": deriv}, trace)
            rendered, text = _format_answer(task, value, deriv)
            if user_task and deriv and review_meta.get("conflicts", {}).get("found"):
                text = f"{text}\n\n{deriv}"
            if handoff is not None and view is not None:
                if task.type in {"T6", "T7", "R6"}:
                    claims = tuple(Claim(name, verdict="final") for name in answer_items(task.type, value, text) or ())
                elif task.type == "T8":
                    evidence = evidence_addresses(action.args.get("evidence"))
                    claims = (*text_claims(deriv), *(Claim(str(addr), (addr,), "prose") for addr in evidence),
                              Claim(rendered, verdict="final"))
                else:
                    claims = text_claims(rendered) if user_task else (*text_claims(deriv), Claim(rendered, verdict="final"))
                handoff.finish(view, st.steps, claims)
            if trace is not None:
                trace.record("tool:answer", "tool", dur_us=0,
                             args={"step": st.steps, "input": dict(action.args), "output": text},
                             agent="orchestrator", trigger=f"llm_step_{st.steps + 1}")
            meta = {"steps": st.steps + 1, "trace": st.trace, **sweep_meta, **review_meta}
            if context is not None and (items := answer_items(task.type, value, text)) is not None:
                meta["unverified_items"] = context.board.unverified(items, idx.graph)
            return SolveOutcome(text, meta, answer=value, scratchpad=st.scratchpad)
        t_tool = trace.now() if trace is not None else 0
        if action.action == "sweep" and sweeping:
            options = {"protocol": "v2"} if context is not None else {}
            if recursive:
                options["recursive"] = True
            result = sweep(idx, workdir, str(action.args.get("question", "")), llm=llm, run_id=run_id,
                           window=window, observation_budget=idx.budgets.obs_max
                           - tokens.estimate(_observation_head(action)), recorder=recorder, step=st.steps,
                           trace=trace, **options)
            if context is not None:
                context.receive(result.messages, idx.graph, step=st.steps)
            out = result.text
            sweep_meta["sweep_batches"] = max(sweep_meta.get("sweep_batches", 0), result.batches)
            if not max_steps:
                step_limit = 20 + 2 * sweep_meta["sweep_batches"]
        else:
            out = _common_tool(action, idx, workdir, llm, run_id, window, multi_agent, working=st.working,
                               paged_regions=paged or flat, user_task=user_task, recorder=recorder, step=st.steps,
                               context=context, techniques=techniques, file_tools=file_tools, recursive=recursive,
                               trace=trace)
        if out is None:
            out = (f"Invalid or unknown action {action.action!r}: {action.args.get('error', '')}. "
                   "Reply with one JSON object using the listed tools.")
        if trace is not None:
            elapsed = trace.now() - t_tool
            obs_text = out if isinstance(out, str) else getattr(out, "text", "")
            trigger = f"llm_step_{st.steps + 1}"
            trace.record(f"tool:{action.action}", "tool", dur_us=elapsed,
                         args={"step": st.steps, "obs_tokens": tokens.estimate(obs_text),
                               "input": dict(action.args), "output": obs_text},
                         agent="orchestrator", trigger=trigger)
            if action.action in {"ask_region", "sweep", "consult", "delegate"}:
                region_id = str(action.args.get("region", ""))
                lane_name = f"expert:{region_id}" if region_id else f"expert:{action.action}"
                lane = trace.lane(lane_name)
                trace.instant("context_switch", "context", tid=lane,
                              args={"from": "orchestrator", "to": lane_name, "reason": action.action},
                              agent="orchestrator", trigger=trigger)
                trace.record(f"expert:{action.action}", "expert", tid=lane, dur_us=elapsed,
                             args={"step": st.steps, "region": region_id or None,
                                   "input": dict(action.args), "output": obs_text},
                             agent=lane_name, trigger=trigger)
        _observe(st, action, out, idx.budgets, handoff, context, sources, trace)
        last_action = action.action
        st.steps += 1
    return SolveOutcome("ANSWER=none", {"steps": st.steps, "trace": st.trace, "error": "step limit", **sweep_meta},
                        scratchpad=st.scratchpad)


# --------------------------------------------------------------------------------------------
# Edit flow
# --------------------------------------------------------------------------------------------
def _git(workdir: Path, *args: str) -> str:
    return run_git(*args, cwd=workdir, capture_output=True, encoding="utf-8", errors="replace").stdout


def _file_diff(file: str, before: str, after: str) -> str:
    return "".join(unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                fromfile=f"a/{file}", tofile=f"b/{file}"))


def _apply_replace(workdir: Path, file: str, old: str, new: str, *, standalone: bool = False) -> str:
    path = repo_path(workdir, file)
    if path is None or not path.is_file():
        return f"replace failed: no such file {file!r}"
    java_file = path.suffix == ".java"
    raw = path.read_bytes()
    original, encoding = decode_java(raw) if java_file else (raw.decode("utf-8"), "utf-8")
    source = SourceFile.from_text(file, original)
    text = source.text
    old, new = normalize_newlines(old), normalize_newlines(new)
    n = text.count(old) if old else 0
    if n != 1:
        return (f"replace failed: `old` occurs {n} times in {file} (must be exactly once). "
                "Copy it verbatim from read_symbol output, with indentation, and include enough context.")
    if standalone and old == new:
        return f"replace failed: replacement leaves {file!r} unchanged"
    updated = text.replace(old, new, 1)
    start = text.index(old)
    end = start + len(old)
    newline = re.search(r"\r\n|\r|\n", source.exact(((start, end),))) or re.search(r"\r\n|\r|\n", original)
    before = source.exact(((0, start),))
    after = source.exact(((end, len(text)),))
    try:
        path.write_bytes((before + new.replace("\n", newline[0] if newline else "\n") + after).encode(encoding))
    except UnicodeEncodeError:
        return f"replace failed: replacement cannot be encoded as {encoding} in {file!r}"
    diff = _file_diff(file, text, updated) if standalone or java_file else _git(workdir, "diff", "--", file)
    return "replace applied. Diff:\n" + tokens.truncate_to(diff, 800)


def _delegate(workdir: Path, file: str, instruction: str, pi: Kernel | None, run_id: str, window: int,
              graph: codegraph.CodeGraph, n: int = 1, *, standalone: bool = False,
              on_event: Callable[[dict], None] | None = None,
              recorder: HandoffRecorder | None = None, step: int = 0) -> tuple[str, bool]:
    if pi is None:
        return "delegate unavailable in this environment; use replace.", False
    from ases.agents.pi import scaled
    java_file = Path(file).suffix == ".java"
    target = repo_path(workdir, file)
    if target is None or (target.exists() and not target.is_file()):
        return f"delegate failed: invalid file {file!r}", False
    path = target if standalone or java_file else None
    before = path.read_bytes() if path is not None and path.is_file() else None
    ctx = "\n".join(f"- {s.id}: {s.signature}" for s in graph.symbols.values()
                    if s.file == file and s.kind in ("function", "method", "class"))
    prompt = (f"Edit ONLY the file {file}.\nInstruction: {instruction}\n\n"
              f"Symbols in that file:\n{tokens.truncate_to(ctx, 1500)}\n\n"
              "Read the parts of the file you need, make the edit, keep the code style. "
              "Do not modify other files. Reply with a one-line summary.")
    worker_id = f"{run_id}.w{n}"
    worker = f"worker:{n}"
    if recorder is not None:
        recorder.record("query", step=step, src="orchestrator", dst=worker,
                        call_run_id=worker_id, addresses=(Address(file),))
    _activity(on_event, "pi_start", f"{worker_id} {file}")
    result = None
    try:
        result = pi.run(workdir, prompt, scaled(window), run_id=worker_id)
    finally:
        if on_event is not None:
            status = "exit=unavailable" if result is None else f"exit={result.exit_code} timed_out={result.timed_out}"
            _activity(on_event, "pi_end", f"{worker_id} {status}")
    if path is None:
        after = before
        diff = _git(workdir, "diff", "--", file)
    else:
        current = repo_path(workdir, file)
        after = current.read_bytes() if current is not None and current.is_file() else None
        original = decode_java(before or b"")[0] if java_file else (before or b"").decode(errors="replace")
        updated = decode_java(after or b"")[0] if java_file else (after or b"").decode(errors="replace")
        diff = _file_diff(file, original, updated)
    observation = (f"worker finished (exit={result.exit_code}): {tokens.truncate_to(result.final_text, 200)}\n"
                   f"Diff of {file}:\n{tokens.truncate_to(diff, 900)}")
    if recorder is not None:
        recorder.record("claim", step=step, src=worker, dst="orchestrator",
                        call_run_id=worker_id, claims=worker_claims(observation))
    return observation, before != after


def solve_edit(task: Task, workdir: Path, idx: Index, *, llm: LLMClient, pi: Kernel | None, run_id: str,
               window: int, max_steps: int = 30, multi_agent: bool = True, standalone: bool = False,
               on_event: Callable[[dict], None] | None = None,
               run_check: Callable[[Path], tools.TestRun] | None = None,
               recorder: HandoffRecorder | None = None, protocol: ProtocolVersion | None = None,
               state_dir: Path | None = None, techniques: Techniques = Techniques(),
               test_isolation: Isolation | None = None, max_calls: int | None = None,
               cancelled: Event | None = None, on_action: ActionObserver | None = None,
               edit_options: EditOptions = EditOptions(), trace: TraceRecorder | None = None) -> SolveOutcome:
    view = idx.knowledge
    selected = _indexed_techniques(techniques, idx, protocol, multi_agent=multi_agent, qa=False)
    recursive = multi_agent and (selected.recursive == "on" or selected.recursive == "auto"
                                 and selected.automatic_review(len(idx.regions)))
    if recursive or edit_options.tool_mode and max_calls is not None:
        llm = account(llm, Budget().c_task_caps(len(idx.regions))[0] if max_calls is None else max_calls)
        if edit_options.tool_mode and max_calls is not None:
            llm.split = True
    sources = (source_trace.SourceTrace(idx, hierarchy=selected.global_view == "on", show_map=edit_options.show_map)
               if source_trace.enabled() else None)
    with protocol_run(selected.protocol, workdir, run_id, state_dir, recorder, omit=view.omit if view else idx.omit,
                      large_python=view is None, verify=selected.verify == "on", trace=trace) as context:
        outcome = _solve_edit(task, workdir, idx, llm=llm, pi=pi, run_id=run_id, window=window, max_steps=max_steps,
                              multi_agent=multi_agent, standalone=standalone, on_event=on_event,
                              run_check=run_check, recorder=recorder, context=context, techniques=selected,
                              test_isolation=test_isolation, recursive=recursive, cancelled=cancelled, on_action=on_action,
                              options=edit_options, sources=sources, trace=trace)
        if sources is not None:
            sources.finish(outcome.meta, task.type, None, outcome.answer_text,
                           context.board.entries.values() if context else ())
    if context is not None:
        outcome.meta["protocol"] = selected.protocol
    outcome.meta["tools_version"] = TOOLS_VERSION
    outcome.meta["techniques"] = selected.to_dict()
    return outcome


def _uses_index(action: Action, context: ProtocolRun | None) -> bool:
    if action.action in {"read_symbol", "callers", "impact", "expand", "ask_region", "consult", "delegate", "list_regions"}:
        return True
    if action.action == "read":
        return str(action.args.get("address", "")).startswith("sym:")
    if action.action == "board" and context is not None and action.args.get("op") == "note":
        ident = action.args.get("id")
        prior = context.board.entries.get(ident) if isinstance(ident, str) else None
        addresses = action.args.get("addresses", prior.addresses if prior else ())
        return isinstance(addresses, (list, tuple)) and any(str(address).startswith("sym:") for address in addresses)
    return False


def _solve_edit(task: Task, workdir: Path, idx: Index, *, llm: LLMClient, pi: Kernel | None, run_id: str,
                window: int, max_steps: int, multi_agent: bool, standalone: bool,
                on_event: Callable[[dict], None] | None, run_check: Callable[[Path], tools.TestRun] | None,
                recorder: HandoffRecorder | None, context: ProtocolRun | None,
                techniques: Techniques, test_isolation: Isolation | None, recursive: bool,
                cancelled: Event | None, on_action: ActionObserver | None, options: EditOptions,
                sources: source_trace.SourceTrace | None, trace: TraceRecorder | None = None) -> SolveOutcome:
    user_task = task.type == "U1"
    manual_tests = options.bash is not None and run_check is None and (
        user_task or standalone and task.type != "R4" and not (workdir / "tests").is_dir())
    if manual_tests and options.recovery is None:
        # Validation is required even without the Eval-specific soft deadline.
        options = replace(options, recovery=EditRecovery())
    tool_names = options.tool_names
    flat = (idx.knowledge is not None and techniques.global_view == "off"
            or tool_names is not None and "list_regions" in tool_names)
    dirty_paths: set[str] = set()

    def edit_map() -> str | None:
        if not flat:
            return None
        if idx.knowledge is not None:
            return _flat_map(idx)
        budget = idx.budgets.map_max
        directory, _ = region_directory(idx.regions, budget // 3)
        return directory + "\n\n" + tokens.truncate_to(idx.repo_map, budget - tokens.estimate(directory))

    flat_map = edit_map()

    def refresh_index() -> None:
        nonlocal flat_map
        view = idx.knowledge
        if view is None:
            fresh_graph = _user_graph(workdir) if user_task else codegraph.build(
                workdir, include_tests=task.type == "R4", skip_invalid=context is not None)
            if flat or idx.graph.java_packages or fresh_graph.java_packages:
                fresh = index_for_window(fresh_graph, window)
                idx.repo_map, idx.regions = fresh.repo_map, fresh.regions
                if flat:
                    flat_map = edit_map()
            idx.graph = fresh_graph
            idx.question_splits.clear()
            return
        fresh = build_index(workdir, llm=llm, run_id=run_id, window=window, profile="knowledge",
                            halo_tokens=view.halo_tokens, summaries=view.summarize, cards_dir=view.summary_cache,
                            previous=idx, omit=view.omit)
        idx.graph, idx.repo_map, idx.regions, idx.knowledge = fresh.graph, fresh.repo_map, fresh.regions, fresh.knowledge
        idx.question_splits.clear()
        if flat:
            flat_map = edit_map()

    def run_tests(phase: str = "") -> tuple[bool, str]:
        if phase:
            _activity(on_event, "run_tests", f"run_tests ({phase})")
        if user_task:
            if run_check is None:
                return True, "No test command configured."
            result = run_check(workdir)
        elif task.type == "R4":
            ok, detail = check_repair(task, workdir, isolation=test_isolation, cancelled=cancelled)
            result = tools.TestRun(ok, detail, detail)
        elif standalone and not (workdir / "tests").is_dir():
            return True, "No visible tests directory."
        else:
            result = tools.run_tests(workdir, isolation=test_isolation, cancelled=cancelled)
        return result.ok, "All tests pass." if result.ok else tools_summary(result, idx.budgets)

    if not standalone:
        _git(workdir, "init", "-q")
        _git(workdir, "add", "-A")
        _git(workdir, "-c", "user.email=ases@local", "-c", "user.name=ases", "commit", "-qm", "base")
    initial_paths = git_patch.initial_paths(workdir) if user_task or options.bash else None
    system = _system("edit", multi_agent, user_task=user_task,
                     knowledge=idx.knowledge is not None,
                     protocol=techniques.protocol, consulting=techniques.consult == "on",
                     verifying=techniques.verify == "on", hierarchy=not flat, paged_regions=flat,
                     java=options.show_map and _has_java(idx.graph, workdir), can_delegate=pi is not None,
                     tool_mode=options.tool_mode, can_bash=options.bash is not None, manual_tests=manual_tests,
                     tool_names=tool_names)
    if idx.knowledge is not None and idx.knowledge.graph.kinds:
        system += STRUCTURED_ADDRESSES
    workers = 0
    st = LoopState(task_text=task.prompt)
    if trace is not None:
        st.working.space = trace.space
    handoff = OrchestratorHandoff(recorder) if recorder is not None else None
    last_ok = True
    if not manual_tests:
        last_ok, first = run_tests("initial")
        st.observations.append("[run_tests (initial)]\n" + first)
        st.obs_actions.append("run_tests")
    if (options.on_opening and options.tool_mode and multi_agent and max_steps >= 2
            and (tool_names is None or "ask_region" in tool_names) and len(idx.regions) >= 2
            and isinstance(llm, CallBudget) and llm.split and not (cancelled and cancelled.is_set())):
        opening = opening_review(idx, workdir, task.prompt, llm=llm, run_id=run_id, window=window,
                                 context=context, recorder=recorder)
        if opening:
            st.observations.append(opening.observation)
            st.obs_actions.append("opening_review")
            options.on_opening(opening)
    edited = False
    refused_done = previous_prose = False
    unusable_replies = 0

    def refresh_changed(paths: set[str]) -> None:
        st.working.invalidate(paths)
        if paths and recovery and recovery.plan and recovery.last_change_step == st.steps + 1:
            recovery.plan.changed(st.steps + 1, paths, action)
        if options.recovery is not None and options.recovery.history is not None:
            options.recovery.history.changed(paths)
        try:
            if options.defer_index:
                if options.show_map:
                    dirty_paths.update(paths)
            else:
                refresh_index()
        finally:
            if context is not None and (paths or not options.defer_index):
                graph = idx.graph
                if options.defer_index and paths & context.board.dependency_paths():
                    # File addresses can be checked now. Changed symbol spans need a fresh index.
                    symbols = {name: symbol for name, symbol in graph.symbols.items() if symbol.file not in paths}
                    graph = replace(graph, symbols=symbols)
                context.invalidate(paths, graph, step=st.steps)

    recovery = options.recovery
    last_action = "task_start"
    if (manual_tests and options.tool_mode and options.show_map and not flat and idx.knowledge
            and recovery and recovery.finish_by is not None and context and techniques.verify == "on"
            and techniques.global_view == "on"):
        recovery.plan = EditPlan(idx.knowledge, task.prompt, context)
    while st.steps < max_steps:
        if trace is not None:
            trace.instant("step", "context", args={"step": st.steps + 1}, agent="orchestrator")
        if recovery is not None:
            recovery.prepare(time.monotonic(), edited, used=st.steps, limit=max_steps)
        recheck = recovery.recheck() if manual_tests and recovery is not None else None
        try:
            if recheck is not None:
                # One normal tool step, with the same permissions, Bash runner
                # and observation path. No model request or synthetic reply.
                action, view = recheck, None
                _action_event(on_event, action)
            else:
                action, view = _take_turn(system, idx, st, llm=llm, run_id=run_id, window=window,
                                          stop_on_overflow=standalone, on_event=on_event, handoff=handoff, context=context,
                                          flat_map=flat_map, tool_mode=options.tool_mode, show_map=options.show_map,
                                          recovery=recovery, trace=trace, trigger=last_action)
        except BudgetExhausted:
            if not isinstance(llm, CallBudget) or not llm.split:
                raise
            partial = st.observations[-1] if st.observations else "Call limit reached."
            return SolveOutcome(partial, {"steps": st.steps, "trace": st.trace, "error": "budget exhausted"},
                                scratchpad=st.scratchpad)
        if tool_names is not None and action.action not in tool_names and action.action not in {"invalid", "prose"}:
            action = Action("invalid", {"error": "Unknown tool name"})
        elif (tool_names is not None and techniques.verify == "off" and action.action == "board"
              and action.args.get("op") in ("verify", "refute")):
            action = Action("invalid", {"error": "Board review is disabled for this run"})
        prose = options.tool_mode and action.action == "prose"
        if prose and previous_prose and edited:
            action = Action("done", action.args)
        previous_prose = prose
        advisory = None
        if recovery is not None and recheck is None:
            recovery.record(action)
            # Spend at most one read-only expert request, with no recursive
            # fan-out, and leave a main turn to use its advice.
            if (recovery.cutoffs == 2 and not recovery.closing and multi_agent
                    and (tool_names is None or "ask_region" in tool_names)
                    and not dirty_paths and st.steps + 1 < max_steps
                    and isinstance(llm, CallBudget) and llm.split and llm.remaining(1)):
                advisory = recovery.advisory(idx.regions, task.prompt)
                if advisory is not None:
                    action = advisory
        if on_action is not None:
            on_action(action, None)
        path_error = ""
        if options.tool_mode or options.bash is not None:
            try:
                action = repository_tools.relative_action_paths(workdir, action)
            except ValueError as exc:
                path_error = str(exc)
        if dirty_paths and not path_error and _uses_index(action, context):
            refresh_index()
            if context is not None:
                # Recheck address resolution against the rebuilt graph after immediate source invalidation.
                context.board.invalidate(dirty_paths, context.reader(idx.graph), step=st.steps)
            dirty_paths.clear()
        a = action.args
        t_tool = trace.now() if trace is not None else 0
        # Orchestrator assistance is not a usable reply from the main model.
        unusable = advisory is not None
        if path_error:
            out = path_error
        elif options.tool_mode and not manual_tests and action.action == "done" and not edited and not refused_done:
            refused_done = True
            out = "Cannot finish yet. No files have changed. Make the requested changes, or call done again if no patch is possible."
        elif action.action == "done":
            if manual_tests:
                assert recovery is not None
                ok, detail = recovery.check_completion()
            else:
                ok, detail = run_tests("final")
            if ok and (edited or user_task or refused_done):
                if user_task:
                    st.trace.append({"step": st.steps, "action": "done"})
                st.working.finish(a, trace)
                summary = str(a.get("summary", "done"))
                if sources is not None:
                    sources.explicit = a.get("evidence")
                if handoff is not None and view is not None:
                    handoff.finish(view, st.steps, text_claims(summary))
                if options.tool_mode and on_action is not None:
                    on_action(action, summary)
                if recovery is not None:
                    recovery.done_step = st.steps + 1
                if trace is not None:
                    trace.record("tool:done", "tool", dur_us=0,
                                 args={"step": st.steps, "input": dict(action.args), "output": summary},
                                 agent="orchestrator", trigger=f"llm_step_{st.steps + 1}")
                return SolveOutcome(summary,
                                    {"steps": st.steps + 1, "trace": st.trace}, scratchpad=st.scratchpad)
            if manual_tests:
                recovery.rejected_done += 1
                out = f"Cannot finish yet. {detail} {SUITE_GUIDANCE}"
            else:
                out = ("Cannot finish: " + ("tests are failing.\n" + detail if not ok
                                            else "no edit has been made yet."))
        elif action.action == "run_tests":
            if manual_tests:
                out = BASH_TEST_GUIDANCE.strip()
            else:
                last_ok, out = run_tests()
        elif action.action == "bash" and options.bash is not None:
            limit = idx.budgets.obs_max - tokens.estimate(_observation_head(action))
            omit = context.omit if context is not None else idx.knowledge.omit if idx.knowledge else idx.omit
            shell = options.bash(workdir, a, limit, omit)
            out = shell.text
            if recovery is not None and manual_tests:
                recovery.observe_bash(st.steps + 1, a.get("command"), shell, workdir=workdir)
            if shell.changed:
                git_patch.include_created(workdir, initial_paths, shell.changed, from_shell=True)
                edited = True
                if recovery is not None:
                    recovery.changed(st.steps + 1)
                refresh_changed(set(shell.changed))
        elif action.action == "replace":
            file = str(a.get("file", ""))
            checked = context is not None or options.defer_index
            path = repo_path(workdir, file, omit=context.omit if context is not None else idx.omit) if checked else None
            old, new = str(a.get("old", "")), str(a.get("new", ""))
            if checked and path is None:
                out = "replace failed: invalid path"
            else:
                paths = {path.relative_to(workdir.resolve()).as_posix()} if path is not None else set()
                try:
                    out = _apply_replace(workdir, file, old, new, standalone=standalone)
                except (OSError, UnicodeError) as exc:
                    if not options.tool_mode and isinstance(exc, UnicodeError):
                        raise
                    if context is not None or options.defer_index:
                        refresh_changed(paths)
                    if not options.tool_mode:
                        raise
                    out = f"Edit failed: {exc}"
                changed = out.startswith("replace applied")
                edited = edited or changed
                if recovery is not None and changed and old != new:
                    recovery.changed(st.steps + 1)
                if changed or (edited and idx.knowledge is None):
                    refresh_changed(paths if changed and old != new else set())
        elif action.action == "create_file" and user_task:
            path = repo_path(workdir, str(a.get("file", "")), omit=context.omit if context else idx.omit)
            if options.tool_mode and path is not None and path.is_file():
                out = "Write requires a new file. Use Edit for an existing file."
            elif path is None or path.exists() or not isinstance(a.get("content"), str):
                out = "Provide a new relative file path and text content."
            else:
                name = path.relative_to(workdir).as_posix()
                created = False
                try:
                    if options.tool_mode:
                        a["content"].encode("utf-8")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("x", encoding="utf-8", newline="\n") as file:
                        created = True
                        file.write(a["content"])
                except (OSError, UnicodeError) as exc:
                    if not options.tool_mode:
                        raise
                    if isinstance(exc, FileExistsError) and path.is_file():
                        out = "Write requires a new file. Use Edit for an existing file."
                    else:
                        out = f"Write failed: {exc}"
                else:
                    git_patch.include_created(workdir, initial_paths, [name])
                    out = f"Created {name}."
                if created:
                    edited = True
                    if recovery is not None:
                        recovery.changed(st.steps + 1)
                    refresh_changed({name})
        elif action.action == "delegate" and multi_agent:
            workers += 1
            file = str(a.get("file", ""))
            path = repo_path(workdir, file, omit=context.omit) if context is not None else None
            paths: set[str] = set()
            if context is not None and path is None:
                out, changed = "delegate failed: invalid path", False
            else:
                watched = context.watch(path.relative_to(workdir.resolve()).as_posix()) if context and path else {}
                try:
                    out, changed = _delegate(workdir, file, str(a.get("instruction", "")), pi, run_id, window,
                                             idx.graph, workers, standalone=standalone, on_event=on_event,
                                             recorder=recorder, step=st.steps)
                finally:
                    if context is not None:
                        paths = context.changed(watched)
                        refresh_changed(paths)
            edited = edited or bool(paths) or (changed if standalone else bool(_git(workdir, "diff", "--stat").strip()))
            if recovery is not None and (changed or paths):
                recovery.changed(st.steps + 1)
            if context is None:
                refresh_index()
        elif options.tool_mode and action.action in {"invalid", "prose"}:
            unusable = True
            reason = a.get("error", "The reply was prose without an action")
            out = f"{reason}. Call exactly one listed function per turn. Use done when the task is complete."
        else:
            try:
                out = _common_tool(action, idx, workdir, llm, run_id, window, multi_agent, working=st.working,
                                   user_task=user_task, recorder=recorder, step=st.steps, context=context,
                                   techniques=techniques, paged_regions=flat, recursive=recursive and advisory is None,
                                   track_file_reads=options.tool_mode and techniques.verify == "on",
                                   on_split=options.on_split, advisory=advisory is not None, trace=trace)
            except LLMError as exc:
                if not options.tool_mode:
                    raise
                out = f"Tool model call failed: {exc}"
            if out is None:
                unusable = True
                guidance = ("Call exactly one listed function per turn." if options.tool_mode
                            else "Reply with one JSON object using the listed tools.")
                out = (f"Invalid or unknown action {action.action!r}: {a.get('error', '')}. "
                       + guidance)
        if on_action is not None and not options.tool_mode:
            on_action(action, out.text if isinstance(out, ToolResult) else out)
        if trace is not None:
            elapsed = trace.now() - t_tool
            obs_text = out if isinstance(out, str) else getattr(out, "text", "")
            trigger = "verification_recheck" if recheck is not None else f"llm_step_{st.steps + 1}"
            trace.record(f"tool:{action.action}", "tool", dur_us=elapsed,
                         args={"step": st.steps, "obs_tokens": tokens.estimate(obs_text),
                               "input": dict(action.args), "output": obs_text},
                         agent="orchestrator", trigger=trigger)
            if action.action in {"ask_region", "sweep", "consult", "delegate"}:
                region_id = str(action.args.get("region", ""))
                lane_name = f"expert:{region_id}" if region_id else f"expert:{action.action}"
                lane = trace.lane(lane_name)
                trace.instant("context_switch", "context", tid=lane,
                              args={"from": "orchestrator", "to": lane_name, "reason": action.action},
                              agent="orchestrator", trigger=trigger)
                trace.record(f"expert:{action.action}", "expert", tid=lane, dur_us=elapsed,
                             args={"step": st.steps, "region": region_id or None,
                                   "input": dict(action.args), "output": obs_text},
                             agent=lane_name, trigger=trigger)
        _observe(st, action, out, idx.budgets, handoff, context, sources, trace)
        if recovery is not None and action.action in ("read", "read_file", "read_symbol"):
            text = st.observations[-1].removeprefix(_observation_head(action))
            if retrieved := source_trace.retrieved(action, text, idx.graph):
                recovery.read(retrieved[1][0].location, retrieved[0])
                if recovery.history is not None and action.action != "read_symbol":
                    recovery.history.observe(len(st.observations) - 1, retrieved[1], st.observations[-1])
        if on_action is not None and options.tool_mode:
            on_action(action, st.observations[-1].removeprefix(_observation_head(action)))
        last_action = action.action
        st.steps += 1
        if options.tool_mode:
            unusable_replies = unusable_replies + 1 if unusable else 0
            if unusable_replies == 8:
                error = f"8 consecutive unusable model replies. Last observation: {out}"
                return SolveOutcome(error, {"steps": st.steps, "trace": st.trace, "error": error},
                                    scratchpad=st.scratchpad)
    if manual_tests:
        last_ok = bool(options.recovery and options.recovery.verified)
    return SolveOutcome("step limit reached", {"steps": st.steps, "trace": st.trace,
                                               "error": "step limit", "tests_ok": last_ok}, scratchpad=st.scratchpad)


def tools_summary(res, b: "Budgets") -> str:
    return tokens.truncate_to(res.summary or res.raw_tail, b.obs_max - 200)


def _user_graph(workdir: Path) -> codegraph.CodeGraph:
    paths = [path for path in codegraph.source_paths(workdir, include_tests=True)
             if path.is_file() and (path.suffix == ".java" or path.stat().st_size <= MAX_SOURCE_BYTES)
             and repo_path(workdir, path.relative_to(workdir).as_posix()) is not None]
    return codegraph.build(workdir, paths=paths, skip_invalid=True)


def _has_java(graph: codegraph.CodeGraph, workdir: Path) -> bool:
    return bool(graph.java_packages) or any(path.suffix == ".java"
                                           for path in codegraph.source_paths(workdir, include_tests=True))


# --------------------------------------------------------------------------------------------
# Entry point used by the runners
# --------------------------------------------------------------------------------------------
def solve(task: Task, workdir: Path, *, llm: LLMClient, pi: Kernel | None, run_id: str, window: int,
          cards_dir: Path | None = None, multi_agent: bool = True,
          on_region_count: Callable[[int], None] | None = None,
          on_event: Callable[[dict], None] | None = None, index: Index | None = None,
          standalone: bool = False, run_check: Callable[[Path], tools.TestRun] | None = None,
          recorder: HandoffRecorder | None = None,
          profile: IndexProfile | None = None, halo_tokens: int = 0, summaries: bool = False,
          protocol: ProtocolVersion | None = None, state_dir: Path | None = None,
          techniques: Techniques = Techniques(), test_isolation: Isolation | None = None,
          max_calls: int | None = None, cancelled: Event | None = None, on_action: ActionObserver | None = None,
          max_steps: int | None = None, edit_options: EditOptions = EditOptions(),
          trace: TraceRecorder | None = None) -> SolveOutcome:
    selection = techniques.with_aliases(index_profile=profile, protocol=protocol)
    idx = index
    selected = selection.for_run(default_index=idx.profile if idx else "code", multi_agent=multi_agent,
                                 qa=task.type in QA_TYPES)
    if idx is None and cards_dir is not None and (selected.recursive == "on" or selected.protocol == "v2"
            and (selected.index == "knowledge" or selection.verify == "on" or selected.resolve == "on")):
        llm = CallBudget(llm)
    if idx is None and selected.index == "knowledge":
        idx = build_index(workdir, llm=llm, run_id=run_id, window=window, profile="knowledge",
                          halo_tokens=halo_tokens, summaries=summaries, cards_dir=cards_dir,
                          trace=trace, trigger="knowledge")
    elif idx is None and task.type in {"U1", "U2"}:
        workdir = workdir.resolve()
        idx = index_for_window(_user_graph(workdir), window)
        paths = tokens.truncate_to(repository_tools.list_paths(workdir), idx.budgets.map_max // 3)
        idx.repo_map = paths + "\n\n" + tokens.truncate_to(idx.repo_map, idx.budgets.map_max - tokens.estimate(paths))
        trace_index(trace, idx, event="index_build", trigger="solve", window=window)
    elif idx is None:
        index_options = {"include_tests": True} if task.repo and task.repo.get("kind") == "real" else {}
        idx = build_index(workdir, llm=llm if cards_dir else None, run_id=run_id, window=window,
                          cards_dir=cards_dir, trace=trace, trigger="solve", **index_options)
    if trace is not None:
        _b = idx.budgets
        trace.instant("budgets", "context", args={
            "obs_keep": _b.obs_keep, "obs_max": _b.obs_max, "scratch_max": _b.scratch_max,
            "map_max": _b.map_max, "region_cap": _b.region_cap,
            "window": window, "index_profile": idx.profile,
            "max_calls": getattr(llm, "limit", None), "regions": len(idx.regions),
            "mode": "edit" if task.type not in QA_TYPES else "qa",
        }, agent="orchestrator")
    if task.type in QA_TYPES:
        out = solve_qa(task, workdir, idx, llm=llm, run_id=run_id, window=window,
                       max_steps=max_steps,
                       multi_agent=multi_agent, on_event=on_event, stop_on_overflow=standalone,
                       recorder=recorder, techniques=selection, state_dir=state_dir, max_calls=max_calls,
                       on_region_count=on_region_count, trace=trace)
    else:
        if on_region_count is not None:
            on_region_count(len(idx.regions))
        out = solve_edit(task, workdir, idx, llm=llm, pi=pi, run_id=run_id, window=window,
                         multi_agent=multi_agent, on_event=on_event, standalone=standalone, run_check=run_check,
                         recorder=recorder, techniques=selection, state_dir=state_dir, test_isolation=test_isolation,
                         max_calls=max_calls, cancelled=cancelled, on_action=on_action,
                         max_steps=30 if max_steps is None else max_steps, edit_options=edit_options, trace=trace)
    shown = _flat_map(idx) if idx.knowledge is not None and selected.global_view == "off" else idx.repo_map
    out.meta.update(cards=cards_dir is not None, multi_agent=multi_agent)
    out.meta.setdefault("regions", len(idx.regions))
    out.meta.setdefault("map_tokens", tokens.estimate(shown))
    if idx.knowledge is not None:
        out.meta["index_profile"] = idx.profile
    if trace is not None:
        trace.instant("techniques", "config", args={
            **dict(out.meta.get("techniques") or {}),
            "regions": out.meta.get("regions"), "multi_agent": multi_agent,
            "qa": task.type in QA_TYPES, "sweep_min_regions": SWEEP_MIN_REGIONS,
            "index_profile": idx.profile,
        }, agent="orchestrator")
        steps = out.meta.get("trace") or []
        counts: dict[str, int] = {}
        for step in steps:
            name = step.get("action", "?")
            counts[name] = counts.get(name, 0) + 1
        read_actions = {"read", "read_symbol", "grep", "callers", "impact", "expand", "read_java"}
        read_tokens = sum(int(step.get("tokens") or 0) for step in steps if step.get("action") in read_actions)
        trace.instant("navigation", "navigation", args={
            "steps": len(steps), "action_counts": counts,
            "expand": counts.get("expand", 0), "ask_region": counts.get("ask_region", 0),
            "sweep": counts.get("sweep", 0), "read_tokens": read_tokens,
        }, agent="orchestrator")
    return out
