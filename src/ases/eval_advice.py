"""Evidence gates and testable changes for the ASES edit loop and its abilities."""


def fmt(value: int | float | str | None, suffix: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, str):
        return value
    if suffix == "%":
        return f"{value:.2%}"
    if suffix == "×":
        return f"{value:.2f}×"
    return f"{value:,.3f}".rstrip("0").rstrip(".") + suffix


def advise(r: dict, ratios: dict) -> list[dict]:
    actions = []

    def add(priority, key, tech, title, code, observed, change, verify):
        actions.append(dict(priority=priority, id=key, index=r["index"], tech=tech, title=title,
                            code="src/ases/" + code, observed=observed, change=change, verify=verify))

    if r["reasoning_cutoffs"]:
        add("P0", "reasoning", "主控编排 · 输出预算与截断恢复", "让推理及时转为可执行动作",
            "core/edit_recovery.py · EditRecovery.record / instruction",
            f"{r['reasoning_cutoffs']} 次只有推理而没有动作。消耗 {fmt(r['reasoning_output_tokens'])} 输出 Token"
            f"（占输出 {fmt(r['cutoff_output_share'], '%')}），累计等待 {fmt(r.get('reasoning_s'), ' 秒')}"
            f"（与程序用时之比 {fmt(r['cutoff_time_share'], '%')}）。",
            "当前代码在近期再次发生纯推理截断时才持续精简历史。只将触发时点提前到首次纯推理截断，"
            "保持模型、工具及输出上限不变，核对恢复后是否再次截断。",
            "对比 reasoning_cutoffs、reasoning_output_tokens、reasoning_wait_ms 和恢复动作所需轮数")
    if r["exhausted"]:
        add("P0", "finish", "主控编排 · 步数预算与交卷", "将验证结果接入结束条件",
            "core/edit_recovery.py · EditRecovery.done_only / core/orchestrator.py · _solve_edit",
            f"主控调用 {fmt(r['calls']['main'])} 次，限时收尾 {fmt(r['closing_turns'])} 轮，"
            f"步数收尾 {fmt(r['step_closing_turns'])} 轮，最终耗尽步数。平台判题与程序退出分别核算。",
            "用当前补丁版本绑定测试结果。仅在目标测试通过且之后无新修改时，将只允许 done 的预留从 2 步提至 10 步。"
            "验证失败或缺失时不提前关闭修复机会，耗尽时如实报告。",
            "step_limit 不再触发，agent_exit 为 0，核对收尾轮数和 f2p、p2p 通过数")
    if r["rejected"] or r["unmetered"]:
        add("P0", "meter", "上下文窗口 · 请求计量", "先核实窗口与拒绝路径",
            "eval_metrics.py · _window_issues",
            f"窗口拒绝 {fmt(r['rejected'])} 次，未计量 {fmt(r['unmetered'])} 次。",
            "逐次核对网关的实际窗口、输入预算与响应 usage。先补计量再用同一模型、同一题复测。",
            "unmetered 和 rejected 均为 0，window_ok 为真")
    if (ratios.get("requests") or 0) > 1 and r["calls"]["main"]:
        add("P1", "steps", "主控编排 · 上下文复用", "减少重复投递和探索轮次",
            "core/orchestrator.py · _solve_edit / _take_turn",
            f"总请求为基线的 {fmt(ratios['requests'], '×')}，平均每次用量为 {fmt(ratios.get('mean'), '×')}。"
            f"主控 {r['calls']['main']} 次，精简历史 {fmt(r['focused_turns'])} 轮。",
            "按探索、修改、验证记录请求数。仅将同一版本重复投递的长输出替换为地址，保留新差异和错误摘要，"
            "观察是否引起额外的重复读取。",
            "主控请求数、平均单次用量、非缓存输入与总 Token 下降，测试覆盖不降")
    if r["retrievals"] and (r["repeat_retrievals"] or r["retrieval_hits"] == 0):
        hit = "程序中断，最终引用待核实" if r["failed"] else f"登记命中 {fmt(r['retrieval_hits'])} 次"
        add("P1", "knowledge", "混合索引与寻址 · 原文复用", "合并重复区间，核实引用登记",
            "core/source_trace.py · SourceTrace / core/source_metrics.py · summarize_steps",
            f"取回 {r['retrievals']} 次，重复 {fmt(r['repeat_retrievals'])} 次，{hit}。"
            f"读入约 {fmt(r['retrieval_tokens'])} Token，占总量 {fmt(r['retrieval_share'], '%')}。"
            "引用依赖最终核验，不能把未登记直接算作无用读取。",
            "按文件版本与行区间复用已读内容，文件变化后失效。分别记录取回、修改时采用及最终引用，保留异常退出前的记录。",
            "比较 repeat_retrievals、retrieval_tokens 和完成核验后的 retrieval_hit_rate")
    if r["board_claims"] and r["reviewed_claims"] is not None and r["reviewed_claims"] < r["board_claims"]:
        add("P1", "verify", "通信协议与共享黑板 · 黑板证据核验", "在依赖专家结论前核验原文",
            "core/blackboard.py · Blackboard.can_review",
            f"记录已核验 {r['reviewed_claims']}/{r['board_claims']} 条。现有计数无法判定其余条目是否影响补丁。",
            "给实际采用的声明记录来源版本和核验结果，文件变化后重新核验。单独区分未采用、失效及未核实的声明。",
            "复核 reviewed_claims、board_claims、被采用声明的未核实数与额外耗时")
    if r["opening_calls"] and (r["opening_evidence"] is not None and r["opening_evidence"] < r["opening_calls"]
                                or (r["opening_time_share"] or 0) > .15):
        expensive = (r["opening_time_share"] or 0) > .15 or (r["opening_share"] or 0) > .15
        add("P1" if expensive else "P2", "experts", "区域专家 · 开局分派与交接", "按证据贡献调整并发区域",
            "core/edit_opening.py · select_regions / opening_review",
            f"开局 {r['opening_calls']} 次调用，{fmt(r['opening_replies'])} 个有效回复，"
            f"{fmt(r['opening_evidence'])} 个带原文证据。占程序时间 {fmt(r['opening_time_share'], '%')}，"
            f"占总量 {fmt(r['opening_share'], '%')}。",
            "固定题目、模型和交接规则，只将开局选区上限从全区域改为相关性最高的两个区域，检查跨区域证据是否丢失。",
            "比较 opening_ms、opening_tokens、有效证据数与漏掉的跨文件依赖")
    return actions
