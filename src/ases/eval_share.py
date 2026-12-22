"""Portable diagnostics. Rebuild from typed measurements, never from report prose or raw logs."""

import hashlib
import json
import math
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from ases import eval_advice, eval_diagnosis, eval_handoff, eval_iteration, eval_performance, eval_review, eval_trace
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


def source(review: dict) -> tuple[str, str]:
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
            # Revalidate even persisted decisions. Never export the completion.
            match = next((a for a in panel.get("actions", []) if model and a.get("id") == item["id"]
                          and a.get("index") == raw.get("index") and a.get("hypothesis")), {})
            rank = match.get("review_rank")
            if type(rank) is int and 1 <= rank <= 4:
                item["review_rank"] = rank
            actions.append({**item, "model_selected": bool(match), **eval_review.selection(match)})
    return sorted(actions, key=lambda a: (a["priority"], not a["model_selected"], a.get("review_rank", 5)))


def _detail(raw: dict, row: dict) -> None:
    """Keep event positions, never event text, arguments or model-supplied source locations."""
    patch = raw.get("patch_status")
    row["patch"] = eval_diagnosis._PATCH_LABELS.get(patch, "待核实") if isinstance(patch, str) else "待核实"
    issue = raw.get("issue")
    row["problem"] = ""
    if isinstance(issue, str) and issue in eval_diagnosis._RULES and (row["failed"] or row["passed"] is False):
        title, _, check = eval_diagnosis._RULES[issue]
        row["problem"] = f"{title}。{check}"
    marks = raw.get("milestones") or {}
    row["events"] = [f"{label} {value}" for key, label in (
        ("edit", "修改"), ("test", "测试命令"), ("commit", "提交命令"))
        if type(value := marks.get(key)) is int and 0 < value <= 10**9]
    row["tail"] = [name if isinstance(name, str) and name in eval_diagnosis._TOOL_NAMES else "其他工具"
                   for name in (raw.get("tail") or [])[-10:]]
    row["tail_repeats"] = _number(raw.get("tail_repeats"))
    row["recording"] = ""
    record = (raw.get("sources") or {}).get("recording") or {}
    if record:
        numbers = [_number(record.get(k)) for k in ("rows", "metered", "reasoning_only")]
        if all(type(n) is int for n in numbers):
            row["recording"] = (f"独立实录 {numbers[0]} 条，其中带计量 {numbers[1]} 条，"
                                f"识别出纯推理截断 {numbers[2]} 条。实录可能混合多个角色，不与终态计数相加。")
        for key, label in (("edit", "编辑"), ("test", "测试"), ("commit", "提交")):
            mark = (record.get("proposals") or {}).get(key) or {}
            pos, later = _number(mark.get("position")), _number(mark.get("later_requests"))
            if pos and later is not None:
                row["recording"] += f"最后提出{label}在实录第 {pos} 条，之后还有 {later} 条请求。"
        if record.get("proposals"):
            row["recording"] += "模型提出操作不证明实际执行。"


def single_rows(review: dict) -> list[dict]:
    panel, = review["performance"]["panels"]
    return [_row(raw, i) for i, raw in enumerate(panel["rows"])]


def brief(review: dict) -> bytes:
    """Render the evidence for each task separately without copying free text from the job."""
    origin, label = source(review)
    panels = review["performance"]["panels"]
    available = _number(review["performance"].get("available"))
    lines = [f"ASES 系统优化诊断 · {label}", f"已展开 {len(panels)}/{eval_advice.fmt(available)} 个题目与轮次组合。"
             "缺失值记为 —，不按零计算。单题结果只用于定位问题。"]
    for n, panel in enumerate(panels, 1):
        rows = [_row(raw, i) for i, raw in enumerate(panel["rows"])]
        if not rows or any(r["native"] is None for r in rows):
            raise ValueError("unknown arm role")
        for raw, row in zip(panel["rows"], rows, strict=True):
            _detail(raw, row)
        ordered = sorted(rows, key=lambda r: r["native"])
        verified = all(r["verified"] and r["has_trace"] and not r["failed"] and r["exit"] == 0
                       and not r["simulated"] and r["unmetered"] == r["rejected"] == 0 for r in ordered)
        ratios, notes = eval_performance._compare(ordered) if verified else ({}, [])
        actions = _candidates(panel, rows, ratios, origin == "model")
        if len(panels) > 1:
            lines.extend(["", f"样本 {n}"])
        lines.extend(eval_handoff.panel_lines(ordered, ratios, notes, actions))
    lines.extend(["", "【下一轮如何验证】", "先用仓库现有测试复现首要问题，再选一项单变量改动。固定题目、模型、窗口、工具、"
                  "预算和未涉及的专家设置。比较改动前后的 ASES，保留 OpenCode 对照。",
                  "分别核对 f2p、p2p、正常交卷、窗口计量、程序时间与非缓存 Token。若质量下降、出现超窗或计量缺失，"
                  "暂停采用该方案。收益需在独立诊断题上复核。"])
    return "\n".join(lines).encode("utf-8")


def optimization_report(review: dict) -> dict:
    text = brief(review)
    return {"id": hashlib.sha256(text).hexdigest()[:16], "text": text.decode("utf-8")}


def archive(review: dict) -> bytes:
    """No platform I/O. No raw strings from the job, prompts, paths or model completions."""
    origin, label = source(review)
    data = {"schema": 1, "source": origin, "cases": []}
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
                   for item in _candidates(panel, rows, ratios, origin == "model")]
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
