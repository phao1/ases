"""Analysis contract shared by InferHub, the local report and the copy-only view."""

from ases.eval_advice import fmt


INSTRUCTIONS = """你负责为下一次 ASES 系统优化做证据审查。用中文回答，供能查仓库的工程师决定下一轮做什么。输入只有按证据编号整理的事实。候选是排查线索，不能直接当成根因。

一、先核对可比性。按编号区分 ASES 和原生 OpenCode，不能按顺序猜方案。只比较标明同题同轮的记录。逐组区分平台判题、f2p/p2p、程序退出、补丁、窗口核实和计量完整性。沿启动、请求、工具、编辑、测试、交卷、判题，定位最早有证据的问题。退出码 124 单独不能证明超时，缺少记录不能当成零。未发出模型请求时先查启动与归档。仅在各组均有证据时合并同因。平台通过与异常退出可同时成立。

二、即使通过也要解释代价。分别列程序时间、平台时间与并发累计 API 时间，不能把差额直接归因于排队、下载或模型。把含缓存总量比分解为请求次数比乘以平均单次用量比，拆开普通输入、缓存和输出。非缓存量不能当账单。用数字比较两项主要成本。若有静态扣减，指出剩余差距和假设，不能承诺同等收益。

三、沿执行过程验证归因。优先看主控探索、编辑、测试、无有效动作分布。核对截断步号、相邻输入与缓存、恢复间隔、精简期间及结束后复发、旧原文替代与补读。区分纯推理截断和工具参数截断。核对开局并发的墙钟贡献、有效证据、交接及核验，区分保留和实际采用。看最后修改之后是否有当前版本的有效测试。不要把请求提议当执行、旧测试当新补丁验证、未调用当失效。缺失的步骤、版本、命令状态要明确写出。

四、按影响排序。每项写出直接观测及数字、机制假设、竞争解释、决定性反证与缺少的最小观测。区分工程、计量和七项关键技术。只从给定候选选检查位置，不声称读过源码。首要方向只推荐一个可泛化的变量，写明保持不变项、对照、指标、质量底线、回退条件。证据不足先安排观测或回放。不要重复推荐已启用的策略。禁止针对题目或判题答案调参、猜测代码或把单题收益外推。

只输出 JSON 对象，最多 4 项，按下一轮排查顺序。每项 evidence_ids 只引用直接有关的输入编号。optimization_id 只能选所引证据的候选编号，无匹配填空字符串。focus 从该候选的 A、B 检查点选一项，证据不够可留空。next_step 只能为 observe（补观测）、replay（回放核对）、experiment（单变量复测）或 hold（暂缓）。每个文字字段最多 500 字。
{"findings":[{"title":"阶段与问题","optimization_id":"","focus":"","next_step":"observe","hypothesis":"数字证据、机制假设和竞争解释","countercheck":"能推翻假设的证据和最少还需采集什么","suggestion":"下一步、技术和检查位置、单变量、对照、验收与回退","evidence_ids":["E1"]}]}"""

CHECKS = {
    "meter": "先用同一批请求核对网关、终态与实录，重试及并发调用只计一次。三者不一致时暂停比较成本。",
    "reasoning": "若截断集中在精简之前，或退出精简后的观察窗口内没有复发，优先核对单步动作拆分，勿先扩大精简范围。",
    "finish": "若最后一次通过后又改过代码，保留修复与验证机会，不能用旧测试结果触发交卷。",
    "steps": "若替换后普通输入未降且补读上升，恢复原文。若请求增长集中在测试阶段，转查失败重试和重复验证。",
    "knowledge": "核对重复区间对应的版本。文件已变或调用方确实需要新上下文时，应保留读取。",
    "navigation": "用同一张图对照首次命中步号。若减少展开同时丢掉必要区域，不保留该调整。",
    "handoff": "先排除重复、失效和被反驳的声明，再检查缺少的有效证据是否改变了后续决策。",
    "state": "若冲突只存在于已失效版本且没有交给主控，不把它归为本次补丁的错误来源。",
    "verify": "先区分最终出现与被编辑实际引用。若未核验条目都未采用，不对全量声明增加核验开销。",
    "experts": "若小规模并发丢失跨区证据或引起更多主控探索，恢复原分派数。并发累计 API 时间不可当成墙钟收益。",
    "consult": "对齐会商前后的决定。若新信息未进入下一步，先修交接，避免增加会商轮次。",
}


# Only these choices can cross from a free-form completion to the portable text.
FOCUS = {
    "meter": ("逐请求对齐网关和终态的计量", "核对拒绝时的窗口与预留输出"),
    "reasoning": ("核对单步设计是否过大，推理占满输出预算", "核对退出精简后重新投递长原文是否伴随截断复发"),
    "finish": ("核对最后改动后有效测试为何没有被识别", "核对预留交卷步数与最后动作是否匹配"),
    "steps": ("定位探索阶段的重复上下文投递", "定位修改后的重复验证和失败重试"),
    "knowledge": ("按版本和区间核对重叠补读", "核对修改时采用和最终引用登记是否一致"),
    "navigation": ("回放选区与首次有效命中", "核对已展开区域是否漏记实际使用"),
    "handoff": ("核对有效证据是否被交接截掉", "排除正常去重和证据失效"),
    "state": ("核对冲突声明能否进入主控", "核对文件变化后的声明失效范围"),
    "verify": ("核对实际被编辑引用的未核验声明", "核对核验后文件变化是否使证据过期"),
    "experts": ("按有效证据检查选区相关性", "逐区核对无效回复在哪个阶段丢失"),
    "consult": ("回放会商前缺少的跨区前提", "核对会商结论是否传到下一步"),
}
NEXT = {"observe": "补观测", "replay": "回放核对", "experiment": "单变量复测", "hold": "暂缓改动"}


def selection(row: dict) -> dict:
    return {key: value for key, choices in (("next_step", NEXT), ("focus", ("A", "B")))
            if isinstance(value := row.get(key), str) and value in choices}


def location(item: dict) -> str:
    name = item["code"].removeprefix("src/ases/").replace("core/", "")
    if item["id"] in ("steps", "reasoning"):
        name += "，edit_history.py · ReadHistory.cutoff / project / delivered"
    return name


def candidate_fact(item: dict) -> str:
    key = item["id"]
    a, b = FOCUS[key]
    return (f"优化候选 {key} · {item['axis']} · {item['tech']}。{item['observed']}"
            f"检查位置　{location(item)}。检查点 A　{a}。检查点 B　{b}。反证检查　{CHECKS[key]}"
            f"待验证方案　{item['change']}验证指标为 {item['verify']}。风险为{item['risk']}。")


def savings(row: dict) -> str:
    program, wait = row["program_s"], row.get("reasoning_s")
    if not (program and wait and 0 < wait <= program and row["reasoning_cutoffs"]
            and not row["failed"] and not row["simulated"] and row["verified"]
            and not row["verdict_conflict"] and not row["grades_conflict"]):
        return ""
    target = program * .15
    share = target / wait
    detail = (f"若只优化这项，需消除 {fmt(share, '%')} 的截断等待。"
              if share <= 1 else "即使消除全部截断等待也达不到目标，需另查请求数和验证开销。")
    return f"若目标为程序时间降低 15%，其余耗时不变时需要节省 {fmt(target)} 秒。{detail}"
