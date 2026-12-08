"""Project historical benchmark artifacts and scripted demonstrations into public portal cases."""

from __future__ import annotations

import json
import logging
import re
import tarfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from difflib import unified_diff
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

from ases import tokens
from ases.bench.fidelity import classify_loss
from ases.bench.fidelity_code import CodeItems, trace_grep_addresses
from ases.bench.fidelity_pi import archive_transcripts, directory_transcripts, match_transcript
from ases.bench.report import latest_results
from ases.bench.schema import RunResult, Task, read_tasks
from ases.bench.synth.tasks import prepare_workdir
from ases.call_chart import call_series
from ases.core import orchestrator, tools
from ases.core.handoff import Address as TraceAddress
from ases.core.handoff_context import source_addresses
from ases.core.messages import PROTOCOLS
from ases.core.protocol_stories import STORIES
from ases.index import codegraph
from ases.knowledge.address import Address
from ases.knowledge.sources import Unit
from ases.knowledge.spans import SourceReader
from ases.knowledge.tree import KnowledgeTree, unit_label

from portal_comparison import AttemptLedgers, artifact, excerpt, final_line

LOG = logging.getLogger(__name__)
MAX_BYTES = 250_000
_PUBLIC_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_ABSOLUTE = re.compile(r"""(?<![\w./])(?:file://|[a-z]:[\\/]|\\\\|/(?=[\w.~]))[^\s<>\"'`,;|)}\]]+""", re.I)
_STAGE_KEYS = ("s1", "s2", "s3")


@dataclass(frozen=True)
class Experiment:
    path: Path
    round: str
    small: int
    big: int
    repo_tokens: int | None
    tasks: Sequence[Task]
    rows: Sequence[RunResult]

    def paired(self, kind: str, formal_seeds: set[int]) -> Iterable[tuple[Task, RunResult, dict[str, list[RunResult]]]]:
        groups: dict[str, dict[str, list[RunResult]]] = defaultdict(lambda: defaultdict(list))
        for row in sorted(latest_results(self.rows).values(), key=lambda row: row.run_id):
            if (row.success is not None and _PUBLIC_ID.fullmatch(row.run_id) and not row.error.startswith("infra:")
                    and row.meta.get("protocol", "v1") == "v1"):
                groups[row.task_id][row.group].append(row)
        for task in sorted(self.tasks, key=lambda task: task.id):
            if (task.type == kind and task.repo_seed not in formal_seeds and task.repo is None
                    and _PUBLIC_ID.fullmatch(task.id)):
                for run in groups[task.id].get("C", ()):
                    if run.success and _trace(run):
                        yield task, run, groups[task.id]


def _trace(row: RunResult) -> list[dict]:
    return row.meta.get("trace") or []


def _identity(task: Task, exp: Experiment, run: RunResult) -> dict:
    return {"task": task.id, "type": task.type, "round": exp.round, "run_id": run.run_id}


def _window(row: RunResult, fallback: int) -> int:
    return row.meta.get("window") or fallback


def _owners(index: orchestrator.Index) -> dict[str, str]:
    return {file: region.id for region in index.regions for file in region.files}


def _verification(row: RunResult, candidates: set[str]) -> dict[int, str]:
    """An adjacent read of another definition in the same scope is a visible cross-check."""
    candidates = {name.removeprefix("shop.") for name in candidates}
    checks = {}
    for left, right in pairwise(_trace(row)):
        if left["action"] == right["action"] == "read_symbol":
            a, b = (event.get("args", {}).get("symbol", "").removeprefix("shop.") for event in (left, right))
            if a in candidates and b not in candidates and a.rpartition(".")[0] == b.rpartition(".")[0]:
                checks.update({left["step"] + 1: "candidate", right["step"] + 1: "sibling"})
    return checks


def _usage(row: RunResult, exp: Experiment, ledger: AttemptLedgers) -> tuple[list[int | None], int | None]:
    parent, _, entries = ledger.attempt(exp.path, row)
    delivered = [(entry, used) for entry, (_, used, state) in zip(entries, call_series(entries), strict=True)
                 if state in {"delivered", "unmetered"}]
    orchestrator_calls = [entry.get("prompt_tokens") if used is not None else None
                          for entry, used in delivered if entry["run_id"] == parent]
    maximum = max((used for _, used in delivered if used is not None), default=None)
    return orchestrator_calls, maximum


def _bind_usage(steps: list[dict], row: RunResult, calls: list[int | None]) -> None:
    # The trace's zero-based step indexes successful turns. Rejected requests and child calls produce no turns.
    last_step = max((step["step"] for step in steps), default=0)
    if last_step <= len(calls) == row.meta.get("steps", last_step):
        for step in steps:
            step["prompt"] = calls[step["step"] - 1]
            if step["prompt"] is not None:
                step["techniques"].append("invariant")


def _locations(addresses: Iterable[TraceAddress], owners: dict[str, str]) -> dict:
    addresses = tuple(addresses)
    files = list(dict.fromkeys(address.location for address in addresses
                               if not address.location.startswith("symbol:")))
    regions = list(dict.fromkeys(owners[file] for file in files if file in owners))
    return {"files": files, "regions": regions, "address": str(addresses[0]) if addresses else None}


def _recorded_steps(row: RunResult, index: orchestrator.Index, owners: dict[str, str], checks: dict[int, str]) -> list[dict]:
    regions = {region.id for region in index.regions}
    steps = []
    for event in _trace(row):
        step, action, args = event["step"] + 1, event["action"], event.get("args", {})
        data = {"step": step, "action": action, "techniques": []}
        if action == "ask_region" and (region := args.get("region")) in regions:
            data.update(address=region, regions=[region], detail=excerpt(str(args.get("question", "")), 175),
                        techniques=["shard", "reasoning"])
        elif action == "read_symbol":
            name = str(args.get("symbol", ""))
            if index.graph.definition(name):
                result = tools.read_symbol(index.graph, name, max_tokens=index.budgets.obs_max - 100)
                data.update(_locations(source_addresses(action, result), owners))
                data.update(address=f"sym:{name}", techniques=["address"])
                if step in checks:
                    data.update(verification=checks[step], techniques=["address", "merge"])
            else:
                data.update(address=excerpt(f"sym:{name}", 170), unresolved=True)
        elif action == "grep":
            pattern = str(args.get("pattern", ""))
            knowledge = row.meta.get("index_profile") == "knowledge"
            budgets = orchestrator.Budgets.for_window(window) if (window := row.meta.get("window")) else index.budgets
            addresses = trace_grep_addresses(index.graph.root, args, budgets, tools_version=row.meta.get("tools_version"),
                                             all_sources=knowledge, skip_logs=knowledge)
            data.update(_locations(addresses, owners))
            data.update(detail=excerpt(pattern, 150), techniques=["address"])
        elif action == "calc":
            data.update(detail=tools.calc(str(args.get("expr", args.get("expression", "")))), techniques=["address"])
        elif action == "answer" and row.group == "C":
            data["techniques"] = ["merge"]
        steps.append(data)
    return steps


def _pi_steps(exp: Experiment, row: RunResult, root: Path, ledger: AttemptLedgers,
              owners: dict[str, str]) -> list[dict]:
    source = row.meta.get("source_exp")
    origin = artifact(root / source, root) if isinstance(source, str) and source else exp.path
    if origin is None:
        return []
    _, start, _ = ledger.attempt(exp.path, row)
    pi_dir = artifact(origin / "pi", root)
    transcripts = [item for item in directory_transcripts(pi_dir) if item.run_id == row.run_id] if pi_dir else []
    for file in sorted(origin.glob("pi-logs*.tgz")):
        if (path := artifact(file, root)) is not None:
            try:
                transcripts.extend(item for item in archive_transcripts(path) if item.run_id == row.run_id)
            except (tarfile.TarError, OSError):
                LOG.warning("Unreadable Pi archive for showcase run %s", row.run_id)
    selected = match_transcript(transcripts, row, row.meta.get("attempt_start") or start or None, single_attempt=False)
    if selected is None:
        LOG.warning("No matching Pi transcript for showcase run %s", row.run_id)
        return []
    return [{"step": i, "action": entry.tool, **_locations(entry.addresses, owners), "techniques": []}
            for i, entry in enumerate(selected.source_steps, 1)]


def _funnel(row: RunResult, code: CodeItems, records: dict) -> tuple[list[dict], list[str]]:
    final, extras = code.final(row.answer_text)
    record = records.get(row.run_id) or records.get(f"v1:{row.run_id}") or {}
    archived = {item["item"]: item for item in record.get("items", ())}
    items = []
    for truth in code.truth:
        name = truth.item
        data = archived.get(name, {})
        stages = {key: data.get(key) for key in _STAGE_KEYS}
        found = name in final if row.answer_text else data.get("s4", False)
        items.append({"item": name, **stages, "s4": found, "loss": classify_loss(*stages.values(), found)})
    return items, sorted(record.get("final_extras", extras))


def _tree(tree: KnowledgeTree, key: str, depth: int, units: dict[str, Unit]) -> dict:
    node = tree.nodes[key]
    title = node.title.partition(" · ")[2] if node.kind == "region" else node.title
    return {"id": key, "title": title, "tokens": node.tokens, "child_count": len(node.children),
            "previews": [unit_label(units[item]) for item in node.top_units[:3]],
            "children": [_tree(tree, child, depth - 1, units) for child in node.children] if depth else []}


def audit_cases(exp: Experiment, root: Path, seeds: set[int], ledger: AttemptLedgers) -> list[dict]:
    eligible = []
    for task, row, groups in exp.paired("T6", seeds):
        controls = [next((run for run in groups.get(group, ()) if run.success is False), None) for group in ("C1", "B")]
        if all(controls):
            checks = _verification(row, set(task.meta.get("violations", ())))
            eligible.append((-len(checks), task.id, row.run_id, task, row, controls, checks))
    if not eligible:
        return []
    _, _, _, task, row, controls, checks = min(eligible, key=lambda item: item[:3])
    window = _window(row, exp.small)
    with TemporaryDirectory(prefix="ases-showcase-") as directory:
        workdir = prepare_workdir(task, Path(directory) / "repo")
        index = orchestrator.build_index(workdir, llm=None, run_id=row.run_id, window=window, profile="code")
        expected = row.meta.get("regions")
        if len(index.regions) != expected:
            LOG.warning("Showcase audit %s region count differs (%s recorded, %d regenerated)", row.run_id,
                        expected if type(expected) is int else "unknown", len(index.regions))
            return []
        owners = _owners(index)
        code = CodeItems(task, index.graph)
        truth = [{"item": item.item, "address": str(item.primary), "region": owners[item.primary.location]}
                 for item in code.truth]
        path = artifact(exp.path / "fidelity.json", root)
        records = json.loads(path.read_text(encoding="utf-8")).get("runs", {}) if path and path.is_file() else {}
        runs = []
        for run in (row, *controls):
            steps = (_pi_steps(exp, run, root, ledger, owners) if run.group == "B"
                     else _recorded_steps(run, index, owners, checks if run is row else {}))
            has_trace = bool(steps)
            calls, maximum = _usage(run, exp, ledger) if run is row else ([], None)
            if run is row:
                _bind_usage(steps, run, calls)
            if not steps or steps[-1]["action"] != "answer":
                steps.append({"step": steps[-1]["step"] + 1 if steps else 1, "action": "result", "techniques": []})
            funnel, extras = _funnel(run, code, records)
            runs.append({"group": run.group, "run_id": run.run_id, "success": run.success, "steps": steps,
                         "has_trace": has_trace, "funnel": funnel, "extras": extras, "max_total": maximum,
                         "window": _window(run, exp.big if run.group == "B" else window)})
        regions = [{"id": region.id, "tokens": region.tokens, "file_count": len(region.files),
                    "label": ", ".join(Path(file).stem for file in region.files[:3]),
                    "files": region.files} for region in index.regions]
        audit = {"id": "audit", "kind": "recorded", **_identity(task, exp, row), "regions": regions,
                 "repo_tokens": exp.repo_tokens, "window": window, "truth": truth, "runs": runs,
                 "techniques": _techniques(step for run in runs for step in run["steps"])}

        view = orchestrator.build_index(workdir, llm=None, run_id=row.run_id, window=window,
                                        profile="knowledge").knowledge
        assert view is not None
        outline = view.tree
        units = {unit.address: unit for items in view.graph.units.values() for unit in items}
        steps = [{"id": "tree", "techniques": ["globalview", "address"]},
                 {"id": "repo_map", "techniques": ["globalview"]}]
        tree = {"id": "tree", "kind": "offline", **_identity(task, exp, row), "steps": steps,
                "techniques": _techniques(steps), "root": _tree(outline, outline.root, 2, units),
                "repo_map": excerpt(index.repo_map, 1500), "map_tokens": row.meta.get("map_tokens"),
                "map_rebuilt": not row.meta.get("cards") and row.meta.get("map_tokens") == tokens.estimate(index.repo_map)}
        return [audit, tree]


def _whole_call(runs: Sequence[RunResult], exp: Experiment, ledger: AttemptLedgers) -> tuple[RunResult, int] | None:
    for run in runs:
        recorded, _ = _usage(run, exp, ledger)
        if len(recorded) == 1 and recorded[0] is not None and run.n_calls in {0, 1}:
            return run, recorded[0]
        if not recorded and run.n_calls == 1 and not run.rejected_calls and run.max_prompt_tokens:
            return run, run.max_prompt_tokens
    return None


def chain_case(exp: Experiment, seeds: set[int], ledger: AttemptLedgers) -> dict | None:
    for task, row, groups in exp.paired("T2", seeds):
        chain = task.meta.get("chain", {})
        names = chain.get("steps", [])
        if len(names) < 4 or (whole := _whole_call(groups.get("B0", ()), exp, ledger)) is None:
            continue
        control, whole_prompt = whole
        window = _window(row, exp.small)
        with TemporaryDirectory(prefix="ases-showcase-") as directory:
            workdir = prepare_workdir(task, Path(directory) / "repo")
            index = orchestrator.build_index(workdir, llm=None, run_id=row.run_id, window=window)
            owners = _owners(index)
            modules = {symbol.file: symbol.id for symbol in index.graph.symbols.values() if symbol.kind == "module"}
            steps = _trace(row)
            reads = {step["args"]["symbol"]: step["step"] + 1 for step in reversed(steps)
                     if step["action"] == "read_symbol" and "symbol" in step.get("args", {})}
            hops = []
            effects = chain.get("effects", chain.get("value_effects", task.meta.get("value_effects", {})))
            for i, name in enumerate(names):
                symbol = index.graph.definition(name) or index.graph.definition(f"shop.{name}")
                if symbol is None or symbol.file not in owners:
                    break
                if isinstance(effects, dict):
                    effect = effects.get(name, effects.get(symbol.id))
                else:
                    effect = effects[i] if isinstance(effects, list) and i < len(effects) else None
                hops.append({"id": f"hop-{i + 1}", "symbol": symbol.id, "module": modules[symbol.file],
                             "file": symbol.file, "region": owners[symbol.file], "step": reads.get(symbol.id),
                             "effect": effect, "techniques": ["address", "shard", "reasoning"]})
            if (len(hops) != len(names) or len({hop["module"] for hop in hops}) < 4
                    or len({hop["region"] for hop in hops}) < 3):
                continue
            calls, _ = _usage(row, exp, ledger)
            calculations = []
            for step in steps:
                if step["action"] == "calc":
                    number = step["step"] + 1
                    expr = str(step["args"].get("expr", step["args"].get("expression", "")))
                    calculations.append({"id": f"calc-{number}", "step": number, "result": tools.calc(expr),
                                         "techniques": ["address", "reasoning"]})
            answer = next((step.get("value") for step in reversed(steps) if step["action"] == "answer"), None)
            meter = {"id": "tokens", "techniques": ["invariant"]}
            return {"id": "chain", "kind": "recorded", **_identity(task, exp, row), "entry": chain.get("entry"),
                    "hops": hops, "calculations": calculations, "meter": meter,
                    "techniques": _techniques([*hops, *calculations, meter]),
                    "answer": answer, "truth": task.answer, "window": window, "calls": calls,
                    "whole": {"group": "B0", "run_id": control.run_id, "prompt": whole_prompt,
                              "window": _window(control, exp.big), "success": control.success,
                              "answer": final_line(control, task)},
                    "input_amount": task.meta.get("input", {}).get("amount")}
    return None


def _replacement(workdir: Path, args: dict) -> tuple[str, list[str]]:
    file, old, new = (args.get(key, "") for key in ("file", "old", "new"))
    if not all(isinstance(value, str) for value in (file, old, new)):
        return "unknown", []
    path = workdir / file
    resolved = artifact(path, workdir)
    if resolved is None or Path(file).is_absolute() or path.is_symlink() or max(len(old), len(new)) >= 300:
        return "unknown", []
    if not resolved.is_file():
        return "skipped", []
    before = resolved.read_text(encoding="utf-8")
    if not old or before.count(old) != 1 or old == new:
        return "skipped", []
    resolved.write_text(before.replace(old, new, 1), encoding="utf-8", newline="\n")
    changes = [excerpt(line, 185) for line in list(unified_diff(old.splitlines(), new.splitlines(), n=0))[2:]
               if line.startswith(("+", "-"))]
    return "applied", changes if len(changes) <= 6 else [*changes[:5], "…"]


def edit_case(exp: Experiment, seeds: set[int]) -> dict | None:
    eligible = []
    for task, row, groups in exp.paired("T3", seeds):
        trace = _trace(row)
        controls = [run for group in ("C1", "A") for run in groups.get(group, ())]
        failed = next((run for run in controls if run.success is False), None)
        tests = sum(event["action"] == "run_tests" for event in trace)
        if any(event["action"] == "replace" for event in trace):
            eligible.append((failed is None, -tests, task.id, row.run_id, task, row, [failed] if failed else controls))
    if not eligible:
        return None
    _, _, _, _, task, row, controls = min(eligible, key=lambda item: item[:4])
    with TemporaryDirectory(prefix="ases-showcase-") as directory:
        workdir = prepare_workdir(task, Path(directory).resolve() / "repo")
        steps, touched = [], set()
        known, tested = True, None

        def check(step: int, phase: str = "trace") -> None:
            nonlocal tested
            if known and tested is None:
                tested = tools.run_tests(workdir)
            steps.append({"id": f"test-{step}-{phase}", "step": step, "action": "run_tests", "phase": phase,
                          "ok": tested.ok if tested else None, "techniques": ["merge"],
                          "failure": excerpt(next((line for line in tested.summary.splitlines()
                                                   if line.startswith("FAILED ")), ""), 185) if tested and not tested.ok else ""})

        check(0, "initial")
        for event in _trace(row):
            action, step = event["action"], event["step"] + 1
            if action == "replace":
                args = event.get("args", {})
                state, diff = _replacement(workdir, args) if known else ("unknown", [])
                file = args.get("file", "")
                if state == "applied":
                    touched.add(file)
                    tested = None
                if state == "unknown":
                    known, tested = False, None
                steps.append({"id": f"edit-{step}", "step": step, "action": action, "file": file, "diff": diff,
                              "state": state, "techniques": ["consistency", "address"]})
            elif action == "run_tests":
                check(step)
            elif action in {"delegate", "create_file"}:
                known, tested = False, None
        check(row.meta.get("steps", _trace(row)[-1]["step"] + 2), "final")
    return {"id": "edit", "kind": "recorded", **_identity(task, exp, row), "steps": steps, "success": row.success,
            "techniques": _techniques(steps), "files_touched": len(touched), "replay_complete": known,
            "controls": [{"group": run.group, "success": run.success, "run_id": run.run_id} for run in controls]}


_STORY_TAGS = {
    "eviction": ["protocol", "consistency"], "edited_claim": ["consistency", "address"],
    "conflicting_experts": ["protocol", "consistency", "merge"], "unseen_file": ["protocol", "address"],
    "outside_request": ["protocol", "address", "reasoning"],
    "recursive_split": ["shard", "address", "merge"],
    "automatic_review": ["protocol", "consistency", "merge"],
}


def _synthdocs(path: Path, seeds: set[int]) -> dict | None:
    tasks = read_tasks(path) if path.is_file() else []
    for task in sorted(tasks, key=lambda task: task.id):
        truth = task.meta.get("truth_items", [])
        if (task.type != "T7" or task.repo_seed in seeds or (task.repo or {}).get("kind", "synthdocs") != "synthdocs"
                or not truth):
            continue
        with TemporaryDirectory(prefix="ases-showcase-") as directory:
            workdir = prepare_workdir(task, Path(directory) / "repo")
            reader = SourceReader(workdir, codegraph.build(workdir))
            for item in truth:
                addresses = list(map(Address.parse, item["addresses"]))
                by_kind = {address.kind: address for address in addresses}
                if not {"heading", "key", "symbol"} <= by_kind.keys():
                    continue
                key = by_kind["key"]
                excerpts = []
                for kind in ("heading", "key", "symbol"):
                    address = by_kind[kind]
                    span = reader.read(address)
                    lines = span.file.numbered(span.spans).splitlines()
                    if kind == "heading":
                        words = key.parts[-1].split("_")[-2:]
                        lines = [line for line in lines if "|" in line.partition("|")[2]
                                 and all(f"`{word}`" in line for word in words)] or lines
                    excerpts.append({"id": kind, "address": str(address), "source": "\n".join(lines[:8]),
                                     "techniques": ["address", "reasoning"]})
                return {"task": task.id, "type": task.type, "excerpts": excerpts, "evidence_item": item["item"],
                        "truth": [{"item": entry["item"], "addresses": entry["addresses"]} for entry in truth]}
    LOG.warning("Showcase SynthDocs example omitted: no matching public development task")
    return None


def simulation_case(tasks: Path, seeds: set[int]) -> dict:
    scenarios = []
    for name, replay in STORIES.items():
        with TemporaryDirectory(prefix="ases-showcase-") as directory:
            scenario = {"id": name, "techniques": _STORY_TAGS[name]}
            for protocol in PROTOCOLS:
                root = Path(directory) / protocol
                root.mkdir()
                run = replay(root, protocol)
                board = run.board
                scenario[protocol] = {"outcome": run.result.answer if run.result.answer is not None else run.result.answer_text,
                                      "board": None if board is None else [
                                          {key: entry[key] for key in ("id", "claim", "status", "version", "addresses")}
                                          for entry in board["entries"]],
                                      "coverage": board["coverage"] if board else []}
            scenarios.append(scenario)
    docs = _synthdocs(tasks, seeds)
    return {"id": "simulation", "kind": "simulated", "scenarios": scenarios, "synthdocs": docs,
            "techniques": _techniques([*scenarios, *(docs["excerpts"] if docs else [])])}


def _techniques(steps: Iterable[dict]) -> list[str]:
    return list(dict.fromkeys(tag for step in steps for tag in step["techniques"]))


def _public(value: object, clean: Callable[[str], str]) -> object:
    if isinstance(value, str):
        return _ABSOLUTE.sub("…", clean(value))
    if isinstance(value, list):
        return [_public(item, clean) for item in value]
    if isinstance(value, dict):
        return {key: _public(item, clean) for key, item in value.items()}
    return value


def byte_size(showcase: dict) -> int:
    text = json.dumps(showcase, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return len(text.replace("<", r"\u003c").encode("utf-8"))


def build_showcase(root: Path, experiments: Iterable[Experiment], docs_tasks: Path, seeds: set[int],
                   ledger: AttemptLedgers, copy: dict, clean: Callable[[str], str]) -> dict:
    by_round = {exp.round: exp for exp in experiments}
    r1, r2 = by_round.get("R1"), by_round.get("R2")
    audit = audit_cases(r2, root, seeds, ledger) if r2 else []
    chain = chain_case(r2, seeds, ledger) if r2 else None
    edit = edit_case(r1, seeds) if r1 else None
    candidates = {case["id"]: case for case in [*audit, chain, edit, simulation_case(docs_tasks, seeds)] if case}
    showcase = {"copy": copy, "cases": []}
    if byte_size(showcase) > MAX_BYTES:
        raise ValueError("Showcase copy exceeds the embedded JSON size limit")
    for case_id in ("audit", "chain", "edit", "tree", "simulation"):
        if case_id not in candidates:
            LOG.warning("Showcase case %s omitted: no matching recorded run", case_id)
            continue
        case = _public(candidates[case_id], clean)
        if byte_size({**showcase, "cases": [*showcase["cases"], case]}) > MAX_BYTES:
            LOG.warning("Showcase case %s omitted: embedded JSON would exceed %d bytes", case_id, MAX_BYTES)
            continue
        showcase["cases"].append(case)
    return showcase
