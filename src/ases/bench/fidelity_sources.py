"""Recover address diagnostics from historical attempts, without consulting the answer key."""

from __future__ import annotations

from dataclasses import replace

from ases import tokens
from ases.core.handoff import HandoffEvent
from ases.core.orchestrator import Budgets, Index, _observation_head, build_index, source_tool
from ases.core.protocol import Action
from ases.core.protocol_run import ProtocolRun, ToolResult
from ases.core.query_navigation import prioritize
from ases.core.question_split import split_for_question
from ases.core.region_directory import list_regions
from ases.core.source_metrics import COUNTS, RATES, hits_evidence, numeric_metrics, summarize_steps
from ases.core.source_trace import SourceTrace, final_evidence, resolve_ranges
from ases.index import codegraph, partition
from ases.knowledge.spans import SourceReader

from .fidelity_pi import PiTranscript
from .schema import RunResult, Task


def _replay(action: Action, index: Index, context: ProtocolRun | None) -> str:
    """Only replay deterministic source tools. An expert call just selects its region."""
    args, graph, budgets = action.args, index.graph, index.budgets
    heading = _observation_head(action)
    budget = budgets.obs_max - tokens.estimate(heading)
    if action.action in {"read", "read_symbol", "read_file"}:
        result = source_tool(action, index, graph.root, budget, context=context, file_tools=True)
        text = result.text if isinstance(result, ToolResult) else result or ""
    elif action.action == "list_regions":
        text = list_regions(index.regions, args.get("page"), budgets.obs_max)
    elif action.action == "expand" and index.knowledge:
        text = index.knowledge.tree.expand(str(args.get("node", "")), page=args.get("page", 1), max_tokens=budget)
    else:
        return ""
    return tokens.truncate_to(heading + text, budgets.obs_max).removeprefix(heading)


def core_metrics(row: RunResult, task: Task, graph: codegraph.CodeGraph, window: int,
                 events: list[HandoffEvent]) -> dict:
    trace = row.meta.get("trace")
    if isinstance(row.meta.get("source_metrics"), dict):
        # New records are self-contained even if today's index or token calibration differs.
        if isinstance(trace, list) and any("retrieval" in s or "expansion" in s for s in trace):
            return summarize_steps(trace)
        return numeric_metrics(row.meta["source_metrics"])
    if not isinstance(trace, list):
        return {}
    selection = row.meta.get("techniques", {})
    profile = selection.get("index", row.meta.get("index_profile"))
    knowledge = profile == "knowledge" or profile is None and any(s.get("action") == "expand" for s in trace)
    hierarchy = selection.get("global_view", "on" if knowledge else "off") in ("on", "query")
    budgets = Budgets.for_window(window)
    needs_regions = any(step.get("action") in {"expand", "list_regions", "ask_region"} for step in trace)
    if knowledge and (needs_regions or any(s.get("action") == "read" for s in trace)):
        index = build_index(graph.root, window=window, llm=None, run_id=row.run_id, profile="knowledge")
    else:
        regions = partition.regions(graph, cap_tokens=budgets.region_cap) if needs_regions else []
        index = Index(graph, "", regions, budgets)
    if needs_regions and selection.get("split") == "question":
        index = split_for_question(index, task.prompt).index
    if needs_regions and selection.get("global_view") == "query" and index.knowledge:
        tree = prioritize(index, task.prompt).tree
        index = replace(index, knowledge=replace(index.knowledge, tree=tree))
    context = (ProtocolRun(graph.root, None, omit=(), large_python=not knowledge)
               if row.meta.get("protocol") == "v2" else None)
    sources = SourceTrace(index, hierarchy=hierarchy)
    steps = []
    value = None
    navigation_known = reads_known = True
    for step in trace:
        name, args = step.get("action"), step.get("args", {})
        if name == "answer":
            value = step.get("value", args.get("value"))
            sources.explicit = step.get("evidence", args.get("evidence"))
            sources.derivation = str(step.get("derivation", args.get("derivation", "")))
        if name not in {"read", "read_symbol", "read_file", "expand", "ask_region", "list_regions"}:
            continue
        if name in {"read", "read_symbol", "read_file"} and (
                not args or any(isinstance(v, str) and len(v) == 300 for v in args.values())):
            # Old traces clipped arguments at 300 characters. A prefix can name a different file.
            reads_known = False
            continue
        action = Action(name, args)
        try:
            body = _replay(action, index, context)
        except (ValueError, TypeError, OSError, OverflowError):
            return {}
        result = {}
        sources.observe(result, action, body)
        if (name == "expand" or name == "ask_region" and not hierarchy) and "expansion" not in result:
            navigation_known = False
        steps.append(result)
    reader = SourceReader(graph.root, graph)
    extra = tuple(span for event in events if event.kind == "answer" for claim in event.claims
                  for addr in claim.evidence for span in (
                      (addr,) if addr.start else resolve_ranges(addr.location.replace("symbol:", "sym:", 1), reader)))
    meta = {"trace": steps}
    sources.finish(meta, task.type, value, row.answer_text, extra=extra)
    metrics = meta["source_metrics"]
    if not reads_known:
        for key in ("retrievals", "retrieval_hits", "repeat_retrievals", "retrieval_tokens", "wasted_tokens",
                    "retrieval_hit_rate", "wasted_token_share"):
            metrics.pop(key, None)
    if not navigation_known or not hierarchy and not reads_known:
        # An older tree ID cannot be assigned to a node in the reconstructed index.
        for key in ("expansions", "max_depth", "location_cost", "unused_expansions", "unused_expansion_rate"):
            metrics.pop(key, None)
    if not row.answer_text and not extra and value is None and not sources.explicit and not sources.derivation:
        for key in ("location_cost", "unused_expansions", "retrieval_hits", "wasted_tokens", *RATES):
            metrics.pop(key, None)
    return metrics


def pi_metrics(row: RunResult, task: Task, graph: codegraph.CodeGraph, transcript: PiTranscript | None) -> dict:
    if transcript is None:
        return {}
    evidence = final_evidence(SourceReader(graph.root, graph), task.type, None, row.answer_text)
    reads = [{"retrieval": {"address": str(step.addresses[0]), "tokens": step.tokens,
                            "hit": hits_evidence(step.addresses, evidence)}}
             for step in transcript.source_steps if step.tool == "read"]
    metrics = summarize_steps(reads)
    return {key: metrics[key] for key in ("retrievals", "retrieval_hits", "repeat_retrievals", "retrieval_tokens",
                                           "wasted_tokens", "retrieval_hit_rate", "wasted_token_share")}


def source_report(metrics: dict) -> dict:
    return {key: metrics.get(key) for key in (*COUNTS, *RATES)}


def source_cells(data: dict) -> list[str]:
    def cell(key: str) -> str:
        value = data.get(key)
        if value is None:
            return "—"
        if key in RATES:
            return f"{value:.1%}"
        return f"{value:.2f}" if key == "location_cost" else str(value)

    return [cell(key) for key in ("expansions", "max_depth", "location_cost", "unused_expansions",
                                  "unused_expansion_rate", "retrievals", "retrieval_hits", "retrieval_hit_rate",
                                  "wasted_token_share", "repeat_retrievals")]
