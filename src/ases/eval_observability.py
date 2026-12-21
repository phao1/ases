"""Read attempt artifacts and present the platform's open records to the portal."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator

from ases import eval_trace
from ases.eval_platform import EvalPlatform, EvalPlatformError, observation_segment


def _text(*values: object) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if type(value) is int:
            return str(value)
    return None


def _identifier(value: object, field: str) -> bool:
    try:
        observation_segment(value, field)
    except EvalPlatformError:
        return False
    return True


def attempt_id(row: dict) -> str | None:
    for value in (row.get("id"), row.get("attempt_id")):
        if _identifier(value, "答题记录编号"):
            return str(value)
    return None


def _flag(value: object) -> bool | None:
    if type(value) in (int, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        value = value.strip().casefold()
        if value in {"true", "1", "pass", "passed", "ok", "success", "successful"}:
            return True
        if value in {"false", "0", "fail", "failed", "failure"}:
            return False
    return None


def _artifacts(rows: list[dict]) -> list[dict]:
    artifacts = []
    for row in rows:
        ident = next((value for value in (row.get("id"), row.get("artifact_id")) if _identifier(value, "产物编号")), None)
        if ident is None:
            continue
        kind = _text(row.get("kind"), row.get("type")) or "artifact"
        name = _text(row.get("name"), row.get("filename"), row.get("file_name")) or kind
        size = next((value for field in ("bytes", "size", "size_bytes", "file_size")
                     if type(value := row.get(field)) is int and value >= 0), None)
        artifacts.append({"id": ident, "kind": kind, "name": name, "bytes": size,
                          "historical": _flag(row.get("historical")) is True})
    return artifacts


def running_log_size(client: EvalPlatform, eid: int, attempts: list[dict]) -> int | None:
    """Single-task progress only. Never download log content or count previous attempts."""
    current = [a for a in attempts if not _flag(a.get("historical"))]
    if len(current) != 1 or not (aid := attempt_id(current[0])):
        return None
    try:
        rows = _artifacts(client.artifacts(eid, aid))
    except EvalPlatformError:
        return None  # Many installations publish the manifest only after execution.
    logs = [r for r in rows if r["kind"] == "agent_log" and not r["historical"]]
    return logs[0]["bytes"] if len(logs) == 1 else None


def _model_files(rows: list) -> list[str]:
    names = []
    for row in rows:
        name = (next((row[field] for field in ("name", "filename", "file_name", "file", "path")
                      if isinstance(row.get(field), str) and _identifier(row[field], "文件名")), None)
                if isinstance(row, dict) else row)
        if isinstance(name, str) and _identifier(name, "文件名"):
            names.append(name)
    return list(dict.fromkeys(names))


def _tests(rows: list[dict]) -> list[dict]:
    tests = []
    for index, row in enumerate(rows, 1):
        name = _text(*(row.get(field) for field in ("name", "nodeid", "test", "id"))) or f"用例 {index}"
        raw_status = next((row[key] for key in ("status", "outcome", "result")
                           if isinstance(row.get(key), str) and row[key].strip()), None)
        passed = next((value for field in ("pass", "passed", "ok", "success", "is_passed", "status", "outcome", "result")
                       if (value := _flag(row.get(field))) is not None), None)
        status = raw_status or ("passed" if passed is True else "failed" if passed is False else "未知")
        tests.append({"name": name, "status": status, "passed": passed})
    return tests


def attempt(client: EvalPlatform, evaluation_id: int, aid: str) -> dict:
    observation_segment(aid, "答题记录编号")
    result: dict = {"artifacts": [], "model_io": [], "tests": None, "issues": {}}
    parts: tuple[tuple[str, Callable, Callable], ...] = (
        ("artifacts", client.artifacts, _artifacts), ("model_io", client.model_io, _model_files),
        ("tests", client.tests, _tests),
    )
    for name, read, project in parts:
        try:
            result[name] = project(read(evaluation_id, aid))
        except EvalPlatformError as exc:
            result["issues"][name] = str(exc)
    return result


def _patch_status(client: EvalPlatform, evaluation_id: int, aid: str, rows: list[dict]) -> str:
    patches = [row for row in rows if row["kind"] == "patch" and not row["historical"]]
    if len(patches) != 1:
        return "missing" if not patches else "ambiguous"
    if patches[0]["bytes"] == 0:
        return "empty"
    # A positive byte count can be just whitespace. Retain only the preview verdict.
    try:
        preview = client.artifact(evaluation_id, aid, patches[0]["id"])
    except EvalPlatformError:
        return "listed"
    if preview.text.strip():
        return "nonempty"
    return "listed" if preview.clipped else "empty"


class TraceReadError(EvalPlatformError):
    """Persist only a stage, counts and HTTP status, never upstream errors or log contents."""

    def __init__(self, code: str, message: str, details: dict, *, status: int = 404,
                 http_status: int | None = None) -> None:
        super().__init__(message, status=status, http_status=http_status)
        self.details = {**details, "code": code, "http_status": http_status}


_BANNER = re.compile(r"(?m)^[ \t]*> (?:build|plan) · [^\r\n]+")
_CONSOLE_TOOL = re.compile(r"(?m)^[ \t]*[→←•✓✗][ \t]+(?:Read|Edit|Write|Grep|Glob|Bash|Task)\b")
_TRANSPORT_KEYS = {"log", "stdout", "stderr", "events", "time", "timestamp", "stream", "exit_code",
                   "evaluation_id", "attempt_id", "historical", "artifact_id", "kind", "id", "bytes"}


def _log_events(text: str, evaluation_id: int, aid: str, details: dict) -> Iterator[dict]:
    """Describe the transport without retaining any lines, tool arguments or user-defined keys."""
    shape = details["format"] = {"lines": text.count("\n") + int(not text.endswith("\n")),
                                "ansi": "\x1b" in text, "json_values": 0, "events": 0, "finish_events": 0}

    def validate(row: dict) -> None:
        if (str(row.get("evaluation_id", evaluation_id)) != str(evaluation_id)
                or str(row.get("attempt_id", aid)) != aid or _flag(row.get("historical"))):
            raise TraceReadError("wrong_attempt", "日志与当前答题记录不符。", details, status=422)

    def stream(value: str) -> Iterator[dict]:
        # Native OpenCode's console mixes answers and file contents with tool output.
        # An example JSON result printed there must never attest to a run.
        if _BANNER.search(eval_trace.strip_ansi(value[:4096])):
            shape["kind"] = "opencode_text"
            shape["tool_lines"] = sum(1 for _ in _CONSOLE_TOOL.finditer(eval_trace.strip_ansi(value)))
            return
        yield from eval_trace.records(value, shape=shape)

    empty = False
    for row in stream(text):
        validate(row)
        events: Iterable[dict] = (row,)
        # Unwrap at most one transport layer. Do not recurse into a message or a tool result.
        if row.get("stream") == "stderr":
            continue
        if row.keys() <= _TRANSPORT_KEYS:
            if isinstance(row.get("events"), list):
                details["envelope"] = "events"
                events = (item for item in row["events"] if isinstance(item, dict))
            elif key := next((k for k in ("log", "stdout") if isinstance(row.get(k), str)), None):
                details["envelope"] = key
                value = row[key].lstrip("\ufeff \t\r\n")
                if value.strip() in ("", "(no log)"):
                    empty = True
                    continue
                events = stream(value)
        for event in events:
            validate(event)
            if event.get("type") in ("result", "step_finish", "step-finish"):
                shape["finish_events"] += 1
                shape["last_finish_event"] = shape["events"] + 1
            if isinstance(event.get("type"), str):
                shape["events"] += 1
            yield event
    if empty and shape["json_values"] == 1:
        raise TraceReadError("empty_log", "平台返回的做题日志为空。", details)
    shape.setdefault("kind", "json" if shape["json_values"] else "terminal" if shape["ansi"] else "text")


def trace(client: EvalPlatform, evaluation_id: int, aid: str, *, full: bool = False, verify_patch: bool = False,
          terminal_only: bool = False) -> dict:
    full = full or terminal_only
    try:
        raw = client.artifacts(evaluation_id, aid)
    except EvalPlatformError as exc:
        raise TraceReadError("list_error", "无法读取产物清单，未取得做题日志。", {}, status=exc.status or 502,
                             http_status=exc.http_status) from None
    rows = _artifacts(raw)
    logs = [row for row in rows if row["kind"] == "agent_log"]
    current = [row for row in logs if not row["historical"]]
    details = {"artifacts": len(raw), "current_logs": len(current), "historical_logs": len(logs) - len(current)}
    try:
        if any(_text(row.get("kind"), row.get("type")) == "agent_log" and not _flag(row.get("historical"))
               and not any(_identifier(row.get(k), "产物编号") for k in ("id", "artifact_id")) for row in raw):
            raise TraceReadError("invalid_id", "本次做题日志缺少可用的产物编号。", details, status=422)
        if not current:
            if logs:
                raise TraceReadError("historical_only", "平台仅返回历史做题日志。", details)
            raise TraceReadError("missing_log", "清单中还没有本次的 agent_log。", details)
        if len(current) != 1:
            raise TraceReadError("ambiguous_log", "有多份当前做题日志，无法唯一确认。", details, status=422)
        try:
            content = client.artifact(evaluation_id, aid, current[0]["id"], download=full)
        except EvalPlatformError as exc:
            raise TraceReadError("download_error", "无法下载当前做题日志。", details, status=exc.status or 502,
                                 http_status=exc.http_status) from None
        details.update(read_bytes=len(content.data), clipped=content.clipped)
        if full and content.clipped:
            raise TraceReadError("clipped", "日志超过完整下载上限，无法核对末尾执行记录。", details, status=422)
        text = content.text.lstrip("\ufeff \t\r\n")
        if text.strip() in ("", "(no log)"):
            raise TraceReadError("empty_log", "平台返回的做题日志为空。", details)
        if b"\x00" in content.data[:4096] or content.data.startswith(b"\x1f\x8b"):
            details["format"] = {"kind": "gzip" if content.data.startswith(b"\x1f\x8b") else "binary"}
            raise TraceReadError("unrecognized", "做题日志不是可直接核验的文本。", details, status=422)
        events = _log_events(text, evaluation_id, str(aid), details)
        if terminal_only:
            return eval_trace.terminal(events)
        parsed = eval_trace.parse_records(events)
        stats = parsed["summary"]
        if details["format"]["kind"] == "opencode_text":
            raise TraceReadError("opencode_text", "日志含 OpenCode 终端输出，无法核验 ASES 执行记录。", details, status=422)
        if not parsed["events_total"] and all(stats[k] is None for k in ("turns", "failed", "ases", "input_tokens")):
            raise TraceReadError("unrecognized", "已下载日志，但未识别到支持的执行事件。", details, status=422)
    except TraceReadError as exc:
        if verify_patch:
            exc.details["patch"] = _patch_status(client, evaluation_id, aid, rows)
        raise
    # A step-limit stop can leave a partial patch. Use the same attempt's
    # listing on first collection, without downloading or saving the diff.
    if verify_patch or (full and stats.get("stop_code") == "step_limit"):
        stats["patch"] = _patch_status(client, evaluation_id, aid, rows)
    details["code"] = "parsed" if stats["ases"] else "no_ases"
    return {**parsed, "clipped": parsed["clipped"] or content.clipped, "source": "agent_log", "readback": details}
