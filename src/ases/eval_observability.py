"""Read attempt artifacts and present the platform's open records to the portal."""

from __future__ import annotations

from collections.abc import Callable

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
    size = patches[0]["bytes"]
    if size is None:
        # Some platforms list only kind and ID. Keep just the outcome of a bounded preview.
        try:
            size = len(client.artifact(evaluation_id, aid, patches[0]["id"]).data.strip())
        except EvalPlatformError:
            return "listed"
    return "nonempty" if size else "empty"


def trace(client: EvalPlatform, evaluation_id: int, aid: str, *, full: bool = False, verify_patch: bool = False) -> dict:
    try:
        rows = _artifacts(client.artifacts(evaluation_id, aid))
        logs = [row for row in rows if row["kind"] == "agent_log"]
        # A previous attempt cannot attest to this program's window or execution mode.
        log = next((row for row in logs if not row["historical"]), None)
        if log is not None:
            content = client.artifact(evaluation_id, aid, log["id"], download=full)
            if content.data.strip():
                parsed = eval_trace.parse(content.text)
                if verify_patch:
                    parsed["summary"]["patch"] = _patch_status(client, evaluation_id, aid, rows)
                return {**parsed, "clipped": parsed["clipped"] or content.clipped, "source": "agent_log"}
    except EvalPlatformError as exc:
        if exc.status != 404:
            raise
    raise EvalPlatformError("答题日志还没有生成，请稍后再看。", status=404)
