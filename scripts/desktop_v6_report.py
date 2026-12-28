"""Pre-registered pair decisions. All differences are collaboration minus solo."""
from __future__ import annotations

STAGES = ("probe", "replicate", "guard")
ARMS = ("C1", "C")
_COSTS = ("calls", "tokens", "noncached_tokens", "seconds", "usd")
_COUNTS = ("final_hits", "false_positives", "visible", "unique_source_estimate")
_FUNNEL = ("truth_items", "expert_visible", "proposed", "grounded", "novel", "delivered",
           "rechecked", "adopted", "linked")


def _gap(c: dict) -> tuple[str, str | None]:
    # Only a diagnostic lead. No routing of money or automatic branch change.
    for key, lane in (("expert_calls", "07"), ("expert_visible", "02"), ("proposed", "03"),
                      ("grounded", "01"), ("novel", "05"), ("delivered", "04"),
                      ("rechecked", "06"), ("adopted", "06")):
        if not c[key]:
            return key, lane
    if c["adopted_regions"] < 2:
        return "single_region", "02"
    if not c["linked"]:
        return "no_increment", None
    return "", None


def decide(stage: str, arms: dict) -> dict:
    solo, team = (arms[g] for g in ARMS)
    a, b = solo["metrics"], team["metrics"]
    if any("failure" in m or type(m["success"]) is not bool for m in (a, b)):
        raise ValueError("unscored_arm")
    s, c = solo["funnel"], team["funnel"]
    delta = {key: b[key] - a[key] for key in _COSTS}
    delta.update({key: c[key] - s[key] for key in _COUNTS})
    delta["pass"] = int(b["success"]) - int(a["success"])
    gap, lane = _gap(c) if stage != "guard" else ("", None)
    if a["success"] and not b["success"]:
        verdict = "REGRESSION"
    elif stage == "guard":
        verdict = "SCREEN_SIGNAL" if a["success"] and b["success"] else "GUARD_UNCLEAR"
    elif a["step_limit"] or b["step_limit"]:
        verdict = "STEP_LIMIT"
    elif not b["success"]:
        verdict = "NO_WIN"
    elif a["success"]:
        verdict = "BOTH_PASS"
    elif gap or delta["final_hits"] <= 0 or delta["false_positives"] > 0:
        verdict = "UNLINKED_WIN"
    else:
        verdict = "EXPAND"
    wider = c["unique_source_estimate"] > max(b["window"], c["main_source_estimate"], s["unique_source_estimate"])
    return dict(verdict=verdict, delta=delta, gap=gap, inspect=lane,
                expert_only_estimate=c["unique_source_estimate"] - c["main_source_estimate"],
                linked_wider_coverage=verdict == "EXPAND" and wider,
                cross_window_coverage=c["unique_source_estimate"] > b["window"])


def report(state: dict) -> str:
    lines = ["# ASES Loop v6 单题对照", "", f"状态 {state['state']}。已预留 {state['reserved']} 份，"
             f"已派发 {len(state['dispatched'])} 份，已核验 {sum(map(len, state['arms'].values()))} 份。",
             "两组均为 200K。C1 为单主控，C 可调用区域专家。差值取 C 减 C1。",
             "原文规模按实际投递的源码行去重估算。跨窗只说明累计覆盖量，不能证明任务必须使用大窗口。",
             "各阶段独立保留。筛选结果不能直接用于晋级或推算正式评测成功率。"]
    if item := state.get("failure"):
        metrics = item["metrics"]
        reason = metrics["failure"]
        lines += ["", "## 运行终止 · ReplyTruncated",
                  f"{item['stage']} / {item['group']} 的 {reason['role']} 调用输出被截断，未产生可用答案。"
                  "本阶段不评分、不计算协作收益，不再派发。",
                  f"计入 {metrics['calls']} 次模型调用、{metrics['tokens']} Token，"
                  f"耗时 {metrics['seconds']:.3f} 秒，账本费用 {metrics['usd']:.6f} 美元。",
                  f"完成 {reason['completed_steps']} 步，成功送达主控 {reason['delivered_turns']} 次。"
                  f"最后一次请求输出上限 {reason['requested_output_limit'] or '未知'}，"
                  f"实际输出 {reason['completion_tokens']} Token。"]
    for stage, plan in state["plans"].items():
        lines += ["", f"## {stage}", "",
                  f"共有 {plan['regions']} 区，主要证据 {plan['evidence_items']} 项分布在 "
                  f"{plan['evidence_regions']} 区。主要证据约 {plan['primary_estimate']} Token。"]
        if not state["arms"].get(stage):
            lines.append("暂无已核验的作答。")
            continue
        lines += ["", "|组|通过|调用|专家调用|总 Token|非缓存 Token|秒|美元|原文去重估算|",
                  "|---|---|---|---|---|---|---|---|---|"]
        for group, arm in state["arms"].get(stage, {}).items():
            m, f = arm["metrics"], arm["funnel"]
            lines.append(f"|{group}|{int(m['success'])}|{m['calls']}|{m['expert_calls']}|{m['tokens']}|"
                         f"{m['noncached_tokens']}|{m['seconds']:.3f}|{m['usd']:.6f}|{f['unique_source_estimate']}|")
            if group == "C" and stage != "guard":
                lines += ["", "真值项 → 专家可见 → 提出正向声明 → 有原文 → 主控此前未见 → 完整送达 → "
                          "主控复读 → 最终采用 → 对照漏项", " → ".join(str(f[k]) for k in _FUNNEL),
                          f"采用涉及 {f['adopted_regions']} 区。可见和提出分别计数，后续按同项证据连接。"]
        if stage in state["decisions"]:
            d = state["decisions"][stage]
            delta = d["delta"]
            lines += ["", f"判定 {d['verdict']}。通过差 {delta['pass']:+d}，"
                      f"非缓存 Token 差 {delta['noncached_tokens']:+d}，耗时差 {delta['seconds']:+.3f} 秒，"
                      f"费用差 {delta['usd']:+.6f} 美元。专家独有原文约 {d['expert_only_estimate']} Token。"]
            if stage != "guard":
                lines.append(f"正确项差 {delta['final_hits']:+d}，误报差 {delta['false_positives']:+d}。")
                lines.append(f"协作组去重原文增量约 {delta['unique_source_estimate']:+d} Token。"
                             + ("观察到跨窗覆盖扩大和关联胜出。" if d["linked_wider_coverage"]
                                else "尚未同时观察到跨窗覆盖扩大和关联胜出。"))
            if d["gap"]:
                lines.append(f"证据缺口 {d['gap']}。可优先核查 {d['inspect'] or '对照差异'}，归因待验证。")
    return "\n".join(lines) + "\n"
