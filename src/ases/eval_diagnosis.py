"""Explain a bounded sample of completed ASES attempts, with traceable evidence."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from http.client import HTTPConnection, HTTPException

from ases import eval_experiments, eval_observability
from ases.eval_metrics import graded_result, matching_attempts
from ases.eval_platform import EvalPlatform, EvalPlatformError
from ases.eval_tools import ACTIONS
from ases.gateway.chat import encode_request, json_object, strip_thinking
from ases.privacy import SecretRedactor

_SAMPLE = 8
_DETAILS = 3
_RESPONSE_BYTES = 256 * 1024
_MODEL = re.compile(r"\w[\w./@+:-]{0,255}")
_REDACT = SecretRedactor(None, credential_fields=True)
_TOOL_NAMES = {*ACTIONS, "list_regions", "opencode_read", "opencode_glob", "opencode_grep"}
_LABELS = {row["id"]: row["title"] for row in eval_experiments.options()["focus"]}
_RULES = {
    "timeout": ("联调时间已用完", "本次在限定时间内未完成。", "核对最后一次模型请求和工具调用耗时，再决定是否用标准时限复测。"),
    "scout": ("OpenCode 探查失败", "只读探查阶段可能没有交付可用计划。", "先核对探查退出状态、工具记录与模型回执，再复测探查完成率和同题通过率。"),
    "window": ("上下文超窗", "请求被拒后，压缩上下文时可能漏掉关键证据。", "核对首次超窗前后的原文地址，在相同窗口下只调整保留策略，比较超窗次数与同题通过率。"),
    "execution": ("执行异常", "程序可能在提交可判分的修改前退出。", "先核对退出码与末轮日志，再固定版本和模型复跑，单独统计异常退出率。"),
    "patch": ("空补丁", "修改可能没有进入平台采集的差异。", "核对工作树中新增和已跟踪文件的差异，复跑后比较空补丁率与通过率。"),
    "handoff": ("专家陈述未全部保留", "最终上下文可能遗漏了与修改相关的专家陈述。", "按原文地址核对未保留的陈述，在开发题上只改变交接保留策略，比较陈述保留率与同题成功率。"),
    "review_claims": ("黑板条目尚未复核", "部分与修改相关的黑板条目可能缺少核实。", "先核对这些条目是否被用于修改，再在开发题上只切换复核，比较复核覆盖率与同题成功率。"),
    "tools": ("工具调用报错", "工具报错后，下一轮可能没有恢复所需的上下文。", "检查首个报错及下一步操作，单独改变重试策略，比较同题工具错误数与通过率。"),
    "test": ("判题用例未通过", "修改可能只覆盖了部分行为。", "对照失败用例和最后一次修改，在独立开发题上加做针对性验证，比较同题通过率。"),
    "trace": ("缺少轨迹", "当前材料只能定位到未通过的记录。", "先补取答题日志和判题明细，确认模型、工具和退出状态后再判断原因。"),
    "review": ("需要回放", "现有摘要不足以确定失败环节。", "对照同题成功轨迹，定位首次操作分歧，再在开发集只改一个因素复测。"),
}


def trace_markers(trace: dict) -> dict:
    """Persist up to three event pointers, without tool arguments or results."""
    errors = []
    for event in trace.get("events", []):
        if event["kind"] != "tool" or not event["error"]:
            continue
        name = event["tool"]
        errors.append({"n": event["n"], "tool": name if name in _TOOL_NAMES else "其他工具"})
        if len(errors) == 3:
            break
    return {"tool_errors": errors} if errors else {}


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
    winners = _winners(metrics)
    cases = []
    for index, arm in enumerate(arms):
        planned = plan["arms"][index]
        if planned.get("abilities") is None or planned.get("opencode") == "native":
            continue
        full = planned["key"] == "full"
        for (task, rep), (row, attempt) in matching_attempts(plan, arm).items():
            if (graded_result(attempt) is not False and attempt.get("status") != "error"
                    and not (plan.get("key") == "quick" and graded_result(attempt) is True)):
                continue
            aid = eval_observability.attempt_id(attempt)
            peers = winners[index, task, rep, aid]
            trace = traces.get(arm["id"], {}).get((rep, aid))
            priority = (not any(key == "north" for key, _ in peers), not peers, not full, trace is None)
            cases.append({"arm": index, "task": task, "rep": rep, "evaluation_id": row.get("evaluation_id"),
                          "attempt_id": aid, "attempt": attempt, "trace": trace, "peers": peers, "priority": priority})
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
                indices = "、".join(map(str, failed[:3]))
                facts.append(f"判题明细共 {len(tests)} 条，{len(failed)} 条失败，可核对第 {indices} 条。")
                return "test"
    except (EvalPlatformError, OSError):
        facts.append("本次未取到对应判题明细或产物清单。")
    return None


def _trace_facts(trace: dict | None, facts: list[str]) -> str | None:
    if not trace:
        facts.append("轨迹摘要暂缺。")
        return "trace"
    if trace.get("turns") is not None:
        facts.append(f"轨迹记录 {trace['turns']} 轮，工具报错 {trace.get('errors', 0)} 次。")
    if errors := trace.get("tool_errors"):
        locations = "、".join(f"#{row['n']} {row['tool']}" for row in errors)
        facts.append(f"可回放的报错事件有 {locations}。")
    ases = trace.get("ases") or {}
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
    if ases.get("rejected"):
        facts.append(f"网关因上下文超限拒绝了 {ases['rejected']} 次请求。")
    if ases.get("opencode") == "scout" and ases.get("opencode_status") == "failed":
        facts.append("OpenCode 只读探查阶段报告失败。")
        return "scout"
    if ases.get("rejected"):
        return "window"
    if trace.get("failed") is True:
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
    error = attempt.get("status") == "error"
    passed = graded_result(attempt)
    facts = ["平台标记执行错误，缺少有效判分。" if error else
             "平台判题通过。" if passed else "平台判题未通过。"]
    current = configs[case["arm"]]["abilities"]
    active = "、".join(label for name, label in _LABELS.items() if name in current)
    facts.append(f"本组计划启用 {active}。" if active else "本组计划只用基础工具。")
    for key, index in sorted(case["peers"], key=lambda peer: peer[0] != "north")[:2]:
        if key in ("north", "system"):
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
    if type(code) is int and code:
        error = True
        facts.append(f"agent_exit 为 {code}。")
    trace = _trace_facts(case["trace"], facts)
    detail = _detail(client, case, facts) if client and not error and not passed else None
    issues = {trace, detail}
    if error:
        issues.add("execution")
    issue = next((key for key in _RULES if key in issues), "review")
    evidence = {key: case[key] for key in ("arm", "task", "rep", "evaluation_id", "attempt_id")}
    evidence.update(id=ident, facts=facts, status=attempt.get("status"), passed=graded_result(attempt))
    return evidence, issue


class _AnalysisError(ValueError):
    """Only fixed diagnostic messages may be surfaced to the user."""


def _inferhub(path: str, payload: dict | None = None) -> dict:
    # Use only the local proxy. Ignore environment proxy settings and HTTP redirects.
    conn = HTTPConnection("127.0.0.1", 8787, timeout=45 if payload else 5)
    try:
        conn.request("POST" if payload else "GET", path, body=encode_request(payload) if payload else None,
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise _AnalysisError(f"InferHub {path} 返回 HTTP {response.status}。")
        body = response.read(_RESPONSE_BYTES + 1)
        if len(body) > _RESPONSE_BYTES:
            raise _AnalysisError("InferHub 响应超过读取上限。")
        return json_object(body)
    finally:
        conn.close()


def _infer(evidence: list[dict], model: str) -> tuple[str, list[dict]]:
    if not model:
        rows = _inferhub("/v1/models").get("data")
        if not isinstance(rows, list):
            raise ValueError
        model = next((name for row in rows if isinstance(row, dict) and isinstance(name := row.get("id"), str)
                      and _MODEL.fullmatch(name) and not re.search(r"embed|rerank", name, re.I)), "")
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        raise _AnalysisError("InferHub 没有可用的分析模型。")
    # Only the fixed vocabulary and numeric counters above enter the prompt. Keep task
    # names, endpoint/attempt identifiers, tests, tool arguments, and source on this host.
    observations = {row["id"]: row["facts"] for row in evidence}
    instructions = (
        '请用中文分析 ASES 做题记录。通过时说明已验证的环节与未覆盖项，不要推断有故障或性能提升。'
        '只输出 JSON 对象 {"findings":[{"title":"环节","hypothesis":"待验证假设",'
        '"suggestion":"下一轮只改一个因素的实验与观测指标","evidence_ids":["E1"]}]}，最多 4 项。'
        '每项引用输入中直接支持该假设的证据编号。轨迹计数不代表通信内容或成功率，相关性不能证明原因。'
        '仅基于给定事实，证据不足时写明缺少什么。不得猜测代码、题意、具体模型或失败用例内容。'
        '提出可在独立开发题上验证的通用改进，避免针对判题答案调参。')
    response = _inferhub("/v1/chat/completions", {"model": model, "temperature": 0, "max_tokens": 1800,
                       "stream": False, "messages": [{"role": "system", "content": instructions},
                                                      {"role": "user", "content": json.dumps(observations, ensure_ascii=False)}]})
    content = response["choices"][0]["message"]["content"]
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
        for field in ("title", "hypothesis", "suggestion"):
            value = row[field]
            if not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise ValueError
            finding[field] = _REDACT.text(value.strip().encode("utf-8", errors="replace").decode())
        findings.append(finding)
    return model, findings


def legacy_fact(fact: str) -> str:
    return {"该次 ASES 已通过判题。": "平台判题通过。", "该次 ASES 未通过。": "平台判题未通过。"}.get(fact, fact)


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
        if row["passed"] is not True:
            groups[issue].append(row["id"])
    findings = []
    for issue, ids in groups.items():
        title, hypothesis, suggestion = _RULES[issue]
        findings.append({"title": title, "hypothesis": hypothesis, "suggestion": suggestion, "evidence_ids": ids})
    summary = (f"ASES 各组共 {total} 次未通过或执行出错，选取 {len(cases)} 次，另有 {total - len(cases)} 次未展开。"
               if cases else "尚无可分析的 ASES 失败记录。")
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
              "evidence": evidence, "findings": findings, "note": "基于本机规则生成，假设需另行验证。"}
    if inferhub and evidence:
        try:
            selected, generated = _infer(evidence, model)
        except _AnalysisError as exc:
            result["note"] = f"{exc}已采用本机规则。"
        except (OSError, HTTPException):
            result["note"] = "无法连接本机 InferHub 或读取超时。已采用本机规则。"
        except (ValueError, KeyError, IndexError, TypeError, RecursionError):
            result["note"] = "InferHub 返回的分析内容格式不符合要求。已采用本机规则。"
        else:
            result.update(source="inferhub", model=selected, findings=generated, note="模型提出的假设需另行验证。")
    return result
