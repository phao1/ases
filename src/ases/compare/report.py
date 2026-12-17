"""Shared live and finished comparison views and the downloadable report."""

import re
from collections import Counter
from collections.abc import Sequence

from ases.bench.report import REVIEW_STATS, review_cells
from ases.bench.schema import RunResult
from ases.call_chart import MAX_CALLS, call_series, chart_svg, sample_calls
from ases.ledger import summarize

OUTCOME_LABELS = {
    "pass": "通过", "fail": "未通过", "ungraded": "未评分", "infra": "失败", "error": "失败",
    "queued": "排队中", "running": "运行中", "completed": "已完成", "failed": "失败",
    "cancelling": "正在取消", "cancelled": "已取消", "budget_exhausted": "预算熔断",
}
CALL_LABELS = {"delivered": "成功交付", "rejected": "超窗拒绝", "unmetered": "未计量", "error": "请求错误"}


def trace_view(trace: Sequence[dict]) -> list[dict]:
    steps = []
    for index, item in enumerate(trace, 1):
        detail = item.get("detail", item.get("code"))
        if detail is None:
            args = item.get("args") or {}
            detail = " · ".join(str(value) for key, value in args.items() if key not in {"old", "new", "content"})
            if "value" in item:
                detail = str(item["value"])
        steps.append({"step": index, "action": item["action"], "detail": detail[:300]})
    return steps


def group_view(group: str, state: str, window: int, entries: list[dict], *,
               row: RunResult | None = None, trace: Sequence[dict] = (), seconds: float = 0.0) -> dict:
    summary = summarize(entries)
    series = call_series(entries)
    delivered = [used for _, used, state in series if state in {"delivered", "unmetered"} and used is not None]
    maximum = max(delivered, default=None)
    compliant = None
    if maximum is not None:
        compliant = False if maximum > window else True if not summary["unmetered"] else None
    meta = row.meta if row else {}
    steps = trace_view(meta.get("trace", trace))
    view = {
        "group": group, "state": state, "status": state, "window": window,
        "calls": summary["n_calls"], "call_count": len(series), "usd": summary["cost_usd"],
        "unmetered": summary["unmetered"], "rejected_calls": summary["rejected"],
        "seconds": row.secs if row else seconds,
        "max_delivered": maximum, "window_compliant": compliant,
        "series": series, "trace": steps, "trace_count": len(steps), "map_tokens": meta.get("map_tokens"),
    }
    if estimated := summary.get("usage_estimated"):
        view["estimated_usage_calls"] = estimated
    if row is not None:
        if state in {"completed", "failed"}:
            view["status"] = ("infra" if row.error.startswith("infra:") else "error" if row.error else
                              "ungraded" if row.success is None else "pass" if row.success else "fail")
        view.update(success=row.success, answer=row.answer_text, error=row.error,
                    test=meta.get("test"), files_changed=meta.get("files_changed", []),
                    diff=meta.get("diff", ""), diff_stat=meta.get("diff_stat", ""),
                    diff_truncated=meta.get("diff_truncated", False), skipped_files=meta.get("skipped_files", []),
                    call_series=entries)
        if "outside_access" in meta:
            view["outside_access"] = meta["outside_access"]
        view.update({key: meta[key] for key in REVIEW_STATS if key in meta})
        if "source_metrics" in meta:
            view["source_metrics"] = meta["source_metrics"]
    return view


def add_charts(groups: list[dict], small: int, big: int, *, max_calls: int = MAX_CALLS) -> list[dict]:
    ceiling = max(small, big, *(max((used or 0 for _, used, _ in run["series"]), default=0) for run in groups))
    for run in groups:
        series = sample_calls(run["series"], max_calls)
        run["series"] = series
        run["chart"] = chart_svg(run["group"], run["window"], run["call_count"], series, ceiling, small) if series else None
    return groups


def comparison_report(job: dict, rows: dict[str, RunResult], status: str) -> dict:
    spec = job["spec"]
    views = add_charts([
        group_view(group, state["status"], state["window"], rows[group].meta["call_series"], row=rows[group])
        for group, state in job["groups"].items()
    ], spec["small_window"], spec["big_window"])
    by_group = {run["group"]: run for run in views}
    c, b = by_group["C"], by_group.get("B")

    def ratio(metric: str) -> float | None:
        if b and c["state"] == b["state"] == "completed" and b[metric] > 0:
            return c[metric] / b[metric]
        return None

    return {"id": job["id"], "status": status, "spec": spec, "repo": job.get("repo"),
            "baseline": job.get("baseline"), "error": job.get("error", ""), "groups": views,
            "cost_usd": sum(run["usd"] for run in views),
            "outside_access_runs": sum(bool(run.get("outside_access")) for run in views),
            "ratios": {"cost_c_over_b": ratio("usd"), "seconds_c_over_b": ratio("seconds")},
            "takeaway": comparison_takeaway(views, has_tests=bool(spec["test_command"])),
            "c_trace": {"map_tokens": c["map_tokens"], "steps": c["trace"],
                        "actions": dict(Counter(step["action"] for step in c["trace"]))}}


def outcome(run: dict) -> str:
    return OUTCOME_LABELS[run["status"]]


def window_status(run: dict) -> str:
    if run["window_compliant"] is False:
        return "超窗"
    if run.get("estimated_usage_calls"):
        return "含令牌估算，计量不完整"
    if run["unmetered"]:
        return "计量不完整"
    return "窗口内" if run["window_compliant"] else "无已计量交付"


def _tokens(value: int, *, peak: bool = False, ceiling: int | None = None) -> str:
    for scale, unit in ((1_000_000, "M"), (1_000, "K")):
        if value >= scale and (peak or value % scale == 0):
            displayed = f"{value / scale:.1f}" if peak else str(value // scale)
            if ceiling is not None and float(displayed) * scale > ceiling:
                break
            return displayed + unit
    return f"{value:,}"


def _usage(run: dict) -> str:
    group, calls, maximum = run["group"], run["calls"], run["max_delivered"]
    if not calls:
        return f"{group} 未发起调用"
    action = "作答" if run["answer"] else ""
    compliant = run["window_compliant"] is True
    if calls == 1 and group == "B0" and compliant:
        return f"{group} 用 1 次 {_tokens(maximum, peak=True)} 调用{action}"
    if compliant:
        window = run["window"]
        size = "大窗" if group in {"B", "B0"} else "小窗"
        check = f"单次最多 {_tokens(maximum, peak=True, ceiling=window)} ≤ {_tokens(window)} {size}"
    else:
        check = window_status(run)
        if maximum is not None:
            check = f"单次最多 {_tokens(maximum, peak=True)}，{check}"
    return f"{group} 用 {calls} 次调用（{check}）{action}"


def comparison_takeaway(groups: Sequence[dict], *, has_tests: bool) -> str:
    def result(run: dict) -> str:
        if has_tests and (test := run.get("test")):
            label = "通过测试" if test["success"] else "未通过测试"
            return f"{label}（{outcome(run)}）" if run["status"] not in {"pass", "fail"} else label
        return outcome(run)

    if all(run["status"] == "ungraded" for run in groups):
        outcomes = "均未评分" if len(groups) > 1 else "未评分"
    else:
        outcomes = "；".join(f"{run['group']} {result(run)}" for run in groups)
    return "；".join([*map(_usage, groups), outcomes]) + "。"


def _block(text: str, language: str = "text") -> str:
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
    return f"{fence}{language}\n{text.rstrip()}\n{fence}"


def _test_text(test: dict) -> str:
    if test["timed_out"]:
        return "测试超时。"
    return f"测试退出码 {test['exit_code']}。" if test["exit_code"] is not None else "无测试退出码。"


def markdown(report: dict) -> str:
    spec = report["spec"]
    mode = {"qa": "代码问答", "edit": "需求开发"}[spec["mode"]]
    lines = ["# 仓库任务对比", "", report["takeaway"], "",
             f"任务 `{report['id']}` · {OUTCOME_LABELS[report['status']]} · {mode}", ""]
    if report["repo"]:
        lines.extend([f"原始快照 SHA-256 `{report['repo']['tree_sha256']}`", ""])
    if report["error"]:
        lines.extend([_block(report["error"]), ""])
    lines.extend(["## 任务描述", "", _block(spec["prompt"]), "", "## 对比结果", "",
                  "| 组别 | 结果 | 调用次数 | 费用（USD） | 耗时（秒） | 最大交付令牌数 / 窗口 | 未计量调用 | 窗口检查 |",
                  "|---|---|---:|---:|---:|---:|---:|---|"])
    for run in report["groups"]:
        peak = f"{run['max_delivered']:,}" if run["max_delivered"] is not None else "—"
        lines.append(f"| {run['group']} | {outcome(run)} | {run['calls']} | {run['usd']:.6f} | "
                     f"{run['seconds']:.2f} | {peak} / {run['window']:,} | {run['unmetered']} | {window_status(run)} |")
    lines.extend(["", f"总费用 {report['cost_usd']:.6f} USD，预算上限 {spec['budget_usd']:.6f} USD。", ""])
    if any("outside_access" in run for run in report["groups"]):
        lines.extend([f"尝试访问工作区外评测文件的本地 A/B 组运行数为 {report['outside_access_runs']}。", ""])
    if any(entry.get("cost_estimated") for run in report["groups"] for entry in run["call_series"]):
        lines.extend(["未计量的回复按预留费用上限计费。", ""])
    for label, value in zip(("费用 C/B", "耗时 C/B"), report["ratios"].values(), strict=True):
        if value is not None:
            lines.append(f"- {label} = {value:.3f}×")
    if test := report["baseline"]:
        lines.extend(["", "## 原始仓库基线测试", "", _test_text(test), "", _block(test["output"])])
    if trace := report["c_trace"]["steps"]:
        lines.extend(["", "## C 的步骤轨迹", ""])
        if report["c_trace"]["map_tokens"] is not None:
            lines.extend([f"仓库地图估算 {report['c_trace']['map_tokens']:,} 个令牌。", ""])
        lines.extend(f"{step['step']}. {step['action']} {' '.join(step['detail'].splitlines())}".rstrip() for step in trace)
    for run in report["groups"]:
        lines.extend(["", f"## {run['group']}", "", "### 最终答复", "", _block(run["answer"] or "—")])
        if REVIEW_STATS.keys() & run.keys():
            lines.extend(["", "| 冲突（发现 / 已裁决 / 未决） | 核验（检查 / 保留 / 移除 / 未核验） |",
                          "| --- | --- |", "| " + " | ".join(review_cells(run)) + " |"])
        if run["error"]:
            lines.extend(["", _block(run["error"])])
        if test := run["test"]:
            lines.extend(["", "### 测试结果", "", _test_text(test), "", _block(test["output"])])
        if run["diff_stat"]:
            lines.extend(["", "### 文件改动", "", _block(run["diff_stat"]), "", _block(run["diff"], "diff")])
            if run["diff_truncated"]:
                lines.extend(["", "差异已截断至 200 KB。"])
        if run["skipped_files"]:
            heading = "### REPL 未载入的文件" if run["group"] == "R" else "### 未纳入整仓提示的文件"
            lines.extend(["", heading, "", _block("\n".join(run["skipped_files"]))])
        if run["series"]:
            lines.extend(["", "### 逐调用令牌用量", "",
                          "| 调用序号 | 输入 | 输出 | 缓存命中输入 | 状态 |", "|---:|---:|---:|---:|---|"])
            for ordinal, used, state in run["series"]:
                entry = run["call_series"][ordinal - 1]
                usage = [str(entry.get(field, 0)) if used is not None else "—"
                         for field in ("prompt_tokens", "completion_tokens", "cache_hit")]
                label = CALL_LABELS[state] + "（令牌估算）" if entry.get("usage_estimated") else CALL_LABELS[state]
                lines.append(f"| {ordinal} | {' | '.join(usage)} | {label} |")
            if len(run["series"]) < run["call_count"]:
                lines.extend(["", "完整调用记录见 `report.json`。"])
    return "\n".join(lines) + "\n"
