"""Portable diagnostics. Rebuild from typed measurements, never from report prose or raw logs."""

import json
import math
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from ases import eval_advice, eval_iteration, eval_performance, eval_trace
from ases.core.edit_recovery import TEST_RESULTS

_NUMBERS = (*eval_performance._COUNTERS, "platform_s", "program_s", "api_s", "platform_tokens",
            "total", "incoming", "output", "read", "write", "fresh", "uncached", "hit", "requests",
            "mean", "tools", "errors", "opening_s", "reasoning_s", "cutoff_time_share",
            "cutoff_output_share", "opening_share", "opening_time_share", "retrieval_share")
_FLAGS = ("native", "simulated", "passed", "failed", "exhausted", "graded_after_stop", "has_trace",
          "verified", "grades_conflict", "verdict_conflict")


def _number(value):
    return value if type(value) in (int, float) and 0 <= value <= 10**15 and math.isfinite(value) else None


def _row(raw: dict, index: int) -> dict:
    row = {key: _number(raw.get(key)) for key in _NUMBERS}
    row.update({k: raw[k] if type(raw.get(k)) is bool else None for k in _FLAGS})
    row["index"] = index
    code = raw.get("exit")
    row["exit"] = code if type(code) is int and -255 <= code <= 255 else None
    calls = raw.get("calls") or {}
    row["calls"] = {k: _number(calls.get(k)) for k in eval_performance._ROLES}
    row["reasoning_samples"] = eval_trace.cutoff_samples(raw.get("reasoning_samples"))
    if isinstance(status := raw.get("last_test_result"), str) and status in TEST_RESULTS:
        row["last_test_result"] = status
    row["scores"] = {}
    for group in ("f2p", "p2p"):
        pair = (raw.get("scores") or {}).get(group)
        if (isinstance(pair, (list, tuple)) and len(pair) == 2 and all(type(n) is int for n in pair)
                and 0 <= pair[0] <= pair[1] <= 10**9):
            row["scores"][group] = list(pair)
    return row


def _summary(row: dict) -> list[str]:
    fmt = eval_advice.fmt
    who = "OpenCode" if row["native"] else "ASES"
    scores = "，".join(f"{k} {v[0]}/{v[1]}" for k, v in row["scores"].items())
    lines = [f"### 方案 {row['index'] + 1} · {who} · 窗口 {fmt(row['window'])}", "",
             f"- 平台判题{eval_performance.grade(row['passed'])}，退出码 {fmt(row['exit'])}。{scores}",
             f"- 程序 {fmt(row['program_s'])} 秒，平台 {fmt(row['platform_s'])} 秒，"
             f"模型 API 累计 {fmt(row['api_s'])} 秒。并发时间不能相加。",
             f"- 含缓存 {fmt(row['total'])} Token，非缓存 {fmt(row['uncached'])} Token，"
             f"模型请求 {fmt(row['requests'])} 次，工具调用 {fmt(row['tools'])} 次。"]
    if row["simulated"]:
        lines.append("- 模拟运行，仅用于流程检查。")
    if row["grades_conflict"] or row["verdict_conflict"]:
        lines.append("- 判题来源冲突，先核对原始成绩，暂停比较。")
    elif row["failed"]:
        reason = "步数耗尽" if row["exhausted"] else "程序异常结束"
        lines.append(f"- {reason}。核对最后一次有效修改、测试与交卷，单独统计程序是否完成和平台是否判分。")
    elif row["passed"] is False:
        lines.append("- 核对失败用例类别及最后一次验证。仅凭失败数量无法定位代码原因。")
    if not row["native"]:
        lines.extend("- " + line for line in eval_iteration.progress_facts(row))
        if finish := eval_iteration.finish_fact(row):
            lines.append("- " + finish)
    return [*lines, ""]


def _source(review: dict) -> tuple[str, str]:
    if review.get("source") == "inferhub":
        return "model", "端侧模型已参与分析"
    if review.get("model_error"):
        return "fallback", "端侧模型分析失败，使用本机规则"
    return "rules", "本机规则分析"


def _candidates(panel: dict, rows: list[dict], ratios: dict, model: bool) -> list[dict]:
    actions = []
    for raw, row in zip(panel["rows"], rows, strict=True):
        if row["native"] is not False:
            continue
        for item in eval_advice.advise(row, ratios):
            # Only the selection bit comes from the model. Locations and advice are local constants.
            selected = model and any(a.get("id") == item["id"] and a.get("index") == raw.get("index")
                                     and bool(a.get("hypothesis")) for a in panel.get("actions", []))
            actions.append({**item, "model_selected": selected})
    return sorted(actions, key=lambda a: (a["priority"], not a["model_selected"]))


def brief(review: dict) -> bytes:
    """One short, pasteable comparison. Never interpolate report prose or task-specific filenames."""
    panel, = review["performance"]["panels"]
    rows = [_row(raw, i) for i, raw in enumerate(panel["rows"])]
    if not 1 <= len(rows) <= 2 or any(r["native"] is None for r in rows):
        raise ValueError("expected a single task with known roles")
    rows_by_role = sorted(rows, key=lambda r: r["native"])
    source, label = _source(review)
    lines = [f"单题联调 · {label} · 缺失值记为 —"]
    fmt = eval_advice.fmt
    for row in rows_by_role:
        name = "OpenCode" if row["native"] else "ASES"
        scores = "，".join(f"{k} {v[0]}/{v[1]}" for k, v in row["scores"].items())
        verdict = eval_performance.grade(row["passed"])
        if row["verdict_conflict"] or row["grades_conflict"]:
            verdict = "记录冲突，待复核"
        if row["simulated"]:
            name += "（模拟）"
        if row["exhausted"]:
            verdict += "，步数耗尽"
        elif row["failed"]:
            verdict += "，执行异常"
        lines.append(f"{name} · 窗口 {fmt(row['window'])} · 判题{verdict} · 退出码 {fmt(row['exit'])}"
                     + (f" · {scores}" if scores else ""))
        seconds = row["program_s"] if row["program_s"] is not None else "—"
        lines.append(f"程序 {seconds} 秒，含缓存 {fmt(row['total'])} Token，非缓存 {fmt(row['uncached'])} Token，"
                     f"请求 {fmt(row['requests'])} 次。")
    ratios, _ = eval_performance._compare(rows_by_role)
    if (ratios.get("uncached") is not None and ratios.get("program_s") is not None
            and all(r["verified"] and not r["failed"] and not r["simulated"] for r in rows)):
        lines.append(f"ASES 相对 OpenCode · 程序耗时 {fmt(ratios['program_s'], '×')}，"
                     f"非缓存 Token {fmt(ratios['uncached'], '×')}。")
    actions = _candidates(panel, rows, ratios, source == "model")
    if any(r["verdict_conflict"] or r["grades_conflict"] for r in rows):
        lines.append("先核对判题记录，暂不比较。")
    elif actions:
        item = actions[0]
        location = item["code"].removeprefix("src/ases/").replace("core/", "")
        lines.extend(["", f"优先复核 · {item['tech']}", item["observed"], f"检查位置 · {location}",
                      f"建议试验 · {item['change']}", f"复测 · {item['verify']}。"])
    else:
        lines.append("暂无足够证据指定优化项。")
    text = b""
    for line in lines:
        addition = (line + "\n").encode("utf-8")
        if len(text) + len(addition) > 2048:
            break
        text += addition
    return text


def archive(review: dict) -> bytes:
    """No platform I/O. No raw strings from the job, prompts, paths or model completions."""
    source, label = _source(review)
    data = {"schema": 1, "source": source, "cases": []}
    report = ["# 执行诊断与优化建议", "", label + "。分享包只保留可核对的指标和固定类别。",
              "题目与轮次按本包顺序编号。缺失值显示为 —。单题结果不能作为总体能力结论。", ""]
    plan = ["# 优化迭代单", "", "依据实测指标生成候选方案。端侧模型匹配的候选单独标记，"
            "自由文本仅保留在本机。先核实主因，每次只改一个因素。", ""]
    aliases, rounds = {}, {}
    for panel in review["performance"]["panels"]:
        task = aliases.setdefault(panel.get("task"), len(aliases) + 1)
        rounds[task] = rounds.get(task, 0) + 1
        alias = f"T{task} / R{rounds[task]}"
        rows = [_row(raw, i) for i, raw in enumerate(panel["rows"])]
        ratios, notes = eval_performance._compare(rows)
        report.extend([f"## {alias}", "", *notes, ""])
        for row in rows:
            report.extend(_summary(row))
        fields = ("id", "index", "priority", "axis", "tech", "title", "observed", "change", "verify", "risk",
                  "model_selected")
        actions = [{key: item[key] for key in fields}
                   for item in _candidates(panel, rows, ratios, source == "model")]
        data["cases"].append({"case": alias, "rows": rows, "ratios": ratios, "actions": actions})
        plan.extend([f"## {alias}", ""])
        if not actions:
            plan.extend(["当前证据不足以指定专项优化。先复核退出、测试与判题结果，补齐缺失的计量。", ""])
        for item in actions:
            mark = " · 端侧模型匹配" if item["model_selected"] else ""
            plan.extend([f"### {item['priority']} · 方案 {item['index'] + 1} · {item['axis']} · {item['title']}{mark}", "",
                         f"- 关键技术　{item['tech']}", f"- 观测　{item['observed']}", f"- 试验　{item['change']}",
                         f"- 验证　{item['verify']}。", f"- 风险　{item['risk']}。", ""])
    plan.extend(["## 复测与回退", "", "固定模型、题目、工具、窗口与预算，对比改动前后的正常交卷率、"
                 "f2p、p2p、非缓存 Token 和程序时间。先在独立开发题复现。质量下降或计量不完整时回退并复查。"])
    target = BytesIO()
    with ZipFile(target, "w") as output:
        for name, body in (("report.md", "\n".join(report)), ("iteration.md", "\n".join(plan)),
                           ("metrics.json", json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False))):
            output.writestr(ZipInfo(name), body.encode("utf-8"), compress_type=ZIP_DEFLATED)
    return target.getvalue()
