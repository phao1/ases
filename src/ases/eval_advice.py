"""Evidence gates and testable changes for the ASES edit loop and its abilities."""

from ases.eval_iteration import route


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
        axis, risk = route(key)
        actions.append(dict(priority=priority, id=key, index=r["index"], tech=tech, title=title,
                            axis=axis, risk=risk,
                            code="src/ases/" + code, observed=observed, change=change, verify=verify))

    if r["grades_conflict"] or r["verdict_conflict"]:
        return []
    if r["rejected"] or r["unmetered"]:
        add("P0", "meter", "上下文窗口 · 请求计量", "先核实窗口与拒绝路径",
            "eval_metrics.py · _window_issues",
            f"窗口拒绝 {fmt(r['rejected'])} 次，未计量 {fmt(r['unmetered'])} 次。",
            "逐次核对网关的实际窗口、输入预算与响应 usage。先补计量再用同一模型、同一题复测。",
            "unmetered 和 rejected 均为 0，window_ok 为真")
        return actions
    if r["reasoning_cutoffs"]:
        trigger = r.get("focus_after")
        policy = {1: "首次纯推理截断即持续精简", 2: "近期再次截断才持续精简"}.get(trigger, "历史记录未标明精简策略")
        compare = ("保留首次触发作为实验组，以近期再次触发作为对照组。" if trigger == 1 else
                   "仅对比首次触发和近期再次触发两种持续精简策略。")
        if trigger == 1 and r.get("reasoning_relapses") == 0:
            compare = ("短期复发为 0。保持首次触发，核对精简结束后是否重新发送长原文，以及随后 8 轮的截断情况。"
                       if r.get("after_focus_turns") is None else
                       "保持首次触发，比较恢复时保留旧原文和改用地址两组的后续截断、输入用量及补读次数。")
        add("P0", "reasoning", "主控编排 · 输出预算与截断恢复", "让推理及时转为可执行动作",
            "core/edit_recovery.py · EditRecovery.record / instruction",
            f"{r['reasoning_cutoffs']} 次只有推理而没有动作。消耗 {fmt(r['reasoning_output_tokens'])} 输出 Token"
            f"（占输出 {fmt(r['cutoff_output_share'], '%')}），累计等待 {fmt(r.get('reasoning_s'), ' 秒')}"
            f"（与程序用时之比 {fmt(r['cutoff_time_share'], '%')}）。{policy}。"
            f"恢复后短期再次截断 {fmt(r.get('reasoning_relapses'))} 次。",
            compare + "固定工具、专家并发和输出上限。",
            "比较 reasoning_relapses、reasoning_cutoffs、reasoning_output_tokens 与 reasoning_wait_ms")
    if r["exhausted"]:
        if r.get("early_finish_step"):
            change = (f"第 {r['early_finish_step']} 步已开始只允许 done。核对随后几轮是否截断或缺少有效摘要，"
                      "只调整交卷提示的长度，保留显式交卷要求。")
        elif r.get("early_finish_step") == 0:
            change = ("未触发提前收尾。核对最后改动后的测试命令、退出码和通过摘要，"
                      "检查验证是否过晚，或后续改动是否让验证失效。未核实前保留修复机会。")
        else:
            change = ("本次日志未记录提前收尾策略。对比固定预留 2 步与当前版本测试通过后预留 10 步，"
                      "验证失败或缺失时不提前关闭修复机会。")
        add("P0", "finish", "主控编排 · 步数预算与交卷", "核对验证与交卷时机",
            "core/edit_recovery.py · EditRecovery.done_only / core/orchestrator.py · _solve_edit",
            f"主控调用 {fmt(r['calls']['main'])} 次，限时收尾 {fmt(r['closing_turns'])} 轮，"
            f"步数收尾 {fmt(r['step_closing_turns'])} 轮，最终耗尽步数。平台判题与程序退出分别核算。",
            change,
            "step_limit 不再触发，agent_exit 为 0，核对收尾轮数和 f2p、p2p 通过数")
    if r["failed"] and not r["exhausted"]:
        return actions
    if (ratios.get("requests") or 0) > 1 and r["calls"]["main"]:
        change = ("按探索、修改、验证记录请求数。仅将同一版本重复投递的长输出替换为地址，保留新差异和错误摘要，"
                  "观察是否引起额外的重复读取。")
        if r.get("turns_explore") is not None:
            change = ("按动作核对多出的轮次。对比旧长原文改用地址前后的输入用量、重叠补读和测试覆盖，"
                      "无地址替代记录时不归因于该策略。")
        add("P1", "steps", "主控编排 · 上下文复用", "减少重复投递和探索轮次",
            "core/orchestrator.py · _solve_edit / _take_turn",
            f"总请求为基线的 {fmt(ratios['requests'], '×')}，平均每次用量为 {fmt(ratios.get('mean'), '×')}。"
            f"主控 {r['calls']['main']} 次，精简历史 {fmt(r['focused_turns'])} 轮。",
            change,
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
    if r["unused_expansions"] and r["expansions"] and r["unused_expansions"] <= r["expansions"] and not r["failed"]:
        add("P1", "navigation", "全局视图 · 区域选择", "核对导航是否反复进入无关区域",
            "core/source_trace.py · SourceTrace.observe / finish",
            f"{r['expansions']} 次展开中有 {r['unused_expansions']} 次未登记使用，尚不能断定选区错误。",
            "在相同索引上只切换多级树与一层地图，回放首次定位有效证据的位置。",
            "unused_expansions 和 location_cost 降低，证据找全率不降低")
    if r["expert_claims"] and r["retained_claims"] is not None and r["retained_claims"] < r["expert_claims"]:
        add("P1", "handoff", "专家交接 · 信息保留", "定位专家结论在哪一跳消失",
            "core/protocol_run.py · ProtocolRun.delivered",
            f"最终上下文保留 {r['retained_claims']}/{r['expert_claims']} 条专家声明。去重和失效也会降低这个数。",
            "对照交接记录，区分主动筛掉和意外丢失。只为仍有效且已采用的声明保留证据地址。",
            "核查交接保真率、关键事实遗漏数和新增输入量")
    if r["conflicting_claims"]:
        add("P1", "state", "黑板 · 冲突处理", "定位冲突是否传到最终决策",
            "core/blackboard.py · Blackboard._reconcile / invalidate",
            f"结束时冲突 {r['conflicting_claims']} 条，过期 {fmt(r['stale_claims'])} 条。过期记录说明失效机制已触发。",
            "回放冲突声明的来源版本，只对实际采用且尚有冲突的声明追加一次原文核验。",
            "被采用的过期或冲突声明为零，比较额外核验耗时")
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
    if r["calls"]["consult"] and r["passed"] is False and not r["failed"]:
        add("P2", "consult", "会商 · 跨区前提", "验证下一轮是否收到关键前提",
            "core/consult.py · _Session.ask_round",
            f"会商模型请求 {r['calls']['consult']} 次，判题未通过。请求数不能证明有跨区推理错误。",
            "先核对失败用例是否需要跨区前提。仅对确有依赖的题比较单轮问答与多轮会商。",
            "比较跨区前提遗漏数、同题通过率、会商请求数和耗时")
    return actions
