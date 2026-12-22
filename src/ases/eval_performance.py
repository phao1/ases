"""Build attributable, same-task performance reviews from recorded Eval telemetry."""

from __future__ import annotations

from datetime import datetime, timezone

from ases import eval_experiments, eval_iteration, eval_review, eval_trace
from ases import eval_metrics as metrics
from ases import eval_observability as obs
from ases import eval_profile_inputs as inputs
from ases.core.edit_recovery import TURN_KINDS
from ases.eval_advice import advise, fmt
from ases.eval_platform import EvalPlatform

# Fixed vocabulary and counters only. Addresses, tool arguments and reasoning never enter the model prompt.
_COUNTERS = ("output_cutoffs", "reasoning_cutoffs", "reasoning_output_tokens", "reasoning_wait_ms",
             "extended_output", "resumed_after_cutoff", "focused_turns", "closing_turns", "step_closing_turns",
             "focus_after", "reasoning_relapses", "expansions", "unused_expansions", "expert_claims",
             "after_focus_turns", "after_focus_cutoffs", "archived_reads", "archive_references", "archive_rereads",
             "last_test_step", *(f"turns_{kind}" for kind in TURN_KINDS),
             "retained_claims", "stale_claims", "conflicting_claims",
             "step_limit", "last_change_step", "retrievals", "retrieval_hits", "repeat_retrievals",
             "last_passed_test_step", "verified_test_step", "early_finish_step", "done_step",
             "retrieval_tokens", "board_claims", "reviewed_claims", "regions", "splits", "opencode_steps",
             "opening_regions", "opening_calls", "opening_peak", "opening_replies", "opening_evidence",
             "opening_ms", "opening_tokens", "unmetered", "rejected", "window", "max_delivered_tokens")
_ROLES = ("main", "expert", "consult", "opencode")
_MAX_CASES = 12


def ratio(a, b) -> float | None:
    return a / b if a is not None and b and b > 0 else None


def grade(value: bool | None) -> str:
    return "通过" if value is True else "未通过" if value is False else "未核实"


def _measure(plan: dict, index: int, task: str, row: dict, attempt: dict, trace: dict, client: EvalPlatform | None) -> dict:
    cfg = plan["arms"][index]
    eid, aid = row.get("evaluation_id"), obs.attempt_id(attempt)
    a = trace.get("ases") or {}
    calls = a.get("calls") or {}
    resources = metrics._resources(attempt, trace)
    normal, cached, written, output = (trace.get(k) for k in
                                       ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens"))
    incoming = trace.get("total_input_tokens")
    if incoming is None and normal is not None and cached is not None:
        incoming = normal + cached + (written or 0)
    total = incoming + output if incoming is not None and output is not None else None
    requests = sum(calls.values()) if calls and all(k in _ROLES and type(v) is int and v >= 0 for k, v in calls.items()) else None
    code = attempt.get("agent_exit")
    failed = metrics.execution_failed(attempt, trace)
    stop = trace.get("stop_code")
    ended = ("步数耗尽" if stop == "step_limit" else "收到终止信号" if trace.get("sigterm") else
             "执行异常" if failed else "正常退出" if code == 0 else "程序完成" if trace.get("failed") is False else "未核实")
    run = row.get("run", {}) if len(row["attempts"]) == 1 else {}
    platform = metrics._token_total(attempt) or (metrics._token_total(run) if run.get("task_count", 1) == 1 else None)
    elapsed = trace.get("duration_ms")
    seconds = elapsed / 1000 if elapsed is not None else trace.get("seconds")
    data = {k: a.get(k) for k in _COUNTERS}
    data["last_test_result"] = a.get("last_test_result")
    data["reasoning_samples"] = eval_trace.cutoff_samples(a.get("reasoning_samples"))
    data["progress"] = eval_iteration.progress_facts(data)
    readback = metrics.attempt_readback(row, aid)
    data["finish_event"] = readback.get("format", {}).get("last_finish_event")
    uses = trace.get("abilities") or {}
    data["abilities"] = [{"label": label, "enabled": k in (cfg.get("abilities") or []),
                          "observed": uses.get(k)} for k, (label, _) in eval_experiments._ORDER.items()]
    data.update(index=index, name=cfg.get("name", cfg["key"]), native=cfg.get("opencode") == "native",
                eid=eid, aid=aid, rep=row["rep"], simulated=bool(a.get("simulated")), passed=metrics.graded_result(attempt),
                failed=failed, exit=code if type(code) is int else None, health=ended, subtype=trace.get("subtype"),
                exhausted=stop == "step_limit", platform_s=resources["seconds"], program_s=seconds,
                api_s=trace["duration_api_ms"] / 1000 if trace.get("duration_api_ms") is not None else None,
                platform_tokens=platform, total=total, incoming=incoming, output=output, read=cached, write=written,
                fresh=normal, uncached=normal + output if None not in (normal, output, cached) else None,
                hit=ratio(cached, incoming), usd=resources["usd"], peak_share=ratio(a.get("max_delivered_tokens"), a.get("window")),
                requests=requests, mean=ratio(total, requests), tools=metrics.trace_tool_calls(trace), errors=trace.get("errors"),
                calls={k: calls.get(k) for k in _ROLES}, milestones=trace.get("milestones", {}),
                tail=trace.get("step_tail", []), tail_repeats=trace.get("step_repeats"), patch_status=trace.get("patch"),
                scout=a.get("opencode_status"), has_trace=bool(trace), scores={}, sources={},
                verified=metrics._window_ok(trace, cfg, plan.get("opencode_version", metrics.VERSION)))
    if data["reasoning_wait_ms"] is not None:
        data["reasoning_s"] = data["reasoning_wait_ms"] / 1000
    if data["opening_ms"] is not None:
        data["opening_s"] = data["opening_ms"] / 1000
    data["cutoff_time_share"] = ratio(data.get("reasoning_s"), seconds)
    data["cutoff_output_share"] = ratio(data["reasoning_output_tokens"], output)
    data["opening_share"] = ratio(data["opening_tokens"], total)
    data["opening_time_share"] = ratio(data.get("opening_s"), seconds)
    data["retrieval_share"] = ratio(data["retrieval_tokens"], total)
    data["grades_conflict"] = data["verdict_conflict"] = False
    if aid and eid:
        data["scores"] = inputs.scores(attempt, eid, aid, task=task)
        if client is not None and callable(getattr(type(client), "review_json", None)):
            sources = data["sources"] = inputs.enrich(client, eid, aid, task)
            if sources.get("resolved") is not None and data["passed"] is not None:
                data["verdict_conflict"] = sources["resolved"] != data["passed"]
            for field in ("scores", "test_scores"):
                for key, score in sources.get(field, {}).items():
                    if key in data["scores"] and score != data["scores"][key]:
                        data["grades_conflict"] = True
                    data["scores"][key] = score
            if data["grades_conflict"]:
                data["scores"] = {}
    return data


def _compare(rows: list[dict]) -> tuple[dict, list[str]]:
    if len(rows) != 2:
        return {}, []
    left, right = rows
    if left["native"] or not right["native"]:
        return {}, []
    for row in rows:
        if row["verdict_conflict"] or row["grades_conflict"]:
            return {}, ["判题记录的来源互相矛盾，先核对答题编号和 grade 产物。暂停计算倍数。"]
        if row["unmetered"] or row["rejected"]:
            return {}, ["存在窗口拒绝或未计量请求。先检查计量，暂不据此比较用量或归因性能差异。"]
        if row["passed"] is None or (row["failed"] and not row["graded_after_stop"]):
            return {}, ["存在未判分或中断的运行。保留单组观测，不计算耗时或用量倍数。"]
    if left["simulated"] != right["simulated"]:
        return {}, ["模拟记录与真实记录不能配对。"]
    ratios = {k: ratio(left.get(k), right.get(k)) for k in (
        "platform_s", "program_s", "api_s", "requests", "total", "uncached", "incoming", "output", "fresh",
        "read", "write", "platform_tokens", "mean", "tools", "max_delivered_tokens", "usd", "window")}
    notes = []
    for key, label in (("f2p", "新行为验收"), ("p2p", "回归")):
        a, b = left["scores"].get(key), right["scores"].get(key)
        if a and b and a[1] == b[1]:
            notes.append(f"{label} {key}　ASES {a[0]}/{a[1]}，OpenCode {b[0]}/{b[1]}。"
                         + (f"本题相差 {abs(a[0] - b[0])} 个通过用例。" if a[0] != b[0] else "两组通过数相同。"))
    if (ratios["program_s"] and ratios["platform_s"] and
            all(r["platform_s"] >= r["program_s"] for r in rows)):
        notes.append(f"平台耗时比 {fmt(ratios['platform_s'], '×')}，程序耗时比 {fmt(ratios['program_s'], '×')}。"
                     f"平台与程序的计时差分别为 {fmt(left['platform_s'] - left['program_s'], ' 秒')} 和 "
                     f"{fmt(right['platform_s'] - right['program_s'], ' 秒')}。缺少分段时间戳，不能归为排队或日志下载。")
    if ratios["mean"] and ratios["requests"] and ratios["total"]:
        factor = ("更多的请求" if ratios["requests"] > ratios["mean"] else "更高的单次用量")
        lead = f"本组总量增加主要来自{factor}。" if ratios["total"] > 1 else ""
        notes.append(f"总 Token 为对照的 {fmt(ratios['total'], '×')}。请求数为 {fmt(ratios['requests'], '×')}，"
                     f"平均每次用量为 {fmt(ratios['mean'], '×')}，两者相乘得到总量比。{lead}平均每次用量包含输出。")
    if (left["errors"], left["rejected"], left["unmetered"]) == (0, 0, 0) and left["tools"]:
        notes.append(f"ASES 记录 {left['tools']} 次工具调用，未记录工具错误、窗口拒绝或未计量调用。"
                     "现有证据不支持把耗时归因于这些重试。")
    if left["opening_time_share"] and left.get("cutoff_time_share") and left["opening_time_share"] < left["cutoff_time_share"]:
        notes.append(f"开局并行阶段占程序用时 {fmt(left['opening_time_share'], '%')}，"
                     f"纯推理截断等待占 {fmt(left['cutoff_time_share'], '%')}。优先排查主控的输出预算。")
    if None not in (left["hit"], right["hit"]):
        notes.append(f"输入缓存命中率相差 {(left['hit'] - right['hit']) * 100:+.2f} 个百分点。"
                     f"不含缓存总量比 {fmt(ratios['uncached'], '×')}，输出比 {fmt(ratios['output'], '×')}。")
    if ratios["max_delivered_tokens"] and ratios["window"] and ratios["window"] < 1 and ratios["max_delivered_tokens"] > 1:
        notes.append(f"ASES 窗口为对照组的 {fmt(ratios['window'], '%')}，单次峰值却高 "
                     f"{fmt(ratios['max_delivered_tokens'] - 1, '%')}。单次上限不限制跨轮累计用量。")
    lost = left["reasoning_output_tokens"]
    if lost and left["output"] and lost <= left["output"]:
        for k in ("total", "uncached"):
            if ratios[k]:
                ratios["minus_" + k] = ratio(left[k] - lost, right[k])
        if "minus_total" in ratios:
            notes.append(f"只扣除已记录的纯推理截断输出，保留所有输入和其他调用，含缓存比值为 "
                         f"{fmt(ratios['minus_total'], '×')}，不含缓存为 {fmt(ratios.get('minus_uncached'), '×')}。"
                         "这是静态演算，无法预测恢复动作、后续轮数或实际节省。")
    if all(r["verified"] and not r["failed"] and not r["simulated"] and r["exit"] == 0
           and r["unmetered"] == r["rejected"] == 0 for r in rows):
        notes.extend(_diff(left, right))
    return ratios, notes


def _diff(a: dict, b: dict) -> list[str]:
    rows = (a, b)
    lines = []
    if all(r["program_s"] and r["program_s"] > 0 for r in rows) and a["program_s"] > b["program_s"]:
        gap = a["program_s"] - b["program_s"]
        wait = a.get("reasoning_s")
        if wait is not None and 0 < wait <= a["program_s"]:
            lines.append(f"ASES 程序多用 {fmt(gap)} 秒。仅做静态扣减，若其余步骤耗时不变，去掉全部纯推理截断等待后"
                         f"仍需 {fmt(a['program_s'] - wait)} 秒，为对照的 {fmt((a['program_s'] - wait) / b['program_s'], '×')}。"
                         "据此检查剩余开销，不能承诺节省这些时间。")
    if all(r["uncached"] and None not in (r["fresh"], r["output"]) and
           r["uncached"] == r["fresh"] + r["output"] for r in rows):
        delta = a["uncached"] - b["uncached"]
        lines.append(f"非缓存 Token 差额（ASES 减 OpenCode）为 {delta:+,}，普通输入贡献 {a['fresh'] - b['fresh']:+,}，"
                     f"输出贡献 {a['output'] - b['output']:+,}。")
    return lines


def build(plan: dict, arms: list[dict], traces: dict, evidence: list[dict], client: EvalPlatform | None) -> dict:
    """One panel per task/repeat. Never join unrelated attempts or pool unpaired data."""
    matched = [metrics.matching_attempts(plan, arm) for arm in arms]
    observations = [metrics._observations(plan, i, arm, traces.get(arm["id"], {})) for i, arm in enumerate(arms)]
    selected = {(case["task"], case["rep"]) for case in evidence}
    keys = sorted({key for group in matched for key in group}, key=lambda k: (k not in selected, k))
    panels = []
    for task, rep in keys[:_MAX_CASES]:
        rows = []
        for i, group in enumerate(matched):
            if (task, rep) not in group:
                continue
            row, attempt = group[task, rep]
            if plan.get("batch") and not row.get("check", {}).get("verified"):
                continue
            aid = obs.attempt_id(attempt)
            trace = traces.get(arms[i]["id"], {}).get((row["rep"], aid), {})
            extra = client if plan.get("key") in ("smoke", "quick") else None
            data = _measure(plan, i, task, row, attempt, trace, extra)
            data["graded_after_stop"] = observations[i].get((task, rep), {}).get("graded_after_stop", False)
            rows.append(data)
        if not rows:
            continue
        ratios, notes = _compare(rows)
        actions = [a for row in rows if not row["native"] for a in advise(row, ratios)]
        actions.sort(key=lambda x: x["priority"])
        for row in rows:
            source = next((e for e in evidence if e["arm"] == row["index"] and e["task"] == task and
                           e["rep"] == rep and e["attempt_id"] == row["aid"]), None)
            if source is not None:
                row["evidence"] = source["id"]
                if "issue" in source:
                    row["issue"] = source["issue"]
                facts = source["facts"]
                if not row["native"]:
                    facts.extend(notes)
                    if saving := eval_review.savings(row):
                        facts.append(saving)
                facts.append(f"普通输入 {fmt(row['fresh'])}，缓存读 {fmt(row['read'])}，缓存写 {fmt(row['write'])}，"
                             f"非缓存输入加输出 {fmt(row['uncached'])} Token。"
                             + ("执行窗口已核实。" if row["verified"] else "执行窗口待核实。"))
                if row["verdict_conflict"] or row["grades_conflict"]:
                    facts.append("当前答题的判题来源互相矛盾，不基于该记录推断能力优劣。")
                for group, (passed, total) in row["scores"].items():
                    facts.append(f"判题分组 {group} 通过 {passed}/{total}。")
                if row["requests"] and row["total"]:
                    facts.append(f"按终态角色计数共 {row['requests']} 次请求，含缓存 {row['total']} Token，"
                                 f"平均每次 {fmt(row['mean'])} Token。")
                if detail := row["sources"].get("recording"):
                    facts.append(f"独立实录有 {detail['rows']} 条，{detail['metered']} 条带用量，"
                                 f"其中识别到纯推理截断 {detail['reasoning_only']} 条，不与终态计量叠加。")
                    facts.extend(inputs.proposal_facts(detail))
                for action in actions:
                    if row["index"] == action["index"]:
                        facts.append(eval_review.candidate_fact(action))
        panels.append({"task": task, "rep": rep, "rows": rows, "ratios": ratios, "notes": notes, "actions": actions})
    return {"created_at": datetime.now(timezone.utc).isoformat(), "panels": panels, "available": len(keys),
            "title": plan.get("title", "评测任务"), "model": plan.get("model"), "suite": plan.get("eval_set")}
