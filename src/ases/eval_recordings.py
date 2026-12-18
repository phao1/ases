"""Read bounded, attempt-scoped proxy previews. Only fixed labels and counts leave this module."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from ases.eval_observability import _flag, _model_files
from ases.eval_platform import EvalContent, EvalPlatform

_WRAPPERS = ("rounds", "turns", "requests", "items", "results", "data")
_BACKUPS = ("turns-incremental.json", "turns.json")


@dataclass(frozen=True)
class _Evidence:
    fact: str
    complete: bool = False


def _decode(value: object) -> object:
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value


def _request(row: object) -> dict | None:
    """Inspect only request slots, never nested tool results, model replies or arbitrary JSON."""
    if not isinstance(row, dict):
        return None
    for key in ("request", "request_body", "req"):
        if key in row:
            request = _decode(row[key])
            if not isinstance(request, dict) or not request:
                return None
            body = _decode(request.get("body"))
            return body if isinstance(body, dict) and body else request
    if isinstance(row.get("messages"), list) and row["messages"] and ("model" in row or "tools" in row):
        return row
    return None


def _tools(request: dict) -> set[str]:
    names = set()
    tools = request.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict) and isinstance(fn := tool.get("function", tool), dict):
                if isinstance(name := fn.get("name"), str):
                    names.add(name)
    return names


def _inspect(content: EvalContent, source: str, evaluation: int, aid: str) -> _Evidence:
    def unrelated(row: object) -> bool:
        return isinstance(row, dict) and (str(row.get("attempt_id", aid)) != aid
                                          or str(row.get("evaluation_id", evaluation)) != str(evaluation)
                                          or _flag(row.get("historical")) is True)

    if content.clipped:
        return _Evidence(f"{source} 超出预览上限，未统计请求条数。")
    try:
        rows = json.loads(content.data)
    except (ValueError, RecursionError):
        return _Evidence(f"未能读取{source}，无法核实模型请求。")
    # Only unwrap known list containers. Do not choose one of several candidate lists.
    for _ in range(4):
        rows = _decode(rows)
        if not isinstance(rows, dict):
            break
        if unrelated(rows):
            return _Evidence(f"{source} 与本次答题不符，未采用。")
        keys = [k for k in _WRAPPERS if k in rows]
        if len(keys) != 1 or "error" in rows:
            break
        rows = rows[keys[0]]
    if not isinstance(rows, list):
        shape = "空值" if rows is None else "对象" if isinstance(rows, dict) else "非列表"
        return _Evidence(f"{source} 返回{shape}，格式无法核实，未统计请求条数。")
    if not rows:
        return _Evidence(f"{source} 返回空列表，不能据此认定没有模型请求。")
    if any(unrelated(row) for row in rows):
        return _Evidence(f"{source} 含其他答题或历史记录，未采用。")
    requests = [_request(row) for row in rows]
    matched = sum(request is not None for request in requests)
    if matched != len(rows):
        return _Evidence(f"{source} 共 {len(rows)} 条记录，{matched} 条可识别请求结构。其余格式无法核实，未推算调用总数。")
    main = scout = 0
    for request in requests:
        assert request is not None
        names = _tools(request)
        main += {"Read", "Edit", "ask_region", "board", "done"} <= names
        scout += names == {"read", "glob", "grep"}
    fact = f"{source} 列出 {matched} 条请求记录。"
    if scout:
        fact += f"其中 {scout} 条的工具集与 OpenCode 只读探查一致。"
    if main:
        fact += f"其中 {main} 条的工具集与 ASES 主控一致。"
    return _Evidence(fact + "请求记录不能证明响应成功或工具已执行。", complete=True)


def rounds_fact(client: EvalPlatform, evaluation: int, aid: str) -> str:
    """Prefer rounds, then one verified recording. Never add counts across representations."""
    try:
        primary = _inspect(client.rounds(evaluation, aid), "平台 rounds", evaluation, aid)
    except (OSError, ValueError, RecursionError):
        primary = _Evidence("未能读取平台 rounds，无法核实模型请求。")
    if primary.complete:
        return primary.fact
    try:
        files = client.model_io(evaluation, aid)
    except (OSError, ValueError, RecursionError):
        return primary.fact + "未能读取备用模型实录清单。"
    available = _model_files(files) if isinstance(files, list) else []
    facts = [primary.fact]
    for name in _BACKUPS:
        if name not in available:
            continue
        try:
            backup = _inspect(client.model_io_file(evaluation, aid, name), name, evaluation, aid)
        except (OSError, ValueError, RecursionError):
            facts.append(f"未能读取 {name}。")
            continue
        facts.append(backup.fact)
        if backup.complete:
            break
    if len(facts) == 1:
        facts.append("未列出可核对的备用模型实录。")
    return "".join(facts)


_LIMIT = re.compile(
    r"^(?:sh -c )?(?:/usr/bin/)?timeout(?: -s TERM)?(?: -k [0-9]+s?)? ([1-9][0-9]{0,5})s? "
    r"(?:/[^\s]+/)?(?:opencode|ases-agent) run(?: |$)")


def runner_fact(client: EvalPlatform, evaluation: int) -> str:
    """Check the tail of a single-task run, without copying any command arguments."""
    try:
        log = client.run_log(evaluation)
    except (OSError, ValueError, RecursionError):
        return "未能读取本轮平台运行日志。"
    if not isinstance(log, EvalContent) or log.clipped:
        return "平台运行日志预览不完整，未提取限时信息。"
    lines = [line.strip() for line in log.text.splitlines() if line.strip() not in ("", "(no log)")]
    if not lines:
        return "平台运行日志为空，需在 Worker 核对限时与归档。"
    facts = []
    limits = {int(match[1]) for line in lines if (match := _LIMIT.match(line))}
    if len(limits) == 1:
        facts.append(f"本轮平台日志中的 timeout 命令设定了 {limits.pop()} 秒限时，实际运行时长待核实。")
    if "ases-agent: Attempt stopped by SIGTERM" in lines:
        facts.append("本轮平台日志有程序收到 SIGTERM 的记录，信号来源待核实。")
    return "".join(facts) or "平台运行日志末尾未识别到明确的限时命令或终止信号。"
