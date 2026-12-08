"""Incremental accounting and reports for portal benchmark batches."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from html import escape
from pathlib import Path
from statistics import fmean, median
from threading import RLock
from time import time

from ases.bench.report import DEFAULT_EPSILON, MIN_PAIRS, group_window, paired_comparisons, split_infra
from ases.bench.schema import QA_TYPES, RunResult, Task, complete_records
from ases.bench.suites import eligible
from ases.ledger import Ledger


def records(path: Path, *, repair: bool = False) -> Iterator[dict]:
    """Keep complete JSONL records after an interrupted append."""
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path.name)
    with path.open("r+b" if repair else "rb") as stream:
        yield from complete_records(stream, repair_tail=repair)


@dataclass
class Usage:
    calls: int = 0
    tokens: int = 0
    max_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, entry: dict) -> None:
        used = entry.get("prompt_tokens", 0) + entry.get("completion_tokens", 0)
        self.calls += 1
        self.tokens += used
        self.max_tokens = max(self.max_tokens, used)
        self.cost_usd += entry.get("cost_usd", 0.0)


class BatchLedger(Ledger):
    """Index call rows for the gateway and runners while keeping the standard ledger on disk."""

    def __init__(self, path: Path, windows: dict[str, int], progress: BatchProgress) -> None:
        super().__init__(path)
        self.windows, self.progress = windows, progress
        self.lock = RLock()
        self.rows: list[dict] = []
        self.families: dict[str, list[dict]] = defaultdict(list)
        self.cost = 0.0
        for entry in records(path, repair=True):
            self._index(entry)

    def _index(self, entry: dict) -> None:
        run_id = entry["run_id"]
        family = run_id if run_id in self.windows else run_id.rpartition(".")[0]
        self.rows.append(entry)
        self.families[family].append(entry)
        self.cost += entry.get("cost_usd", 0.0)
        self.progress.call(entry)

    def record(self, entry: dict) -> None:
        with self.lock:
            super().record(entry)
            self._index(entry)

    def entries(self, run_id: str | None = None, *, family: bool = False, since: float = 0.0) -> list[dict]:
        with self.lock:
            parent = run_id if run_id in self.windows else (run_id or "").rpartition(".")[0]
            rows = self.rows if run_id is None else self.families.get(parent, ())
            return [row for row in rows if (run_id is None or family and parent == run_id or row["run_id"] == run_id)
                    and (not since or row.get("ts", since) >= since)]

    def total_cost(self) -> float:
        with self.lock:
            return self.cost


def outcome(row: RunResult, task_type: str) -> tuple[str, str]:
    if row.error.startswith("infra:"):
        status = re.fullmatch(r"infra: upstream ([0-9,]+)", row.error)
        return ("infra", f"模型接口返回错误（{status[1]}）" if status is not None
                else "运行环境出错，请检查模型服务、内核或题集文件。")
    if row.success:
        return "pass", "符合评分要求"
    if row.success is None:
        return "ungraded", "没有评分结果"
    error = row.error.lower()
    if "window" in error or "contextoverflow" in error or "promptoverflow" in error:
        return "fail", "超过窗口上限"
    if "budget" in error:
        return "fail", "达到调用或费用上限"
    if "timed out" in error or "timed out" in row.meta.get("grade_detail", ""):
        return "fail", "运行超时"
    if error:
        return "fail", "运行没有完成"
    return "fail", "答案与评分要求不符" if task_type in QA_TYPES else "代码改动未通过测试"


@dataclass(frozen=True)
class ActiveRun:
    run_id: str
    task_id: str
    group: str
    rep: int
    started_at: float


def _rate(rows: list[RunResult]) -> dict:
    scores = [row.success for row in rows if row.success is not None]
    return {"scored": len(scores), "passed": sum(scores), "rate": fmean(scores) if scores else None}


def _multiple(rows: dict[str, dict[str, list[RunResult]]], group: str, field: str) -> float | None:
    def average(runs: list[RunResult]) -> float:
        if field == "seconds":
            return fmean(row.secs for row in runs)
        return fmean(row.meta.get("prompt_tokens_total", 0) + row.meta.get("completion_tokens_total", 0)
                     for row in runs)

    common = sorted(rows["C"].keys() & rows[group].keys())
    if common and (reference := fmean(average(rows[group][task]) for task in common)) > 0:
        return fmean(average(rows["C"][task]) for task in common) / reference
    return None


class BatchProgress:
    def __init__(self, tasks: list[Task], groups: tuple[str, ...], *, small_window: int, big_window: int,
                 reps: int, concurrency: int, free: bool) -> None:
        self.tasks = tasks
        self.types = {task.id: task.type for task in tasks}
        self.groups = groups
        self.windows = {group: group_window(group, small_window, big_window) for group in groups}
        self.task_groups = [{"id": task.id, "type": task.type, "groups": [g for g in groups if eligible(task, g)]}
                            for task in tasks]
        self.totals = {group: reps * sum(eligible(task, group) for task in tasks) for group in groups}
        self.concurrency, self.free = concurrency, free
        self.rows: dict[str, RunResult] = {}
        self.active: dict[str, ActiveRun] = {}
        self.usage = {group: Usage() for group in groups}
        self.total_usage = Usage()
        self.version = 0
        self.lock = RLock()
        self._report: tuple[int, dict] | None = None

    def start(self, run_id: str, group: str, task: Task, rep: int) -> None:
        with self.lock:
            self.active[run_id] = ActiveRun(run_id, task.id, group, rep, time())

    def stop(self) -> None:
        with self.lock:
            self.active.clear()

    def finish(self, row: RunResult) -> None:
        with self.lock:
            self.rows[row.run_id] = replace(row, answer_text="", meta={
                key: row.meta[key] for key in ("prompt_tokens_total", "completion_tokens_total", "grade_detail")
                if key in row.meta
            })
            self.active.pop(row.run_id, None)
            self.version += 1

    def call(self, entry: dict) -> None:
        group = entry["run_id"].partition("-")[0]
        with self.lock:
            self.total_usage.add(entry)
            if group in self.usage:
                self.usage[group].add(entry)

    def infra_ids(self) -> set[str]:
        return {row.run_id for row in self.rows.values() if row.error.startswith("infra:")}

    def snapshot(self, *, active: bool) -> dict:
        with self.lock:
            now = time()
            finished, counts, durations = [], defaultdict(lambda: defaultdict(int)), []
            for row in self.rows.values():
                state, reason = outcome(row, self.types[row.task_id])
                counts[row.group][state] += 1
                durations.append(row.secs)
                finished.append({"task_id": row.task_id, "group": row.group, "rep": int(row.run_id.rsplit("-r", 1)[1]),
                                 "status": state, "reason": reason, "elapsed_s": row.secs})
            groups = {group: {"total": self.totals[group], "done": sum(counts[group].values()),
                              "passes": counts[group]["pass"], "failures": counts[group]["fail"],
                              "infra_errors": counts[group]["infra"], "window": self.windows[group],
                              **asdict(self.usage[group])} for group in self.groups}
            usage = asdict(self.total_usage)
            if self.free:
                del usage["cost_usd"]
                for entry in groups.values():
                    del entry["cost_usd"]
            remaining = sum(group["total"] - group["done"] for group in groups.values())
            return {"groups": groups, "usage": usage, "tasks": self.task_groups, "finished": finished,
                    "running": [{**asdict(run), "elapsed_s": max(0.0, now - run.started_at)}
                                for run in self.active.values()],
                    "eta_s": median(durations) * remaining / self.concurrency
                    if active and remaining and len(durations) >= 3 else None,
                    "report_version": self.version}

    def report(self) -> dict:
        with self.lock:
            version = self.version
            if self._report is not None and self._report[0] == version:
                return self._report[1]
            latest = list(self.rows.values())
        valid, _ = split_infra(latest)
        by_group: dict[str, dict[str, list[RunResult]]] = defaultdict(lambda: defaultdict(list))
        by_type: dict[str, dict[str, list[RunResult]]] = defaultdict(lambda: defaultdict(list))
        for row in valid:
            by_group[row.group][row.task_id].append(row)
            by_type[self.types[row.task_id]][row.group].append(row)
        pairs = [{**asdict(pair), "verdict": pair.verdict(DEFAULT_EPSILON),
                  "seconds_multiple": _multiple(by_group, pair.second, "seconds"),
                  "tokens_multiple": _multiple(by_group, pair.second, "tokens")}
                 for pair in paired_comparisons(self.tasks, valid, scopes=("Overall",))
                 if pair.first == "C"]
        failed = []
        for row in latest:
            status, reason = outcome(row, self.types[row.task_id])
            if status in {"fail", "infra"}:
                failed.append({"task_id": row.task_id, "group": row.group, "status": status, "reason": reason,
                               "rep": int(row.run_id.rsplit("-r", 1)[1])})
        report = {"groups": {group: _rate([row for runs in by_group[group].values() for row in runs])
                             for group in self.groups},
                  "pairs": pairs, "by_type": {kind: {group: _rate(by_type[kind][group]) for group in self.groups}
                                             for kind in sorted(set(self.types.values()))},
                  "failures": failed, "small_sample": len({row.task_id for row in valid if row.success is not None})
                  < MIN_PAIRS or any(pair["pairs"] < MIN_PAIRS for pair in pairs)}
        with self.lock:
            if self.version == version:
                self._report = (version, report)
        return report


VERDICTS = {
    "insufficient pairs": "题数太少，不下结论", "uninformative": "同为零分或满分，无法判断",
    "non-inferior": "在本批题上没有明显落后", "inferior": "在本批题上表现较差", "inconclusive": "差距尚不确定",
}


def markdown(title: str, report: dict, glossary: dict, *, partial: bool) -> str:
    def label(section: str, code: str) -> str:
        return glossary[section][code]["name"]

    def rate(score: dict) -> str:
        return "—" if score["rate"] is None else f'{score["rate"]:.1%}（{score["passed"]}/{score["scored"]}）'

    def times(value: float | None) -> str:
        return "—" if value is None else f"{value:.2f} 倍"

    def cell(value: str) -> str:
        return escape(value).replace("|", "\\|").replace("\n", " ")

    groups = {group: label("groups", group) for group in report["groups"]}
    lines = ["# 批量任务报告", "", cell(title), ""]
    if partial:
        lines += ["此报告包含截至目前已记录的结果。", ""]
    if report["small_sample"]:
        lines += ["**题数太少，不下结论。**", ""]
    lines += ["运行服务故障不计入成功率。", "", "| 对照组 | 成功率 |", "| --- | ---: |"]
    for group, score in report["groups"].items():
        lines.append(f"| {groups[group]} | {rate(score)} |")
    if report["pairs"]:
        lines += ["", "## 同题比较", "",
                  "耗时和用量以相同题目的平均值比较，数值是 ASES 相对各做法的倍数。",
                  "", "| 对照组 | 同题数 | 差（百分点） | 95% 区间 | p 值 | 耗时 | token 用量 | 判断 |",
                  "| --- | ---: | ---: | --- | ---: | ---: | ---: | --- |"]
        for pair in report["pairs"]:
            lo, hi = pair["interval"]
            lines.append(f'| {groups[pair["second"]]} | {pair["pairs"]} | {100*pair["delta"]:+.1f} | '
                         f'[{100*lo:+.1f}, {100*hi:+.1f}] | {pair["sign_p"]:.2f} | '
                         f'{times(pair["seconds_multiple"])} | {times(pair["tokens_multiple"])} | '
                         f'{VERDICTS[pair["verdict"]]} |')
    lines += ["", "## 按题型查看", "", "| 题型 | " + " | ".join(groups.values()) + " |",
              "| --- | " + " | ".join("---:" for _ in groups) + " |"]
    for kind, scores in report["by_type"].items():
        lines.append(f'| {label("task_types", kind)} | ' + " | ".join(rate(scores[group]) for group in groups) + " |")
    if report["failures"]:
        lines += ["", "## 未通过的记录", "", "| 题目 | 对照组 | 第几遍 | 原因 |", "| --- | --- | ---: | --- |"]
        for row in report["failures"]:
            lines.append(f'| {cell(row["task_id"])} | {groups[row["group"]]} | {row["rep"] + 1} | {row["reason"]} |')
    return "\n".join(lines) + "\n"
