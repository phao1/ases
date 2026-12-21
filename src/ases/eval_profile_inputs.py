"""Attempt-local evidence for the post-run review. No model messages are persisted."""

from __future__ import annotations

import re

from ases import eval_observability as obs
from ases import eval_recordings as recordings
from ases.eval_platform import EvalPlatform

_GROUPS = {"failtopass": "f2p", "f2p": "f2p", "passtopass": "p2p", "p2p": "p2p"}


def _current(value: object, eid: int, aid: str) -> bool:
    return isinstance(value, dict) and not obs._flag(value.get("historical")) and (
        str(value.get("attempt_id", aid)) == aid and str(value.get("evaluation_id", eid)) == str(eid))


def _count(n: object) -> int | None:
    if isinstance(n, list):
        return len(n)
    if type(n) is int and 0 <= n < 2**53:
        return n
    return None


def _score(value: object) -> list[int] | None:
    if isinstance(value, str) and re.fullmatch(r"\d{1,9}/\d{1,9}", value):
        value = dict(zip(("passed", "total"), map(int, value.split("/"))))
    if isinstance(value, dict):
        passed = _count(value.get("passed", value.get("success")))
        failed = _count(value.get("failed", value.get("failure")))
        total = _count(value.get("total"))
        if passed is None and total is not None and failed is not None:
            passed = total - failed
        if total is None and passed is not None and failed is not None:
            total = passed + failed
        if (passed is not None and total and 0 <= passed <= total and
                (failed is None or passed + failed == total)):
            return [passed, total]
    return None


def scores(data: object, eid: int, aid: str, depth: int = 0, *, task: str = "") -> dict:
    """Only named test buckets count. A list of expected tests alone gives no pass count."""
    if depth > 4:
        return {}
    data = recordings._decode(data)
    if isinstance(data, list):
        groups: dict[str, list] = {}
        for row in data:
            if not _current(row, eid, aid):
                return {}
            group = next((_GROUPS[tag] for k in ("group", "category", "test_type", "type", "kind", "suite")
                          if isinstance(row.get(k), str)
                          and (tag := re.sub("[^a-z0-9]", "", row[k].lower())) in _GROUPS), None)
            if group:
                groups.setdefault(group, []).append(obs._tests([row])[0]["passed"])
        return {k: [sum(v), len(v)] for k, v in groups.items() if None not in v}
    if not _current(data, eid, aid):
        return {}
    found = {}
    for key, value in data.items():
        tag = re.sub("[^a-z0-9]", "", key.lower())
        if tag in _GROUPS and (score := _score(value)):
            found[_GROUPS[tag]] = score
    for key in ("f2p", "p2p"):
        if score := _score({k: data.get(f"{key}_{k}") for k in ("passed", "failed", "total")}):
            found[key] = score
    for key in ("tests_status", "test_status", "grade", "report", "result", "tests", "metrics", "data", task):
        if key and key in data:
            found.update(scores(data[key], eid, aid, depth + 1, task=task))
    return found


def grade_verdict(value: object, eid: int, aid: str, task: str) -> bool | None:
    """Cross-check the explicitly reported verdict without changing the platform's grade."""
    for _ in range(5):
        value = recordings._decode(value)
        if not _current(value, eid, aid):
            break
        for name in ("RESOLVED", "resolved"):
            if (flag := obs._flag(value.get(name))) is not None:
                return flag
        wrappers = [k for k in (task, "grade", "report", "result", "data") if k and k in value]
        if len(wrappers) != 1:
            break
        value = value[wrappers[0]]
    return None


def _action(tool: object, args: object) -> str | None:
    if tool in ("Edit", "Write", "apply_patch", "replace", "write", "edit"):
        return "edit"
    if tool in ("Bash", "bash") and isinstance(args, dict) and isinstance(cmd := args.get("command"), str):
        if re.match(r"^\s*(?:go test|pytest|python3? -m pytest|npm test|cargo test)\b", cmd):
            return "test"
        if re.match(r"^\s*git commit\b", cmd):
            return "commit"
    return None


def inspect_turns(data: object, eid: int, aid: str) -> dict:
    for _ in range(4):
        data = recordings._decode(data)
        if isinstance(data, list):
            break
        if not _current(data, eid, aid) or "error" in data:
            return {}
        keys = [k for k in recordings._WRAPPERS if k in data]
        if len(keys) != 1:
            return {}
        data = data[keys[0]]
    if not isinstance(data, list) or not data:
        return {}
    metered = requests = responses = 0
    cutoffs, reasoning = [], []
    last_action = {}
    for pos, row in enumerate(data, 1):
        if not _current(row, eid, aid):
            return {}
        requests += int(bool(recordings._request(row)))
        response = recordings._decode(row.get("response", row.get("response_body", row.get("resp"))))
        body = recordings._decode(response.get("body", response)) if isinstance(response, dict) else row
        if not isinstance(body, dict):
            continue
        usage = body.get("usage") or row.get("usage")
        if isinstance(usage, dict) and any(type(usage.get(k)) is int and usage[k] >= 0 for k in (
                "completion_tokens", "output_tokens", "total_tokens", "input_tokens", "prompt_tokens")):
            metered += 1
        choices = body.get("choices")
        if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
            choice = choices[0]
        elif "finish_reason" in body:
            choice = body
        else:
            continue
        msg = choice.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("tool_calls"), list) and choice.get("finish_reason") != "length":
            for call in msg["tool_calls"]:
                if not isinstance(call, dict) or not isinstance(fn := call.get("function"), dict):
                    continue
                if key := _action(fn.get("name"), recordings._decode(fn.get("arguments"))):
                    last_action[key] = {"position": pos, "through": requests}
        if not isinstance(choice.get("finish_reason"), str) or not choice["finish_reason"]:
            continue
        responses += 1
        if choice.get("finish_reason") != "length":
            continue
        cutoffs.append(pos)
        if (isinstance(msg, dict) and not msg.get("content") and not msg.get("tool_calls")
                and not msg.get("function_call") and msg.get("reasoning_content")):
            reasoning.append(pos)
    if not requests and not responses:
        return {}
    marks = {key: {"position": mark["position"], "later_requests": requests - mark["through"]}
             for key, mark in last_action.items()}
    return {**({"proposals": marks} if marks else {}),
            "rows": len(data), "requests": requests, "responses": responses, "metered": metered,
            "cutoffs": len(cutoffs), "reasoning_only": len(reasoning), "positions": reasoning[:16]}


def enrich(client: EvalPlatform, eid: int, aid: str, task: str) -> dict:
    """Read a grade and at most one usable recording, independently of raw export."""
    result: dict = {}
    try:
        artifacts = obs._artifacts([a for a in client.artifacts(eid, aid) if _current(a, eid, aid)])
        for kind in ("grade", "patch", "agent_log"):
            current = [a for a in artifacts if a["kind"] == kind]
            if len(current) == 1:
                result[kind] = {"id": current[0]["id"], "bytes": current[0]["bytes"]}
        if "grade" in result:
            data = client.review_json(eid, "artifacts", aid=aid, item=result["grade"]["id"])
            result["scores"] = scores(data, eid, aid, task=task)
            result["resolved"] = grade_verdict(data, eid, aid, task)
    except (OSError, ValueError, RecursionError):
        pass
    if len(result.get("scores", {})) < 2:
        try:
            result["test_scores"] = scores(client.tests(eid, aid), eid, aid)
        except (OSError, ValueError, RecursionError):
            pass
    try:
        files = obs._model_files(client.model_io(eid, aid))
    except (OSError, ValueError, RecursionError):
        files = []
    sources = [("model-io", "turns-incremental.json")] if "turns-incremental.json" in files else []
    sources.append(("rounds", None))
    if "turns.json" in files:
        sources.append(("model-io", "turns.json"))
    for record, name in sources[:2]:
        try:
            if detail := inspect_turns(client.review_json(eid, record, aid=aid, item=name), eid, aid):
                result["recording"] = {"source": name or "rounds.json", **detail}
                break
        except (OSError, ValueError, RecursionError):
            continue
    return result


def tool_marks(events: list[dict]) -> dict:
    """Only observed actions and event numbers. A shell command is not proof of a green test."""
    marks: dict = {}
    for e in events:
        if e.get("kind") != "tool" or e.get("pending") or e.get("error"):
            continue
        if key := _action(e.get("tool"), e.get("input")):
            marks[key] = e["n"]
    return {"milestones": marks} if marks else {}


def proposal_facts(recording: dict) -> list[str]:
    """Only count later identifiable requests in the same ordered recording."""
    labels = {"edit": "修改", "test": "测试命令", "commit": "提交命令"}
    facts = [f"实录中最后一次提出{labels[key]}在第 {mark['position']} 条，之后仍可识别 "
             f"{mark['later_requests']} 条请求。" for key, mark in recording.get("proposals", {}).items()]
    if facts:
        facts.append("这些是模型提出的动作，不能证明已执行、测试通过或提交成功。")
    return facts
