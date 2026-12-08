"""Evaluate the registered comparisons and validity gates of an ecc-v2 experiment."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from math import fsum
from pathlib import Path
from statistics import fmean

from ases.core.techniques import Techniques
from ases.ledger import Ledger

from .formal import _Gate, _SeedRuns, _Unit, _compare, _effect, _units
from .formal_v2 import EDIT_GROUPS, EDIT_KINDS, QA_KINDS, FrozenProtocol, source_tree
from .protocol import Comparison, Protocol
from .report import _sign_test, comparison_verdict, group_window, latest_results, split_infra
from .runners import _run_id
from .schema import RunResult, Task

VERDICTS = {"insufficient pairs": "配对不足", "uninformative": "结果全对或全错，无法区分",
            "non-inferior": "非劣", "inferior": "劣于", "inconclusive": "区间跨过非劣界值"}


@dataclass
class _SeedAudit:
    runs: _SeedRuns
    planned: dict[str, tuple[str, Task]]
    ledger: list[dict]
    unexpected_rows: int


def _read_rows(path: Path) -> list[RunResult]:
    if not path.is_file():
        return []
    rows = []
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except ValueError:
                if line.endswith(b"\n"):
                    raise
                break  # The runner can recover an interrupted final append on resume.
            rows.append(RunResult(**data))
    return rows


def _audit_seed(protocol: FrozenProtocol, seed: int, path: Path, tasks: list[Task]) -> _SeedAudit:
    settings = protocol.settings
    planned = {_run_id(group, task, rep): (group, task)
               for group, task, rep in product(settings.groups, tasks, range(settings.reps))
               if (group, task.type) in protocol.plan.techniques}
    latest = latest_results(_read_rows(path.with_name("results.jsonl")))
    rows = []
    for run_id, (group, task) in planned.items():
        row = latest.get(run_id)
        if row is not None and row.task_id == task.id and row.group == group and type(row.success) is bool:
            rows.append(row)
    valid, infra = split_infra(rows)
    missing = sorted(planned.keys() - {row.run_id for row in rows})
    ledger = Ledger(path.with_name("ledger.jsonl")).entries()
    runs = _SeedRuns(seed, tasks, valid, infra, len(planned), missing, True,
                     fsum(entry.get("cost_usd", 0) for entry in ledger))
    return _SeedAudit(runs, planned, ledger, len(latest) - len(rows))


def _window_gate(protocol: FrozenProtocol, seeds: list[_SeedAudit]) -> tuple[_Gate, bool]:
    settings = protocol.settings
    limits = {group: group_window(group, settings.small_window, settings.big_window) for group in settings.groups}
    maxima: dict[str, int] = defaultdict(int)
    delivered = over = unknown = unmetered = estimated = 0
    row_flags = row_over = row_unknown = 0
    for seed in seeds:
        for row in (*seed.runs.valid, *seed.runs.infra):
            # Check the latest attempt summary as well as the ledger, which retains interrupted attempts.
            used = row.meta.get("max_delivered_tokens")
            row_over += type(used) is int and used > limits[row.group]
            row_unknown += row.n_calls > 0 and (type(used) is not int or used < 0)
            row_flags += bool(row.meta.get("unmetered_calls") or row.meta.get("estimated_usage_calls"))
        for entry in seed.ledger:
            unmetered += bool(entry.get("unmetered"))
            estimated += bool(entry.get("usage_estimated"))
            if entry.get("rejected") or not 200 <= entry.get("status", 200) < 300:
                continue
            delivered += 1
            run = seed.planned.get(str(entry.get("run_id", "")).split(".", 1)[0])
            prompt, completion = entry.get("prompt_tokens"), entry.get("completion_tokens")
            if run is None or type(prompt) is not int or type(completion) is not int or prompt <= 0 or completion < 0:
                unknown += 1
                continue
            group, _ = run
            used = prompt + completion
            maxima[group] = max(maxima[group], used)
            over += used > limits[group] or entry.get("window") != limits[group]
    approximate = bool(unmetered or estimated or row_flags)
    method = "estimated（估算）" if approximate else "实测"
    status = ("，协议允许估算" if protocol.accept_estimated else "，协议要求实测") if approximate else ""
    ranges = "、".join(f"{group} {maxima[group]}/{limits[group]}" for group in settings.groups)
    details = (f"{method}{status}。账本有 {delivered} 次交付、{over} 次窗口异常、{unknown} 次用量缺失、"
               f"{unmetered} 次未计量、{estimated} 次使用估算。结果行有 {row_flags} 行含估算或未计量，"
               f"{row_over + row_unknown} 项窗口异常。各组最大交付量及上限为 {ranges}。")
    passed = delivered > 0 and not (over or unknown or row_over or row_unknown) and (
        not approximate or protocol.accept_estimated)
    return _Gate("窗口合规", passed, details), approximate


def _cross_window_gate(protocol: FrozenProtocol, seeds: list[_SeedAudit]) -> _Gate:
    small, big = protocol.settings.small_window, protocol.settings.big_window
    passing = 0
    details = []
    for seed in seeds:
        rows = [row for row in seed.runs.valid if row.group == "B0"]
        prompts = [row.meta.get("accepted_max_prompt_tokens", 0) for row in rows]
        observed = [prompt for prompt in prompts if type(prompt) is int and prompt > 0]
        good = sum(type(prompt) is int and small < prompt <= big and not row.meta.get("skipped_files")
                   for row, prompt in zip(rows, prompts, strict=True))
        passing += good > 0 and good == len(rows)
        bounds = f"{min(observed):,}–{max(observed):,}" if observed else "无有效输入"
        estimated = "（含估算）" if any(row.meta.get("estimated_usage_calls") or
                                      row.meta.get("unmetered_calls") for row in rows) else ""
        details.append(f"{seed.runs.seed} 有 {good}/{len(rows)} 行达标，输入 {bounds}{estimated}")
    return _Gate("B0 跨窗", passing == len(seeds),
                 f"每个种子的有效 B0 整仓输入均须满足 {small:,} < 输入 ≤ {big:,}。"
                 + "，".join(details) + "。")


def _integrity_gate(protocol: FrozenProtocol, seeds: list[_SeedAudit]) -> _Gate:
    commits: dict[str, str | None] = {}
    checked = mismatches = unexpected = 0
    identity = protocol.plan.identity() | {"kernel": protocol.kernel_name, "kernel_version": protocol.kernel_version,
                                           "isolation": protocol.isolation}
    for seed in seeds:
        unexpected += seed.unexpected_rows
        for row in (*seed.runs.valid, *seed.runs.infra):
            checked += 1
            commit = row.meta.get("git_commit", "")
            if not isinstance(commit, str) or commit.endswith("+dirty"):
                mismatches += 1
                continue
            if commit not in commits:
                commits[commit] = source_tree(commit)
            _, task = seed.planned[row.run_id]
            selected = protocol.plan.techniques[row.group, task.type].for_resume()
            try:
                actual = Techniques.parse(row.meta.get("techniques")).for_resume()
            except ValueError:
                actual = None
            mismatches += (commits[commit] != protocol.src_tree or actual != selected
                           or any(row.meta.get(key) != value for key, value in identity.items()))
    return _Gate("冻结完整性", mismatches == unexpected == 0,
                 f"题集与协议的哈希已核对。核对 {checked} 行的源码、模型、内核、隔离和技术设置，"
                 f"{mismatches} 行不匹配，另有 {unexpected} 行不属于已登记的运行单元。")


def _comparison_rows(settings: Protocol, label: str, comparisons: tuple[Comparison, ...],
                     units: list[_Unit]) -> tuple[list[str], list[tuple[str, str]]]:
    rows, verdicts = [], []
    for comparison in comparisons:
        pair = " vs ".join(comparison)
        stat = _compare(settings, comparison, units)
        if stat is None:
            verdict = "insufficient pairs"
            rows.append(f"| {label} | {pair} | 0 | — | — | — | — | — | — | — | — | {VERDICTS[verdict]} |")
        else:
            a, b = stat.rates
            only_a, only_b = stat.discordant
            both, neither = stat.concordant
            verdict = comparison_verdict(stat.pairs, settings.min_pairs, *stat.interval, settings.epsilon, a, b)
            rows.append(f"| {label} | {pair} | {stat.pairs} | {a:.1%} / {b:.1%} | {both} | {neither} | "
                        f"{only_a} | {only_b} | {_effect(stat)} | {_sign_test(only_a, only_b):.4g} | "
                        f"{VERDICTS[verdict]} |")
        verdicts.append((pair, verdict))
    return rows, verdicts


def _outcome_lines(seeds: list[_SeedAudit]) -> list[str]:
    by_condition = defaultdict(list)
    for seed in seeds:
        for row in seed.runs.valid:
            _, task = seed.planned[row.run_id]
            by_condition[row.group, task.type].append(row)
    lines = ["| 组 | 题型 | 有效运行 | 成功率 | 平均调用数 | 平均秒数 | 平均美元 |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for (group, kind), rows in sorted(by_condition.items()):
        lines.append(f"| {group} | {kind} | {len(rows)} | {fmean(row.success for row in rows):.1%} | "
                     f"{fmean(row.n_calls for row in rows):.1f} | {fmean(row.secs for row in rows):.2f} | "
                     f"{fmean(row.cost_usd for row in rows):.6f} |")
    return lines


def _headline(protocol: FrozenProtocol, gates: list[_Gate], primary: list[tuple[str, str]], approximate: bool) -> str:
    failed = [gate.name for gate in gates if not gate.passed]
    if approximate and not protocol.accept_estimated:
        return "未决定，因为窗口用量含估算或未计量调用，冻结协议要求实测。"
    if failed:
        return f"未决定，因为{'、'.join(failed)}未达到预登记门槛。"
    estimate_note = "，窗口合规采用协议预先允许的估算" if approximate else ""
    if all(verdict == "non-inferior" for _, verdict in primary):
        return f"通过，因为 C 对 B 和 B0 的两项问答主比较均达到非劣标准{estimate_note}。"
    inferior = [pair for pair, verdict in primary if verdict == "inferior"]
    if inferior:
        return f"不通过，因为{'和'.join(inferior)}的成功率差区间上界低于非劣界值{estimate_note}。"
    unresolved = "、".join(f"{pair} {VERDICTS[verdict]}" for pair, verdict in primary if verdict != "non-inferior")
    return f"未决定，因为问答主比较仍有未定项（{unresolved}）。"


def build_formal_report(protocol: FrozenProtocol, tasks: dict[int, tuple[Path, list[Task]]]) -> str:
    settings = protocol.settings
    seeds = [_audit_seed(protocol, seed, path, rows) for seed, (path, rows) in tasks.items()]
    unit_rows = _units([seed.runs for seed in seeds])
    qa = [unit for unit in unit_rows if unit.kind in QA_KINDS]
    edits = [unit for unit in unit_rows if unit.kind in EDIT_KINDS]
    expected = sum(seed.runs.expected for seed in seeds)
    missing = [f"seed-{seed.runs.seed}/{run_id}" for seed in seeds for run_id in seed.runs.missing]
    infra = sum(len(seed.runs.infra) for seed in seeds)
    fraction = infra / expected
    window, approximate = _window_gate(protocol, seeds)
    gates = [
        _Gate("数据完整", not missing, f"已有 {expected - len(missing)}/{expected} 个预登记运行单元。"),
        _Gate("基础设施失败比例", fraction <= settings.max_infra_fraction,
              f"{infra}/{expected}（{fraction:.2%}），上限 {settings.max_infra_fraction:.0%}。"),
        window, _cross_window_gate(protocol, seeds), _integrity_gate(protocol, seeds),
    ]
    primary_rows, primary = _comparison_rows(settings, "问答合计", settings.primary, qa)
    secondary_rows, _ = _comparison_rows(settings, "问答合计", settings.secondary, qa)
    edit_rows, _ = _comparison_rows(settings, "修改合计", (EDIT_GROUPS,), edits)
    breakdown = [row for kind in QA_KINDS for row in _comparison_rows(
        settings, kind, settings.primary, [unit for unit in qa if unit.kind == kind])[0]]
    header = [
        "| 范围 | 比较 | 配对数 | 成功率 | 均对 | 均错 | 仅前者对 | 仅后者对 | 差值（百分点） | "
        "95% 双侧区间（百分点） | 符号检验 p 值 | 判定 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    lines = [
        _headline(protocol, gates, primary, approximate), "",
        f"协议 `{settings.name}` 的 SHA-256 为 `{settings.sha256}`。",
        f"小窗 {settings.small_window:,}，大窗 {settings.big_window:,}，仓库目标 {settings.repo_tokens:,} token，"
        f"{len(settings.seeds)} 个种子，每题每组重复 {settings.reps} 次。",
        f"本地内核为 {protocol.kernel_name} {protocol.kernel_version}，隔离模式为 {protocol.isolation}。", "",
        "## 主比较", "",
        "每个种子内每题先对有效重复取平均，再配对计算成功率差。区间按种子和题型分层，"
        f"用 {settings.n_boot:,} 次有放回重采样得到。非劣界值为 −{settings.epsilon * 100:g} 个百分点，"
        f"每项比较至少需要 {settings.min_pairs} 对。四格计数以题内成功率达到 50% 为成功。", "",
        *header, *primary_rows, *breakdown, "", "## 次要比较", "", *header, *secondary_rows, *edit_rows,
        "", "## 有效性门槛", "", "| 门槛 | 状态 | 记录 |", "| --- | --- | --- |",
        *(f"| {gate.name} | {'✓' if gate.passed else '✗'} | {gate.detail} |" for gate in gates),
    ]
    if missing:
        lines += ["", f"缺少 {len(missing)} 个运行单元，最多列出前 20 个。", "",
                  *(f"- `{run}`" for run in missing[:20])]
    ledger_cost = fsum(seed.runs.ledger_cost for seed in seeds)
    lines += [
        "", "## 各组结果", "", *_outcome_lines(seeds), "",
        f"所有尝试的账本费用合计为 ${ledger_cost:.6f}。基础设施失败的运行已从配对和各组结果排除。", "",
        "## 结论的适用范围", "",
        "结论限于这批合成问答、冻结的模型与两档窗口。真实仓库、其他模型和更大规模仍需另行验证。",
        "修改题及 C1 比较仅供次要分析。非劣判定本身不足以确立优效或成本优势。",
    ]
    if approximate:
        lines.append("窗口估算的误差仍需用实测核对。")
    return "\n".join(lines) + "\n"
