"""Explain a bounded sample of evaluation attempts, with traceable evidence."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from http.client import HTTPConnection, HTTPException

from ases import eval_experiments, eval_iteration, eval_observability, eval_performance, eval_profile_inputs
from ases.eval_inferhub import AnalysisError as _AnalysisError, RouteError as _RouteError, read_response
from ases.eval_metrics import (_resources, attempt_readback, execution_evidence, execution_failed, graded_result,
                               matching_attempts, trace_tool_calls)
from ases.eval_platform import EvalPlatform, EvalPlatformError
from ases.eval_recordings import rounds_fact as _rounds_fact, runner_fact
from ases.eval_tools import ACTIONS
from ases.gateway.chat import encode_request, json_object, strip_thinking
from ases.privacy import SecretRedactor

_SAMPLE = 8
_DETAILS = 3
_REVIEW_OUTPUT = 8192
_REVIEW_RETRY_OUTPUT = 16384
_MODEL = re.compile(r"\w[\w./@+:-]{0,255}")
_REDACT = SecretRedactor(None, credential_fields=True)
_TOOL_NAMES = {*ACTIONS, "list_regions", "opencode_read", "opencode_glob", "opencode_grep"}
_LABELS = {row["id"]: row["title"] for row in eval_experiments.options()["focus"]}
_STARTUP = {
    "missing_base_url": (
        "启动失败 · 缺少模型服务地址",
        "程序读取模型配置时没有找到可用的地址，在首次模型请求前退出。题面已通过非空检查。",
        "检查答题容器内启动进程的 OPENAI_BASE_URL 或 ANTHROPIC_BASE_URL，"
        "或所选 provider 的 options.baseURL。应指向本次答题的实录代理。只核对是否设置，不输出值。"
        "修复后重新发起单题联调，确认两组各有首条模型请求。"),
    "invalid_default_config": ("启动失败 · 无法读取 OpenCode 默认配置", "程序读取或解析默认配置失败。",
                               "在答题容器内检查配置文件的读取权限、UTF-8 编码和 JSON 或 JSONC 格式。勿粘贴配置内容。"),
    "missing_base_url_env": ("启动失败 · 模型地址变量缺失", "provider 的 baseURL 引用了空或未设置的环境变量。",
                             "在答题容器中核对该变量是否已注入，修复后确认出现首次模型请求。"),
    "missing_key_env": ("启动失败 · 鉴权变量缺失", "provider 的 apiKey 引用了空或未设置的环境变量。",
                        "请平台核对答题进程的变量注入，只核对是否设置，勿输出值。"),
    "missing_model": ("启动失败 · 缺少模型标识", "启动参数和生效的配置均未指定模型。",
                      "核对执行器传入的 --model 和所选 provider。"),
    "missing_prompt": ("启动失败 · 题面为空", "启动参数和标准输入都未提供有效题面。",
                       "核对执行器是否将完整题面作为一个参数传给程序。"),
    "invalid_workdir": ("启动失败 · 工作目录无效", "程序找不到指定的题目工作目录。",
                        "核对答题容器中的工作树挂载位置和启动目录。"),
}
_LOG_FACTS = {
    "missing_log": "本次产物清单未列出做题日志（agent_log）。",
    "historical_only": "平台仅列出历史做题日志，未用于本次分析。",
    "empty_log": "平台列出了本次做题日志，但读取内容为空。",
    "list_error": "产物清单读取失败，无法确认是否有做题日志。",
    "download_error": "平台列出了本次做题日志，但下载失败。",
    "invalid_id": "本次做题日志缺少可用的产物编号。",
    "ambiguous_log": "平台列出多份当前做题日志，无法唯一确认。",
    "clipped": "日志超出下载上限，无法核对末尾执行记录。",
    "unrecognized": "已下载日志，但未识别到支持的执行事件。",
    "opencode_text": "日志含 OpenCode 终端输出，无法核验 ASES 执行记录。",
}
_PATCH_LABELS = {"nonempty": "非空", "empty": "为空", "missing": "未列出", "listed": "大小未知", "ambiguous": "有多份"}
_REPLY_CAUSES = {
    "reasoning_limit": ("推理阶段已达到输出上限，没有生成正文或工具调用",
                        "查看主控缩短历史后的首个动作、重试的输出额度，以及是否收到了区域专家的证据。"),
    "prose": ("只有文字，没有可执行动作", "核对主控请求是否带有工具定义，模型是否按要求返回工具调用。"),
    "output_limit": ("输出达到上限而被截断", "核对最后几次请求的输出用量、推理用量和工具调用记录。"),
    "tool_limit": ("输出被截断时已出现工具调用，该调用未执行", "核对工具参数是否完整，将大段编辑拆成小补丁。"),
    "tool_json": ("工具参数 JSON 无法解析", "核对返回的工具参数是否完整，再检查网关转换和模型输出上限。"),
    "tool_object": ("工具参数不是 JSON 对象", "核对工具参数的编码和类型。"),
    "unknown_tool": ("工具名不在可用列表中", "对照本轮工具定义和返回的函数名。"),
    "disabled_review": ("尝试使用本轮禁用的黑板核验操作", "核对本组工具定义与模型看到的核验权限。"),
    "message": ("返回的消息结构无效", "检查模型代理是否返回了完整的消息对象。"),
    "action_format": ("没有可解析的动作对象", "核对是否返回了工具调用或带 action 字段的完整 JSON。"),
    "tool_format": ("工具调用结构不完整", "核对工具调用列表、函数对象和调用编号是否齐全。"),
    "gateway": ("模型网关返回 HTTP 错误", "按请求时间核对代理状态码、重试结果与限流记录。"),
}
_STOPS = {
    "step_limit": ("解题步数达到上限", "主控用完了解题步数，未在上限内完成交卷。",
                   "查看末尾的工具记录和补丁。若已有改动，核对最后一次验证及 done 调用。若没有改动，检查重复读取和编辑失败。"),
    "call_limit": ("模型调用次数达到上限", "程序报告 Model call limit reached，本轮调用额度已用完。",
                   "核对主控、专家、会商和探查各自的调用次数，找出重复调用。"),
    "unusable": ("主控连续 8 轮未取得可执行动作", "ASES 触发了连续 8 轮无可用动作的停止条件。",
                 "对照最后 8 次主控请求的响应状态、结束原因与工具参数格式。"),
    "reasoning_streak": ("主控连续 8 轮在推理阶段用尽输出额度",
                         "末 8 轮都没有产生正文或工具调用，主控达到连续失败上限后退出。",
                         "核对模型实际允许的单次输出上限、加额请求的响应和专家返回的证据。"),
}
for _code, (_reason, _check) in _REPLY_CAUSES.items():
    _STOPS["unusable_" + _code] = (_STOPS["unusable"][0], f"最后一轮{_reason}。", _check)

_PLATFORM_FAILURES = {"timeout": "超时", "orphan": "执行器失去任务跟踪", "infra": "基础设施异常",
                      "canceled": "任务取消", "agent": "答题程序异常"}
_PLATFORM_CHECKS = {
    "timeout": "对照容器实际开始时间、执行器限时和终止前最后一次请求，核实触发时限的环节。",
    "orphan": "核对执行器重启时间、任务归属和接管记录，再检查实时日志是否归档。",
    "infra": "核对 Worker 上创建容器、挂载工作目录和收集产物时的错误。",
    "canceled": "核对平台取消记录、发起时间和执行器停止任务的时间。",
}
_PLATFORM_STOPS = {
    "platform_" + tag: ("平台标记为" + _PLATFORM_FAILURES[tag], f"执行器记录了 meta.failure={tag}。", check)
    for tag, check in _PLATFORM_CHECKS.items()
}
_RULES = {
    **_STARTUP,
    "timeout": ("联调时间已用完", "本次在限定时间内未完成。", "核对最后一次模型请求和工具调用耗时，再决定是否用标准时限复测。"),
    "scout_timeout": ("OpenCode 只读探查超时", "探查达到单独的时限，未能把计划交给 ASES 主控。",
                      "检查探查步数和最后一次模型请求。更新程序后新建单题联调，确认探查成功且主控至少调用一次模型。"),
    "timeout_sigterm": ("平台标记超时 · 程序收到 SIGTERM",
                        "平台记录了 meta.failure=timeout，程序结束事件记录了 SIGTERM。实际限时和信号来源以执行器记录为准。",
                        "对照执行器限时、最后一次修改和测试结果。若反复出现纯推理截断，核对这些请求的总耗时、恢复后的动作和剩余交卷时间。"),
    "sigterm": ("执行被中止 · 收到 SIGTERM", "程序结束事件确认收到终止信号。信号来源仍需核对。",
                "对照 Worker 的限时命令、停止操作和容器事件，检查中止前最后一条模型请求。"),
    **_STOPS,
    "exit_mismatch": ("程序报告成功，平台记录执行异常", "程序结束事件标记成功，但平台记录了异常退出或执行错误。",
                      "核对同一次作答的容器退出码、执行器收尾日志和平台状态写回过程。"),
    **_PLATFORM_STOPS,
    "exit_124": ("退出码 124 · 疑似外层超时", "限时命令超时常返回 124。仅凭退出码无法确定限时、计时方或中止阶段。",
                 "核对执行器中返回 124 的命令、实际时限和起止时间。再查 Worker 的最后活动、实录代理请求和日志归档结果。"),
    "no_log": ("执行失败 · 缺少可用轨迹", "现有记录无法确定程序在哪一步退出。",
               "在「全部文件」查看模型请求和平台运行日志，再核对 Worker 的标准输出、错误输出和日志归档结果。"),
    "scout": ("OpenCode 探查失败", "只读探查阶段可能没有交付可用计划。", "先核对探查退出状态、工具记录与模型回执，再复测探查完成率和同题通过率。"),
    "window": ("上下文超窗", "请求被拒后，压缩上下文时可能漏掉关键证据。", "核对首次超窗前后的原文地址，在相同窗口下只调整保留策略，比较超窗次数与同题通过率。"),
    "after_scout": ("探查完成后执行失败", "OpenCode 已完成只读探查，程序随后报告错误。现有摘要无法确定直接原因。",
                    "打开「查看做题日志 → 过程 → 查看程序退出信息」，对照最后一次主控请求与返回。"),
    "execution": ("执行失败 · 原因待核实", "有异常退出记录，现有摘要无法确定直接原因。",
                  "打开「查看做题日志 → 过程 → 查看程序退出信息」，核对结束事件和平台退出码。"),
    "patch": ("空补丁", "修改可能没有进入平台采集的差异。", "核对工作树中新增和已跟踪文件的差异，复跑后比较空补丁率与通过率。"),
    "handoff": ("专家陈述未全部保留", "最终上下文可能遗漏了与修改相关的专家陈述。", "按原文地址核对未保留的陈述，在开发题上只改变交接保留策略，比较陈述保留率与同题成功率。"),
    "review_claims": ("黑板条目尚未复核", "部分与修改相关的黑板条目可能缺少核实。", "先核对这些条目是否被用于修改，再在开发题上只切换复核，比较复核覆盖率与同题成功率。"),
    "test": ("判题用例未通过", "判题明细记录了失败用例。仅凭失败数量无法确定代码中的原因。",
             "先查看所列失败用例的期望值、实际值和对应补丁，再核对报错的工具调用是否影响了这些用例。"),
    "tools": ("工具调用报错", "日志中记录了工具错误，尚不能确定它与判题结果的关系。", "核对报错后是否重试成功，再对照最终补丁。"),
    "trace": ("缺少轨迹", "当前材料只能定位到未通过的记录。", "先补取答题日志和判题明细，确认模型、工具和退出状态后再判断原因。"),
    "review": ("需要回放", "现有摘要不足以确定失败环节。", "对照同题成功轨迹，定位首次操作分歧，再在开发集只改一个因素复测。"),
}


def trace_markers(trace: dict) -> dict:
    """Only carry allowlisted tool names, counts and event numbers into diagnostics."""
    errors = []
    for event in trace.get("events", []):
        if event["kind"] != "tool" or not event["error"]:
            continue
        name = event["tool"]
        errors.append({"n": event["n"], "tool": name if name in _TOOL_NAMES else "其他工具"})
        if len(errors) == 3:
            break
    markers = {"tool_errors": errors} if errors else {}
    markers.update(eval_profile_inputs.tool_marks(trace.get("events", [])))
    if trace.get("summary", {}).get("stop_code") == "step_limit":
        tail = [e for e in trace.get("events", []) if e["kind"] == "tool"
                and not e["tool"].startswith("opencode_")][-10:]
        markers["step_tail"] = [e["tool"] if e["tool"] in _TOOL_NAMES else "其他工具" for e in tail]
        seen = set()
        repeated = 0
        for event in tail:
            if (event["tool"] not in {"Read", "read", "read_symbol", "Grep", "LS", "Bash"}
                    or event.get("clipped") or not event.get("input")):
                continue
            args = {k: v for k, v in event["input"].items() if k != "scratchpad"}
            key = event["tool"], json.dumps(args, sort_keys=True)
            repeated += int(key in seen)
            seen.add(key)
        markers["step_repeats"] = repeated
    return markers


def _step_facts(trace: dict) -> list[str]:
    ases = trace.get("ases") or {}
    facts = []
    turns, limit = trace.get("turns"), ases.get("step_limit")
    if type(turns) is int and turns > 0:
        budget = f"{turns}/{limit}" if type(limit) is int and limit >= turns else str(turns)
        facts.append(f"解题循环记录 {budget} 步。")
    if cost := _reasoning_cost(ases):
        facts.append(cost)
    if type(count := ases.get("closing_turns")) is int and count > 0:
        facts.append(f"按用时提醒收尾 {count} 轮。")
    if type(count := ases.get("step_closing_turns")) is int and count > 0:
        facts.append(f"按剩余步数提醒收尾 {count} 轮。")
    if type(step := ases.get("last_change_step")) is int and type(turns) is int and 0 <= step <= turns:
        facts.append(f"最近一次检测到工作区改动在第 {step} 步。" if step else "主控未记录到工作区改动。")
    if label := _PATCH_LABELS.get(trace.get("patch")):
        facts.append(f"当前补丁{label}。")
    if (isinstance(tail := trace.get("step_tail"), list) and 0 < len(tail) <= 10
            and all(isinstance(t, str) and (t in _TOOL_NAMES or t == "其他工具") for t in tail)):
        facts.append(f"最后 {len(tail)} 次已记录工具调用依次为" + " → ".join(tail) + "。")
        if type(n := trace.get("step_repeats")) is int and 0 < n < len(tail):
            facts.append(f"其中 {n} 次读取、搜索或命令与前面的同类调用参数一致。")
    return facts


def _winners(metrics: dict) -> dict:
    """Use the same validated matched pairs as the measured deltas."""
    winners = defaultdict(list)
    for comparison in metrics["comparisons"]:
        for pair in comparison["paired"]:
            if pair["left"]["passed"] == pair["right"]["passed"]:
                continue
            lost, won = ("left", "right") if pair["right"]["passed"] else ("right", "left")
            key = (comparison[lost], pair["task"], pair["rep"], pair[lost]["attempt"])
            winners[key].append((comparison["key"], comparison[won]))
    return winners


def _sample(plan: dict, arms: list[dict], metrics: dict, traces: dict) -> tuple[list[dict], int]:
    smoke = plan.get("key") == "smoke"
    winners = _winners(metrics)
    cases = []
    for index, arm in enumerate(arms):
        planned = plan["arms"][index]
        if planned.get("abilities") is None or (planned.get("opencode") == "native" and not smoke):
            continue
        full = planned["key"] == "full"
        for (task, rep), (row, attempt) in matching_attempts(plan, arm).items():
            if (graded_result(attempt) is not False and attempt.get("status") != "error"
                    and not ((smoke or plan.get("key") == "quick") and graded_result(attempt) is True)):
                continue
            aid = eval_observability.attempt_id(attempt)
            peers = winners[index, task, rep, aid]
            trace = traces.get(arm["id"], {}).get((row["rep"], aid))
            priority = (not any(key == "north" for key, _ in peers), not peers, not full, trace is None)
            cases.append({"arm": index, "smoke": smoke, "task": task, "rep": rep, "evaluation_id": row.get("evaluation_id"),
                          "attempt_id": aid, "attempt": attempt, "trace": trace, "peers": peers, "priority": priority,
                          "single": len(row["attempts"]) == 1 and row.get("run", {}).get("task_count", 1) == 1,
                          "read": attempt_readback(row, aid) if smoke and not trace else {}})
    # Give different tasks a chance to appear before a second repetition of the same task.
    ordered = sorted(cases, key=lambda case: (*case["priority"], case["task"], case["rep"], case["arm"]))
    seen, unique, extra = set(), [], []
    for case in ordered:
        (extra if case["task"] in seen else unique).append(case)
        seen.add(case["task"])
    return (unique + extra)[:_SAMPLE], len(cases)


def _detail(client: EvalPlatform, case: dict, facts: list[str]) -> str | None:
    evaluation, aid = case["evaluation_id"], case["attempt_id"]
    if not evaluation or not aid:
        return None
    try:
        if case["attempt"].get("status") == "failed":
            rows = eval_observability._artifacts(client.artifacts(evaluation, aid))
            patches = [r for r in rows if r["kind"] == "patch" and not r["historical"]]
            if len(patches) == 1 and patches[0]["bytes"] == 0:
                facts.append("平台当前 patch 产物为 0 字节。")
                return "patch"
            facts.append("平台未列出当前 patch。" if not patches else "平台列出了当前 patch。")
        else:
            tests = eval_observability._tests(client.tests(evaluation, aid))
            failed = [i for i, test in enumerate(tests, 1) if test["passed"] is False]
            if failed:
                indices = "、".join(map(str, failed[:8]))
                facts.append(f"判题明细共 {len(tests)} 条，{len(failed)} 条失败，可核对第 {indices} 条。")
                return "test"
    except (EvalPlatformError, OSError):
        facts.append("本次未取到对应判题明细或产物清单。")
    return None


def _reasoning_cost(ases: dict) -> str:
    """Use measured counters only. Never multiply a nominal cap by a cutoff count."""
    calls = ases.get("calls")
    main = calls.get("main") if isinstance(calls, dict) else None
    stops = ases.get("reasoning_cutoffs")
    if not (type(main) is int and type(stops) is int and 0 < stops <= main):
        return ""
    fact = f"主控 {main} 次请求中，{stops} 次仅产生推理就被截断（{stops / main:.1%}）。"
    if type(ms := ases.get("reasoning_wait_ms")) is int and ms >= 0:
        fact += f"这些请求共等待 {ms / 1000:.1f} 秒。"
    if type(tokens := ases.get("reasoning_output_tokens")) is int and tokens > 0:
        fact += f"这些请求合计消耗 {tokens} 输出 Token。"
    return fact


def _trace_facts(trace: dict | None, facts: list[str]) -> str | None:
    if not trace:
        facts.append("轨迹摘要暂缺。")
        return "trace"
    ases = trace.get("ases") or {}
    if trace.get("turns") is not None:
        role = "ASES 解题阶段记录" if ases.get("opencode") == "scout" else "轨迹记录"
        facts.append(f"{role} {trace['turns']} 轮，整份日志记录工具报错 {trace.get('errors', 0)} 次。")
    if ases.get("opencode") == "scout":
        if ases.get("opencode_status") == "succeeded":
            facts.append("OpenCode 只读探查已成功完成。")
        if type(steps := ases.get("opencode_steps")) is int:
            facts.append(f"OpenCode 探查已完成 {steps} 步。")
        if ases.get("scout_handoff") in ("rounds", "time"):
            limit_name = "搜索轮数" if ases["scout_handoff"] == "rounds" else "探查用时"
            facts.append(f"{limit_name}达到收尾阈值，已要求 OpenCode 根据现有证据汇总计划。")
    if errors := trace.get("tool_errors"):
        locations = "、".join(f"#{row['n']} {row['tool']}" for row in errors)
        facts.append(f"可回放的报错事件有 {locations}。")
    config = ases.get("opencode_config")
    config_facts = {
        "default": "已从 OpenCode 默认配置读取模型服务地址。",
        "no_default_file": "没有找到 OpenCode 默认配置文件。请在答题容器内核对 HOME、XDG_CONFIG_HOME 和 OPENCODE_CONFIG_DIR。",
        "provider_not_found": "已读取 OpenCode 默认配置，但未匹配到所选 provider。请核对模型前缀和 provider 名称。",
        "no_base_url": "已读取 OpenCode 默认配置，匹配的 provider 缺少 options.baseURL。",
    }
    if isinstance(config, str) and config in config_facts:
        facts.append(config_facts[config])
    execution = execution_evidence(trace)
    measured = execution.get("ases", {})
    if trace.get("failed") is True:
        if measured.get("retrievals"):
            facts.append(f"已取回原文 {measured['retrievals']} 次。程序异常结束，无法核对最终引用。")
    else:
        if "expansions" in measured and "unused_expansions" in measured:
            facts.append(f"总指挥展开了 {measured['expansions']} 次，其中 {measured['unused_expansions']} 次没用上。")
        if "retrievals" in measured and "retrieval_hits" in measured:
            facts.append(f"取回原文 {measured['retrievals']} 次，命中 {measured['retrieval_hits']} 次。")
    if trace.get("subtype") in ("error_during_execution", "error_max_turns"):
        facts.append(f"结束事件为 {trace['subtype']}。")
    for key, label in (("duration_ms", "程序耗时"), ("duration_api_ms", "模型 API 耗时")):
        if key in execution:
            facts.append(f"{label} {execution[key]} 毫秒。")
    calls = execution.get("ases", {}).get("calls", {})
    roles = {"opencode": "OpenCode", "main": "主控", "expert": "专家", "consult": "会商"}
    if calls:
        counts = "、".join(f"{label} {calls[key]} 次" for key, label in roles.items() if key in calls)
        facts.append(f"已记录的模型调用为{counts}。")
    if "opening_regions" in measured and "opening_replies" in measured:
        facts.append(f"主控首轮前已安排 {measured['opening_regions']} 个区域只读分析，"
                     f"其中 {measured['opening_replies']} 个区域返回有效回复。")
        if "opening_evidence" in measured:
            facts.append(f"其中 {measured['opening_evidence']} 个区域提供了带已读原文地址的线索，仍需主控核实。")
        if "opening_peak" in measured:
            facts.append(f"开局专家请求在本地网关的并发峰值为 {measured['opening_peak']}。")
        if "opening_ms" in measured and "opening_tokens" in measured:
            facts.append(f"开局分析用时 {measured['opening_ms']} 毫秒，消耗 {measured['opening_tokens']} Token，已计入总量。")
    if type(total := ases.get("output_cutoffs")) is int and total > 0:
        facts.append(f"主控共有 {total} 轮输出被截断。")
        if type(n := ases.get("reasoning_cutoffs")) is int and 0 < n <= total:
            facts.append(f"其中 {n} 轮只有推理，没有生成正文或工具调用。")
            if cost := _reasoning_cost(ases):
                facts.append(cost)
        if type(focused := ases.get("focused_turns")) is int and focused > 0:
            facts.append(f"反复截断后有 {focused} 轮延续精简历史。")
        if type(limit := ases.get("extended_output")) is int and limit > 0:
            facts.append(f"曾申请将一次主控请求的输出上限提高到 {limit} Token。")
        if type(count := ases.get("resumed_after_cutoff")) is int and 0 <= count <= total:
            facts.append(f"截断后恢复到可执行动作 {count} 次。")
        if ases.get("recovery_expert") == 1:
            facts.append("ASES 在截断后自动发起了一次只读区域专家请求。")
    if type(closing := ases.get("closing_turns")) is int and closing > 0:
        facts.append(f"按用时提醒收尾 {closing} 轮。")
    for key, label in (("total_input_tokens", "输入（含缓存）"), ("output_tokens", "输出")):
        if type(value := trace.get(key)) in (int, float):
            facts.append(f"{label} {value} Token。")
    if (tools := trace_tool_calls(trace)) is not None:
        facts.append(f"记录到工具调用 {tools} 次。")
    if label := _PATCH_LABELS.get(trace.get("patch")):
        facts.append(f"当前补丁{label}。")
    if (code := execution.get("startup_code")) in _STARTUP:
        facts.append(_STARTUP[code][1])
        if code == "missing_base_url":
            facts.append("启动报错匹配 Supply OPENAI_BASE_URL, ANTHROPIC_BASE_URL or provider.options.baseURL。")
        return code
    if ases.get("timed_out"):
        facts.append("已触发最小联调的作答时限。")
        return "timeout"
    if ases.get("max_delivered_tokens") and ases.get("window") and ases.get("unmetered") == 0:
        facts.append(f"单次已交付请求的最大用量 {ases['max_delivered_tokens']} token，运行窗口 {ases['window']}。")
    if ases.get("regions") is not None and "splits" in ases:
        facts.append(f"索引划分 {ases['regions']} 个区域，递归拆分 {ases['splits']} 次。")
    usage = trace.get("abilities", {})
    if usage.get("map") or usage.get("knowledge") or usage.get("overview"):
        facts.append(f"轨迹中调用符号与关系查询 {usage.get('map', 0)} 次、地址读取 {usage.get('knowledge', 0)} 次、"
                     f"层级展开 {usage.get('overview', 0)} 次。")
    if trace.get("failed") is True:
        facts.append("程序结束事件标记执行失败。")
        if trace.get("sigterm") is True:
            facts.append("程序结束事件确认收到 SIGTERM。")
            return "sigterm"
    if ases.get("rejected"):
        facts.append(f"网关因上下文超限拒绝了 {ases['rejected']} 次请求。")
    if ases.get("opencode") == "scout" and ases.get("opencode_status") == "failed":
        if (limit := execution.get("ases", {}).get("scout_timeout_s")) and trace.get("failed") is True:
            facts.append(f"程序结束事件确认 OpenCode 只读探查达到 {limit} 秒时限。")
            if calls.get("main") == 0:
                facts.append("本轮未进入 ASES 主控解题阶段。")
            return "scout_timeout"
        facts.append("OpenCode 只读探查阶段报告失败。")
        return "scout"
    if trace.get("failed") is True and (stop := trace.get("stop_code")) in ("step_limit", "call_limit", "unusable"):
        facts.append(_STOPS[stop][1])
        if stop == "unusable":
            tail = ases.get("unusable_tail")
            if (isinstance(tail, list) and len(tail) == 8
                    and all(isinstance(item, str) and (item == "other" or item in _REPLY_CAUSES) for item in tail)
                    and tail[-1] == trace.get("last_reply", "other")):
                if tail == ["reasoning_limit"] * 8:
                    facts.append(_STOPS["reasoning_streak"][1])
                    return "reasoning_streak"
                labels = [_REPLY_CAUSES[item][0] if item != "other" else "原因未识别" for item in tail]
                facts.append("末 8 轮从早到晚依次为" + "、".join(labels) + "。")
            else:
                facts.append("未取得完整的逐轮原因，不能从末轮报错推断前 7 轮。")
        if stop == "unusable" and isinstance(last := trace.get("last_reply"), str) and last in _REPLY_CAUSES:
            stop += "_" + last
            facts.append(_STOPS[stop][1])
            if last == "gateway" and type(status := trace.get("last_http_status")) is int and 400 <= status <= 599:
                facts.append(f"最后一轮网关返回 HTTP {status}。")
        return stop
    if ases.get("rejected"):
        return "window"
    if trace.get("failed") is True:
        if ases.get("opencode") == "scout" and ases.get("opencode_status") == "succeeded":
            return "after_scout"
        return "execution"
    experts, consult = usage.get("experts", 0), usage.get("consult", 0)
    if experts or consult or usage.get("board"):
        facts.append(f"已读轨迹中，区域提问 {experts} 次，会商 {consult} 次，黑板操作 {usage.get('board', 0)} 次，"
                     f"核实或反驳 {usage.get('verify', 0)} 次。")
    if trace.get("errors") and trace.get("turns") is None:
        facts.append(f"轨迹记录工具报错 {trace['errors']} 次。")
    sent, kept = ases.get("expert_claims"), ases.get("retained_claims")
    board, checked = ases.get("board_claims"), ases.get("reviewed_claims")
    recorded = sent and kept is not None and kept <= sent
    reviewed = board and checked is not None and checked <= board
    if recorded:
        facts.append(f"最终上下文中可匹配到专家发出陈述的 {kept}/{sent}。")
    if reviewed:
        facts.append(f"黑板上已核实或反驳的条目为 {checked}/{board}。")
    if recorded and kept < sent:
        return "handoff"
    if reviewed and checked < board and "verify" in ases.get("abilities", []):
        return "review_claims"
    return "tools" if trace.get("errors") else None


def _evidence(case: dict, configs: list[dict], ident: str, client: EvalPlatform | None) -> tuple[dict, str]:
    attempt = case["attempt"]
    summary = case["trace"] or {}
    error = execution_failed(attempt, summary)
    passed = graded_result(attempt)
    planned = configs[case["arm"]]
    current = planned["abilities"]
    native = planned.get("opencode") == "native"
    facts = []
    if case["smoke"]:
        facts.append("同题同轮，计划运行原生 OpenCode · 1M。" if native else "同题同轮，计划运行 ASES · 200K。")
        if (seconds := _resources(attempt, summary)["seconds"]) is not None:
            facts.append(f"平台记录时长 {seconds:g} 秒，计时范围与程序日志不同。")
    facts.append("平台标记执行错误，缺少有效判分。" if attempt.get("status") == "error" else
                 "平台将本次运行标记为失败。" if attempt.get("status") == "failed" else
                 "平台判题通过。" if passed else "平台判题未通过。")
    if not native:
        active = "、".join(label for name, label in _LABELS.items() if name in current)
        facts.append(f"本组计划启用 {active}。" if active else "本组计划只用基础工具。")
    for key, index in sorted(case["peers"], key=lambda peer: peer[0] != "north")[:2]:
        if native and key == "north":
            facts.append("同题同轮，计划窗口为 200K 的 ASES 组通过。")
        elif key in ("north", "system"):
            window = "1M" if key == "north" else "200K"
            facts.append(f"同题同轮，计划窗口为 {window} 的原生 OpenCode 对照组通过。")
        else:
            enabled = configs[index]["abilities"]
            if enabled is None:
                continue
            changes = [("开启" if name in enabled else "关闭") + label
                       for name, label in _LABELS.items() if (name in current) != (name in enabled)]
            if changes:
                facts.append(f"同题同轮，{'、'.join(changes)} 的对照组通过。")
    code = attempt.get("agent_exit")
    if type(code) is int:
        facts.append(f"agent_exit 为 {code}。")
    if case["smoke"] and passed and error:
        facts.append("程序异常结束，平台仍将本次作答判为通过。请分别看待判题结果和程序退出状态。")
    trace = _trace_facts(case["trace"], facts)
    detail = _detail(client, case, facts) if client and not error and not passed else None
    checks = []
    issues = {trace, detail}
    if error:
        issues.add("execution")
        meta = attempt.get("meta")
        if isinstance(meta, dict) and isinstance(tag := meta.get("failure"), str) and tag in _PLATFORM_FAILURES:
            facts.append(f"平台标记为{_PLATFORM_FAILURES[tag]}（meta.failure={tag}）。")
            if tag in _PLATFORM_CHECKS:
                issues.add("platform_" + tag)
        if summary.get("failed") is False:
            facts.append(_RULES["exit_mismatch"][1])
            issues.add("exit_mismatch")
        if type(code) is int and code == 124:
            issues.add("exit_124")
        if trace == "sigterm" and "platform_timeout" in issues:
            issues.add("timeout_sigterm")
            if client and case["smoke"] and case["single"] and case["evaluation_id"]:
                checks.append(runner_fact(client, case["evaluation_id"]))
                facts.extend(checks)
        if case["smoke"] and not summary:
            read = case["read"]
            if message := _LOG_FACTS.get(read.get("code")):
                facts.append(message)
            if label := _PATCH_LABELS.get(read.get("patch")):
                facts.append(f"当前补丁{label}。")
            facts.append("仅凭缺少轨迹无法判断程序是否启动、是否调用模型或使用工具。")
            issues.add("no_log")
            if "exit_124" in issues and client and case["evaluation_id"] and case["attempt_id"]:
                checks.append(_rounds_fact(client, case["evaluation_id"], case["attempt_id"]))
                if case["single"]:
                    checks.append(runner_fact(client, case["evaluation_id"]))
                facts.extend(checks)
    issue = next((key for key in _RULES if key in issues), "review")
    evidence = {key: case[key] for key in ("arm", "task", "rep", "evaluation_id", "attempt_id")}
    evidence.update(id=ident, facts=facts, status=attempt.get("status"), passed=passed, execution_failed=error)
    if issue == "timeout_sigterm" and (cost := _reasoning_cost(summary.get("ases") or {})):
        evidence["reasoning_cost"] = cost
    if issue == "step_limit":
        steps = _step_facts(summary)
        facts.extend(item for item in steps if item not in facts)
        evidence["step_detail"] = "".join(steps)
    if case["smoke"] and not summary and error:
        evidence["no_trace"] = True
    if checks:
        evidence["recording_checks"] = checks
    return evidence, issue


def _inferhub(path: str, payload: dict | None = None) -> dict:
    # Use only the local proxy. Ignore environment proxy settings and HTTP redirects.
    conn = HTTPConnection("127.0.0.1", 8787, timeout=45 if payload else 5)
    headers = {"Content-Type": "application/json"}
    if payload:
        headers["Accept"] = "text/event-stream"
    if path == "/v1/messages":
        headers["anthropic-version"] = "2023-06-01"
    try:
        conn.request("POST" if payload else "GET", path, body=encode_request(payload) if payload else None,
                     headers=headers)
        return read_response(conn.getresponse(), path)
    except TimeoutError:
        raise _AnalysisError(f"InferHub {path} 请求超时。") from None
    except (OSError, HTTPException):
        raise _AnalysisError(f"无法连接本机 InferHub {path} 或连接中断，请检查代理是否已启动。") from None
    finally:
        conn.close()


class _OutputLimit(_AnalysisError):
    def __init__(self, route: str, limit: int, text: str | None, reasoning: bool):
        self.route = route
        if text and strip_thinking(text).strip():
            detail = "收到的正文已丢弃"
        elif reasoning or (text and text.lstrip().lower().startswith("<think>")):
            detail = "只收到推理片段，未收到正文"
        else:
            detail = "未收到正文"
        super().__init__(f"InferHub {route} 返回输出截断标记（请求上限 {limit:,} Token），{detail}。")


def _completion(model: str, instructions: str, data: str, retry_route: str = "") -> tuple[str, str]:
    chat = "/v1/chat/completions"
    messages = "/v1/messages"
    limit = _REVIEW_RETRY_OUTPUT if retry_route else _REVIEW_OUTPUT
    common = {"model": model, "temperature": 0, "max_tokens": limit, "stream": True}
    user = {"role": "user", "content": data}

    def request(route: str) -> dict:
        if route == messages:
            return _inferhub(route, {**common, "system": instructions, "messages": [user]})
        return _inferhub(route, {**common, "messages": [{"role": "system", "content": instructions}, user]})

    # After a length stop, retry only the route that actually produced the response.
    route = retry_route or chat
    try:
        response = request(route)
    except _RouteError as first:
        if retry_route:
            raise
        route = messages
        try:
            response = request(route)
        except _AnalysisError as second:
            raise _AnalysisError(f"{first}{second}请在本机代理核对所选模型和请求转发记录。") from None
    reasoning = response.get("saw_reasoning") is True
    if route == messages:
        reason = response.get("stop_reason")
        blocks = [b for b in response.get("content") or [] if isinstance(b, dict)]
        reasoning |= any(b.get("type") == "thinking" and b.get("thinking") for b in blocks)
        text = "".join(b["text"] for b in blocks if b.get("type") == "text")
    else:
        choice = response["choices"][0]
        reason = choice.get("finish_reason")
        message = choice.get("message") or {}
        reasoning |= bool(message.get("reasoning_content") or message.get("reasoning"))
        text = message.get("content")
    if reason in ("length", "max_tokens"):
        raise _OutputLimit(route, limit, text, reasoning)
    if not text:
        raise _AnalysisError(f"InferHub {route} 未返回分析正文，请核对模型输出格式。")
    return route, text


def valid_analysis_model(name: object) -> bool:
    return (isinstance(name, str) and bool(_MODEL.fullmatch(name)) and "://" not in name
            and not re.search(r"embed|rerank", name, re.I))


def analysis_models() -> list[str]:
    """Use the same local model catalog for explicit selection and automatic review."""
    try:
        raw = _inferhub("/v1/models")
    except _AnalysisError:
        raise
    except TimeoutError:
        raise _AnalysisError("InferHub /v1/models 请求超时。") from None
    except (OSError, HTTPException):
        raise _AnalysisError("无法连接本机 InferHub（127.0.0.1:8787），请检查代理是否已启动。") from None
    except (ValueError, RecursionError):
        raise _AnalysisError("InferHub /v1/models 没有返回有效的 JSON。") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("data"), list):
        raise _AnalysisError("InferHub /v1/models 返回的模型列表格式有误。")
    models = list(dict.fromkeys(row["id"] for row in raw["data"]
                               if isinstance(row, dict) and valid_analysis_model(row.get("id"))))
    if not models:
        raise _AnalysisError("InferHub 没有可用的分析模型。")
    return models


def _infer(evidence: list[dict], model: str, retry_route: str = "") -> tuple[str, str, list[dict]]:
    if not valid_analysis_model(model):
        raise _AnalysisError("InferHub 分析模型 ID 无效，请选择对话模型。")
    # Only the fixed vocabulary and numeric counters above enter the prompt. Keep task
    # names, endpoint/attempt identifiers, tests, tool arguments, and source on this host.
    observations = {row["id"]: row["facts"] for row in evidence}
    instructions = (
        '请用中文逐组分析编程助手的做题记录。先定位最早有证据的失败环节（启动配置、模型请求、工具、补丁、判题），'
        '再区分已知原因和待验证假设。已确认的启动错误优先，未发起模型请求时不得归因于题目、提示词、窗口或模型能力。'
        '平台时长与程序及 API 耗时口径不同。没有记录不等于零。两组耗时接近或用量为零不能证明同因。'
        '平台判题与程序退出分别报告。若平台判题通过但程序异常结束，保留通过结论并单列退出原因。'
        '退出码 124 只能提示可能有外层超时，不能推断具体限时或中止阶段。缺少做题日志时优先核查执行器与归档记录。'
        '仅在各组均有直接证据时合并原因。通过时说明已验证的环节与未覆盖项，不要推断有故障或性能提升。'
        '同题同轮要结合两组证据，分别解释调用次数、平均用量、非缓存输入、输出、并行开销与截止条件。'
        '不要把缓存量当成账单，不能将并发 API 累计时长当作程序时长。即使通过也要分析高成本路径。'
        '逐条按影响排序，指出支持数字、反证或缺失信息。先解释可执行动作在哪里中断，再提单变量实验、验收指标和回退条件。'
        '工程故障、窗口计量与七项核心竞争力分开判断。功能没有调用不能当作失效。单题不推断整体能力。'
        '如有优化候选，优先为影响最大的候选给出方案。optimization_id 只可选对应证据列出的候选编号。'
        '沿用输入中的竞争力和代码归属，明确只改哪个机制、对照组、预期方向、质量风险和何时回退。'
        '若现有证据不能支持改动，则优先说明要补的观测。不要编造技术名、代码路径、测量值或节省比例。'
        '只输出 JSON 对象 {"findings":[{"title":"环节","optimization_id":"候选编号或空字符串","hypothesis":"待验证假设",'
        '"suggestion":"下一轮只改一个因素的实验与观测指标","countercheck":"能推翻该归因的证据或缺失测量",'
        '"evidence_ids":["E1"]}]}，最多 4 项。'
        '每项引用输入中直接支持该假设的证据编号。轨迹计数不代表通信内容或成功率，相关性不能证明原因。'
        '仅基于给定事实，证据不足时写明缺少什么。不得猜测代码、题意、具体模型或失败用例内容。'
        '提出可在独立开发题上验证的通用改进，避免针对判题答案调参。')
    if retry_route:
        instructions += (
            '上次输出达到上限。请从给定证据重新生成完整 JSON，只保留影响最大的 1 至 2 项，每项最多 200 个汉字。'
            '保留证据编号、关键数字、对应优化候选、验证指标和回退条件。不要复述输入，不写前言或代码块。')
    route, content = _completion(model, instructions, json.dumps(observations, ensure_ascii=False), retry_route)
    if not isinstance(content, str):
        raise ValueError
    text = strip_thinking(content).strip().removeprefix("```json").removesuffix("```").strip()
    rows = json_object(text.encode())["findings"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 4:
        raise ValueError
    findings = []
    for row in rows:
        ids = row["evidence_ids"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= _SAMPLE or any(i not in observations for i in ids):
            raise _AnalysisError("InferHub 返回的证据编号无法核对。")
        finding = {"evidence_ids": list(dict.fromkeys(ids))}
        candidate = row.get("optimization_id")
        if isinstance(candidate, str) and candidate and any(
                fact.startswith(f"优化候选 {candidate} · ") for i in ids for fact in observations[i]):
            finding["optimization_id"] = candidate
            check = row.get("countercheck")
            if isinstance(check, str) and 0 < len(check.strip()) <= 500:
                finding["countercheck"] = _REDACT.text(check.strip().encode("utf-8", errors="replace").decode())
        for field in ("title", "hypothesis", "suggestion"):
            value = row[field]
            if not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise ValueError
            finding[field] = _REDACT.text(value.strip().encode("utf-8", errors="replace").decode())
        findings.append(finding)
    return model, route, findings


def legacy_fact(fact: str) -> str:
    return {"该次 ASES 已通过判题。": "平台判题通过。", "该次 ASES 未通过。": "平台判题未通过。"}.get(fact, fact)


def reconcile_smoke_grades(report: dict, *, captured: int | None = None) -> None:
    """Separate passed attempts with execution warnings, including in saved reports."""
    evidence = report.get("evidence", [])
    warnings = {row["id"] for row in evidence if row.get("passed") is True and row.get("execution_failed")}
    failed = sum(row.get("passed") is not True for row in evidence)
    if not warnings or report.get("total_failures") == failed:
        return
    coverage = f"、{captured}/2 组轨迹摘要" if captured is not None else ""
    summary = (f"单题联调取得 {len(evidence)}/2 组平台记录{coverage}。"
               f"平台判题通过 {len(evidence) - failed} 组，其中 {len(warnings)} 组程序异常结束。")
    if failed:
        summary += f"另有 {failed} 组未通过或未取得判分。"
    report.update(total_failures=failed, summary=summary)
    for finding in report.get("findings", []):
        ids = finding.get("evidence_ids")
        if not ids or not warnings.issuperset(ids) or not finding.get("confirmed"):
            continue
        if finding["title"] == _STOPS["step_limit"][0]:
            finding["suggestion"] = "检查主控为何未在步数上限前调用 done。已通过的判题结果保留，无需重新判题。"
        finding["title"] = "判题通过 · " + finding["title"]
        finding["hypothesis"] = "平台已判本次作答通过。" + finding["hypothesis"]


def delivery_issue() -> dict:
    return {"source": "rules", "model": "", "summary": "执行器取包异常，无法确认本轮使用了上传的程序。成绩已排除。",
            "note": "请核对版本库的 cli_package 记录与执行器的下载来源。无需调整模型或题目。",
            "total_failures": None, "evidence": [], "findings": []}


def diagnose(plan: dict, arms: list[dict], traces: dict, *, metrics: dict, client: EvalPlatform | None = None,
             inferhub: bool = False, model: str = "") -> dict:
    """Generate an offline report first, optionally augmenting it on the portal machine."""
    if plan.get("formal"):
        return {"source": "rules", "model": "", "summary": "正式验收仅汇总指标。", "note": "",
                "total_failures": None, "evidence": [], "findings": []}
    if metrics.get("check", {}).get("runner_fault"):
        return delivery_issue()
    if metrics.get("check", {}).get("preflight_blocked"):
        return {"source": "rules", "model": "", "summary": "程序未通过下发前检查，未提交评测。",
                "note": "请查看取包检查。没有本轮作答可供分析。", "total_failures": None, "evidence": [], "findings": []}
    cases, total = _sample(plan, arms, metrics, traces)
    evidence, groups = [], defaultdict(list)
    for index, case in enumerate(cases):
        row, issue = _evidence(case, plan["arms"], f"E{index + 1}", client if index < _DETAILS else None)
        evidence.append(row)
        if row["passed"] is not True or row["execution_failed"]:
            groups[issue].append(row["id"])
    findings = []
    for issue, ids in groups.items():
        title, hypothesis, suggestion = _RULES[issue]
        confirmed = (issue in _STARTUP or issue in _STOPS or issue in _PLATFORM_STOPS
                     or issue in ("scout_timeout", "sigterm", "timeout_sigterm", "exit_mismatch"))
        if issue == "timeout_sigterm" and len(ids) == 1:
            hypothesis += next(row.get("reasoning_cost", "") for row in evidence if row["id"] == ids[0])
        if issue == "step_limit" and len(ids) == 1:
            hypothesis += next(row.get("step_detail", "") for row in evidence if row["id"] == ids[0])
        findings.append({"title": title, "hypothesis": hypothesis, "suggestion": suggestion, "evidence_ids": ids,
                         "confirmed": confirmed})
    summary = (f"ASES 各组共 {total} 次未通过或执行出错，选取 {len(cases)} 次，另有 {total - len(cases)} 次未展开。"
               if cases else "尚无可分析的 ASES 失败记录。")
    if plan.get("key") == "smoke":
        total = sum(map(len, groups.values()))
        captured = sum(bool(case["trace"]) for case in cases)
        summary = f"单题联调取得 {len(evidence)}/2 组平台记录、{captured}/2 组轨迹摘要。{total} 组未通过或执行出错。"
    if check := metrics.get("check"):
        total = sum(row["passed"] is not True for row in evidence)
        summary = ("本题判题通过。" if check["passed"] else "本题判题未通过。" if check["graded"]
                   else "未收到可核实的判题结果。") + "单次联调只检查流程，不比较解题能力。"
        if evidence:
            facts = evidence[0]["facts"]
            if check["patch"] == "nonempty":
                facts.append("平台记录到本次非空补丁。")
            if check["agent_ok"]:
                facts.append("已核实 OpenCode 只读探查、ASES 主控调用和 200K 窗口记录。")
            else:
                facts.append("缺少完整的执行证据，判题结果不能归因于 ASES 或某项能力。")
            if check["simulated"]:
                facts.append("本次为模拟数据，不能据此判断真实平台能否运行。")
    result = {"source": "rules", "model": "", "summary": summary, "total_failures": total,
              "evidence": evidence, "findings": findings, "note": "根据执行记录在本机分析。"}
    if plan.get("key") == "smoke":
        reconcile_smoke_grades(result, captured=captured)
        if any(len(ids) == 2 and code in _STARTUP for code, ids in groups.items()):
            result["summary"] += "两组日志均确认同一启动错误，请先查共用的执行器配置。"
        elif any(row["execution_failed"] and row["passed"] is not True for row in evidence):
            result["summary"] += "请分别核对两组的执行记录，执行失败不能用来判断解题能力。"
    if plan.get("key") and any(arm.get("rounds") for arm in arms):
        profile = eval_performance.build(plan, arms, traces, evidence, client)
        if profile["panels"]:
            result["performance"] = profile
    if inferhub and evidence:
        retry_note = ""
        try:
            model = model or analysis_models()[0]
            if valid_analysis_model(model):
                result["attempted_model"] = model
            try:
                selected, route, generated = _infer(evidence, model)
            except _OutputLimit as first:
                retry_note = f"{first}已按 {_REVIEW_RETRY_OUTPUT:,} Token 上限用同一模型精简重试一次。"
                selected, route, generated = _infer(evidence, model, first.route)
        except _AnalysisError as exc:
            result["model_error"] = str(exc)
        except TimeoutError:
            result["model_error"] = "本机 InferHub 分析请求超时，请检查服务负载或更换模型。"
        except (OSError, HTTPException):
            result["model_error"] = "无法连接本机 InferHub 或连接中断，请检查代理是否已启动。"
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
            result["model_error"] = "InferHub 返回的分析内容格式不符合要求，请选择支持 JSON 输出的对话模型。"
        else:
            # A model hypothesis must never overwrite a confirmed execution error.
            for panel in result.get("performance", {}).get("panels", []):
                for action in panel["actions"]:
                    ident = next((r.get("evidence") for r in panel["rows"] if r["index"] == action["index"]), None)
                    match = next((g for g in generated if g.get("optimization_id") == action["id"]
                                  and ident in g["evidence_ids"]), None)
                    if match:
                        action["hypothesis"] = match["hypothesis"]
                        action["experiment"] = match["suggestion"]
                        if "countercheck" in match:
                            action["countercheck"] = match["countercheck"]
            confirmed = [item for item in findings if item["confirmed"]]
            known = {key for item in confirmed for key in item["evidence_ids"]}
            suggestions = [item for item in generated if known.isdisjoint(item["evidence_ids"])]
            covered = {key for item in suggestions for key in item["evidence_ids"]}
            missing = [item for item in findings if not item["confirmed"] and covered.isdisjoint(item["evidence_ids"])]
            result.update(source="inferhub", model=selected, route=route,
                          findings=confirmed + suggestions + (missing if plan.get("key") == "smoke" else []),
                          note="已确认的错误来自执行日志，模型提出的假设需另行验证。" if confirmed else "模型提出的假设需另行验证。")
        if result.get("model_error"):
            result["model_error"] = retry_note + result["model_error"]
            result["note"] = f"事后分析未完成。{result['model_error']}已采用本机规则。此错误不影响做题或判题。"
        elif retry_note:
            result["note"] = retry_note + "重试成功。" + result["note"]
    elif inferhub:
        result["note"] = "本次没有可供模型分析的证据，请先核对答题记录和判题结果。"
    if profile := result.get("performance"):
        profile["iteration"] = eval_iteration.summarize(profile)
    return result
