"""Plain-text evidence for the next ASES change. Inputs are allowlisted in eval_share."""

from ases import eval_iteration, eval_performance, eval_review
from ases.eval_advice import fmt


def _arm(r: dict) -> list[str]:
    def f(key: str) -> str:
        return fmt(r[key])

    name = ("OpenCode" if r["native"] else "ASES") + f"（方案 {r['index'] + 1}）"
    scores = "，".join(f"{k} {v[0]}/{v[1]}" for k, v in r["scores"].items())
    conflict = r["verdict_conflict"] or r["grades_conflict"]
    verdict = "记录冲突" if conflict else eval_performance.grade(r["passed"])
    stop = "步数耗尽" if r["exhausted"] else "执行异常" if r["failed"] else "正常交卷" if (
        r["exit"] == 0 and r["failed"] is False and r["has_trace"]) else "执行状态待核实"
    if r["graded_after_stop"]:
        stop += "，平台仍对补丁判分"
    verified = "已核实" if r["verified"] else "待核实"
    lines = [f"{name} · 窗口 {f('window')}（{verified}）" + (" · 模拟运行" if r["simulated"] else ""),
             f"判题{verdict}，{scores or '缺少分组成绩'}。退出码 {f('exit')}，{stop}。补丁{r['patch']}。",
             f"程序 {r['program_s'] if r['program_s'] is not None else '—'} 秒，平台 {f('platform_s')} 秒，"
             f"API 累计 {f('api_s')} 秒。模型请求 {f('requests')} 次，工具 {f('tools')} 次，报错 {f('errors')} 次。",
             f"含缓存 {f('total')} Token，非缓存 {f('uncached')} Token，单次平均 {f('mean')}，峰值 {f('max_delivered_tokens')}。"
             f"窗口拒绝 {f('rejected')} 次，未计量 {f('unmetered')} 次。",
             f"输入 {f('incoming')}（普通 {f('fresh')}，缓存读 {f('read')}，缓存写 {f('write')}），"
             f"输出 {f('output')}，缓存读占输入 {fmt(r['hit'], '%')}。"]
    if r["problem"]:
        lines.append("执行线索　" + r["problem"])
    elif r["exit"] == 124:
        lines.append("退出码 124 常见于限时命令，需核对计时方、终止信号与执行器事件。")
    if r["passed"] is False and not r["failed"] and not conflict:
        lines.append("判题未通过。分组成绩只能确定受影响的用例数量，不能定位具体代码缺陷。")
    if not r["has_trace"]:
        lines.append("缺少轨迹，不能据此断定没有发出请求。")
    if r["events"]:
        lines.append("日志中最后记录到的操作（事件号）　" + "，".join(r["events"]) + "。命令出现不代表测试通过。")
    if r["recording"]:
        lines.append(r["recording"])
    return lines


def _cost(ratios: dict, notes: list[str]) -> list[str]:
    if not ratios:
        return ["暂不计算倍数。请核对是否有同题同轮的真实双组成绩、正常退出和完整窗口计量。"]
    lines = [*notes, "API 时间按请求累加，可能包含并行等待。Token 口径不能直接代替账单。"]
    return lines


def _controller(r: dict) -> list[str]:
    def f(key: str) -> str:
        return fmt(r[key])

    calls = r["calls"]
    lines = [f"请求分工　OpenCode 探查 {fmt(calls['opencode'])}，主控 {fmt(calls['main'])}，"
             f"区域专家 {fmt(calls['expert'])}，会商 {fmt(calls['consult'])}。每项都是调用次数。",
             f"主控输出截断 {f('output_cutoffs')} 次，其中纯推理截断 {f('reasoning_cutoffs')} 次，"
             f"恢复到动作 {f('resumed_after_cutoff')} 次。连续多次截断可能只对应一次恢复。",
             f"纯推理截断用掉 {f('reasoning_output_tokens')} 输出 Token（占输出 {fmt(r['cutoff_output_share'], '%')}），"
             f"等待 {f('reasoning_s')} 秒（占程序耗时 {fmt(r['cutoff_time_share'], '%')}）。"
             f"曾申请的扩展输出上限 {f('extended_output')} Token。"]
    if r["reasoning_cutoffs"]:
        count = r["reasoning_cutoffs"]
        if r["reasoning_s"] and r["reasoning_output_tokens"]:
            lines.append(f"平均每次纯推理截断等待 {fmt(r['reasoning_s'] / count)} 秒，"
                         f"消耗 {fmt(r['reasoning_output_tokens'] / count)} 输出 Token。")
        if saving := eval_review.savings(r):
            lines.append(saving)
        policy = {1: "首次触发", 2: "近期再次触发"}.get(r["focus_after"], "触发策略未知")
        lines.append(f"持续精简历史（{policy}）共 {f('focused_turns')} 轮。恢复后近期再截断 {f('reasoning_relapses')} 次。"
                     "近期再截断与退出精简后的再截断分开统计。")
        if not r["reasoning_samples"]:
            lines.append("缺少可对齐的截断轮次，不能判断哪些输入或恢复动作造成复发。下轮需保留主控步号和相邻请求计量。")
        if r["after_focus_turns"] is None:
            lines.append("缺少精简结束后的观察窗口，不能把短期恢复当作持续有效。")
    lines.extend(eval_iteration.progress_facts(r))
    if r["turns_explore"] is None:
        lines.append("未记录探索、编辑、测试等动作分布，暂不能把额外请求归给某一阶段。")
    lines += [f"原文取回 {f('retrievals')} 次，重复 {f('repeat_retrievals')} 次，登记命中 {f('retrieval_hits')} 次，"
              f"取回约 {f('retrieval_tokens')} Token。登记命中不证明实际采用。",
              f"区域 {f('regions')} 个，递归拆分 {f('splits')} 次。开局调用 {f('opening_calls')} 次，"
              f"并发峰值 {f('opening_peak')}，有效回复 {f('opening_replies')}，带原文证据 {f('opening_evidence')}。",
              f"开局 {f('opening_s')} 秒，占程序耗时 {fmt(r['opening_time_share'], '%')}，"
              f"{f('opening_tokens')} Token，占总量 {fmt(r['opening_share'], '%')}。",
              f"专家陈述最终保留 {f('retained_claims')}/{f('expert_claims')}，黑板已核实或反驳 "
              f"{f('reviewed_claims')}/{f('board_claims')}，过期 {f('stale_claims')}，冲突 {f('conflicting_claims')}。"
              "保留不等于采纳。未调用的能力不能据此判为失效。",
              f"步数上限 {f('step_limit')}，按时间提醒收尾 {f('closing_turns')} 轮，按步数提醒 {f('step_closing_turns')} 轮。"
              f"最后修改步号 {f('last_change_step')}，最近一次本地测试通过步号 {f('last_passed_test_step')}。"]
    if r["tail"]:
        lines.append("末段工具顺序　" + " → ".join(r["tail"]) + f"。其中相同参数重复 {f('tail_repeats')} 次。")
    lines.append(eval_iteration.finish_fact(r) or "缺少当前补丁的交卷前验证记录，不能从平台成绩倒推本地测试已通过。")
    return lines


def _experiment(item: dict, n: int) -> list[str]:
    mark = " · 端侧模型选中" if item["model_selected"] else ""
    if item["model_selected"]:
        if order := item.get("review_rank"):
            mark += f"（第 {order} 项）"
        if stage := item.get("next_step"):
            mark += " · " + eval_review.NEXT[stage]
        if choice := item.get("focus"):
            mark += " · " + eval_review.FOCUS[item["id"]][choice == "B"]
    tech = item["tech"].removeprefix(item["axis"].split(" · ")[-1] + " · ")
    return [f"{n}. {item['priority']} · 方案 {item['index'] + 1} · {item['axis']} · {tech}{mark}",
            f"依据　{item['observed']}", f"检查位置　{eval_review.location(item)}",
            f"建议试验　{item['change']}", f"反证检查　{eval_review.CHECKS[item['id']]}",
            f"复测　{item['verify']}。", f"风险　{item['risk']}。"]


def panel_lines(rows: list[dict], ratios: dict, notes: list[str], actions: list[dict]) -> list[str]:
    lines = ["【执行与成绩】"]
    for row in rows:
        lines.extend(_arm(row))
    lines.extend(["", "【成本差异与归因边界】", *_cost(ratios, notes)])
    for r in rows:
        if not r["native"]:
            lines.extend(["", f"【ASES 主控、上下文与协作 · 方案 {r['index'] + 1}】", *_controller(r)])
    lines.extend(["", "【待验证的优化方向】"])
    if any(r["verdict_conflict"] or r["grades_conflict"] for r in rows):
        lines.append("先核对判题记录，暂不比较。")
    elif actions:
        for n, item in enumerate(actions, 1):
            lines.extend(_experiment(item, n))
    else:
        lines.append("现有记录不足以支持机制改动。先复核异常退出、缺失计量和失败用例分类。")
    return lines
