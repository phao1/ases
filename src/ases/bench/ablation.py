"""Run and compare matched benchmark ablations."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from statistics import fmean

from ases.core.techniques import Techniques
from ases.model_options import profile_from_args
from ases.models import ModelProfile

from .cli_run import add_run_arguments, csv_values, experiment_lock, run_experiment, select_tasks
from .grade import synthdocs_audit_entries
from .report import _sign_test, latest_results, write_markdown
from .schema import QA_TYPES, RunResult, Task, read_results


def _t7_scores(pairs: list[tuple[Task, RunResult]]) -> dict:
    audits = matched = reported = expected = 0
    for task, row in pairs:
        if task.type != "T7":
            continue
        audits += 1
        truth = set(task.meta["violations"])
        names = set(synthdocs_audit_entries(row.answer_text) or ())
        matched += len(truth & names)
        reported += len(names)
        expected += len(truth)
    return {"matched": matched, "reported": reported, "expected": expected,
            "precision": matched / max(1, reported) if audits else None,
            "recall": matched / max(1, expected) if audits else None}


def _resources(rows: list[RunResult]) -> dict[str, float | None]:
    values = {"calls": [row.n_calls for row in rows], "seconds": [row.secs for row in rows],
              "cost_usd": [row.cost_usd for row in rows],
              "tokens": [row.meta.get("prompt_tokens_total", 0) + row.meta.get("completion_tokens_total", 0)
                         for row in rows]}
    return {name: fmean(series) if series else None for name, series in values.items()}


def _paired(full: dict[str, RunResult], ablated: dict[str, RunResult], tasks: list[Task], *,
            group: str, reps: int) -> dict:
    full_pairs, off_pairs = [], []
    votes: dict[str, list[tuple[bool, bool]]] = defaultdict(list)
    for task in tasks:
        for rep in range(reps):
            run_id = f"{group}-{task.id}-r{rep}"
            a, b = full.get(run_id), ablated.get(run_id)
            if (a is None or b is None or a.success is None or b.success is None
                    or a.error.startswith("infra:") or b.error.startswith("infra:")):
                continue
            full_pairs.append((task, a))
            off_pairs.append((task, b))
            votes[task.id].append((a.success, b.success))
    rates = [(fmean(a for a, _ in sample), fmean(b for _, b in sample)) for sample in votes.values()]
    full_only = sum(a >= .5 > b for a, b in rates)
    off_only = sum(b >= .5 > a for a, b in rates)
    p_value = _sign_test(full_only, off_only)
    if full_only + off_only < 6:
        verdict = "样本不足，不下结论"
    elif p_value >= .05:
        verdict = "成功率差异尚不明确"
    elif full_only > off_only:
        verdict = "全开组的成功率较高"
    else:
        verdict = "关闭后成功率较高"
    full_rate = fmean(a for a, _ in rates) if rates else None
    off_rate = fmean(b for _, b in rates) if rates else None
    return {
        "paired_tasks": len(rates), "paired_runs": len(full_pairs), "full_only": full_only,
        "ablated_only": off_only, "discordant_pairs": full_only + off_only,
        "full_success_rate": full_rate, "ablated_success_rate": off_rate,
        "success_delta": fmean(a - b for a, b in rates) if rates else None,
        "mcnemar_p": p_value, "verdict": verdict,
        "t7": {"full": _t7_scores(full_pairs), "ablated": _t7_scores(off_pairs)},
        "resources": {"full": _resources([row for _, row in full_pairs]),
                      "ablated": _resources([row for _, row in off_pairs])},
    }


def _number(value: float | None, format_spec: str) -> str:
    return "—" if value is None else format(value, format_spec)


def _markdown(report: dict) -> str:
    comparisons = report["comparisons"]
    lines = ["# 技术消融", "",
             "每题先按两组均有结果的同次重复配对，再计算各组的平均成功率。"
             "题内成功率至少为 50% 记为成功。精确 McNemar 检验采用双侧 p 值。"
             "成功率差为全开组减去关闭组。", "",
             "| 关闭项 | 配对题目 | 配对运行 | 仅全开成功 | 仅关闭后成功 | 成功率差 | p 值 | 判定 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for switch, result in comparisons.items():
        delta = result["success_delta"]
        lines.append(f"| {switch} | {result['paired_tasks']} | {result['paired_runs']} | {result['full_only']} | "
                     f"{result['ablated_only']} | {_number(delta, '+.1%')} | {result['mcnemar_p']:.4g} | "
                     f"{result['verdict']} |")
    lines.extend(["", "## T7 条目和运行开销", "", "每格依次列出全开组和关闭组。开销是每次配对运行的平均值。", "",
                  "| 关闭项 | 条目精确率 | 条目召回率 | 调用数 | 输入和输出 token | 秒 | 美元 |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for switch, result in comparisons.items():
        cells = []
        for section, name, fmt in (("t7", "precision", ".1%"), ("t7", "recall", ".1%"),
                                   ("resources", "calls", ".1f"), ("resources", "tokens", ",.0f"),
                                   ("resources", "seconds", ".2f"), ("resources", "cost_usd", ".4f")):
            cells.append(" / ".join(_number(result[section][arm][name], fmt) for arm in ("full", "ablated")))
        lines.append("| " + " | ".join([switch, *cells]) + " |")
    for switch, result in comparisons.items():
        if result["also_disabled"]:
            lines.extend(["", f"关闭 `{switch}` 会同时关闭 `{'`, `'.join(result['also_disabled'])}`。"])
    return "\n".join(lines) + "\n"


def _arms(switches: list[str], tasks: list[Task], group: str) -> dict[str, Techniques]:
    if not switches or set(switches) - Techniques.__dataclass_fields__.keys():
        raise ValueError("--switches must list one or more of " + ", ".join(Techniques.__dataclass_fields__))
    if "recall" in switches and switches != ["recall"]:
        raise ValueError("Run the recall ablation separately under protocol v2")
    multi = group == "C"
    all_qa = all(task.type in QA_TYPES for task in tasks)
    if group == "C1" and set(switches).intersection({"consult", "sweep", "recursive"}):
        raise ValueError("Ablating consult, sweep or recursive requires helper agents (group C)")
    if "sweep" in switches and not all_qa:
        raise ValueError("Ablating sweep requires selecting only QA tasks")
    full = Techniques(index="knowledge", protocol="v2", consult="on" if multi else "off",
                      sweep="on" if multi and all_qa else "auto", verify="on", global_view="on",
                      recursive="on" if "recursive" in switches else "auto",
                      resolve="on" if "resolve" in switches else "auto")
    if switches == ["recall"]:
        return {"full": replace(full, recall="cited"), "no-recall": full}
    alternatives = {
        "index": {"index": "code", "global_view": "off"},
        "protocol": {"protocol": "v1", "consult": "off", **({"resolve": "off"} if full.resolve == "on" else {})},
    }
    arms = {"full": full}
    for switch in switches:
        arms[f"no-{switch}"] = replace(full, **alternatives.get(switch, {switch: "off"}))
    return arms


def _run_ablation(args: argparse.Namespace) -> int:
    profile = profile_from_args(args)
    tasks = select_tasks(args, [args.group], profile)
    switches = csv_values(args.switches)
    arms = _arms(switches, tasks, args.group)
    with experiment_lock(args.exp):
        return _run_arms(args, tasks, switches, arms, profile)


def _run_arms(args: argparse.Namespace, tasks: list[Task], switches: list[str], arms: dict[str, Techniques],
              profile: ModelProfile) -> int:
    budget = args.budget / len(arms) if profile.has_price else args.budget
    by_arm = {}
    for name, selected in arms.items():
        exp = args.exp / name
        code = run_experiment(args, [args.group], tasks, selected, exp=exp, budget=budget, profile=profile)
        if code:
            return code
        results = exp / "results.jsonl"
        by_arm[name] = latest_results(read_results(results)) if results.is_file() else {}

    comparisons = {}
    for switch in switches:
        arm = f"no-{switch}"
        result = _paired(by_arm["full"], by_arm[arm], tasks, group=args.group, reps=args.reps)
        also_disabled = [name for name in Techniques.__dataclass_fields__ if name != switch
                         and getattr(arms[arm], name) != getattr(arms["full"], name)]
        comparisons[switch] = {"arm": arm, "also_disabled": also_disabled, **result}
    report = {"group": args.group, "tasks": str(args.tasks.resolve()), "reps": args.reps,
              "budget_usd": args.budget, "budget_per_arm_usd": budget if profile.has_price else None,
              "arms": {name: selected.to_dict() for name, selected in arms.items()}, "comparisons": comparisons}
    write_markdown(args.exp / "ablation.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(write_markdown(args.exp / "ablation.md", _markdown(report)))
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("ablate", help="compare full ASES with individual techniques disabled",
                                   description="For priced models, the budget is divided evenly between the arms.")
    add_run_arguments(parser)
    parser.add_argument("--switches", required=True, help="comma-separated technique names")
    parser.add_argument("--group", choices=("C", "C1"), default="C")
    parser.set_defaults(handler=_run_ablation)
