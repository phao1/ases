"""A clock-driven, in-memory implementation of the eval review API for local trials."""

from __future__ import annotations

import hmac
import json
import math
import re
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesHeaderParser
from hashlib import md5, sha256
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from socket import AF_INET6
from tempfile import SpooledTemporaryFile
from threading import Lock
from typing import BinaryIO
from urllib.parse import parse_qs, unquote, urlsplit

from ases import abilities
from ases.eval_platform import ENGINES
from ases.eval_tools import tools_for

_SUITES = (
    ("swe-bench-pro-v2-python", "SWE-Bench Pro V2", 237, "pro-v2-py"),
    ("swe-bench-pro-21", "SWE-Bench Pro 18", 20, "pro-18"),
    ("swe-bench-verified", "SWE-bench Verified", 500, "verified"),
    ("multi-swe-bench-java", "Multi-SWE-bench Java", 128, "multi-java"),
    ("swe-bench-pro-v2-go-js", "SWE-Bench Pro V2 · Go/JS", 405, "pro-v2-go-js"),
    ("deepswe", "DeepSWE（Datacurve）", 113, "deepswe"),
    ("vibench-v1", "ViBench v1（Replit）", 24, "vibench"),
    ("zero2repo", "Zero2Repo（OpenEdgeHQ）", 43, "zero2repo"),
    ("perf-acceptance", "性能纵队验收", 12, "perf"),
)
_VERSIONS = (
    ("opencode-1.14.1", "opencode"),
    ("opencode-1.14.2", "opencode"),
    ("claude-code-2.1.3", "claude-code"),
    ("claude-code-2.1.4", "claude-code"),
)
_MODELS = {
    "opencode": ("deepseek-v3.2", "qwen3-coder", "gpt-5.1-codex"),
    "claude-code": ("claude-sonnet-4-5", "claude-opus-4-5", "claude-haiku-4-5"),
}
_GATEWAY_MODELS = (*_MODELS["opencode"], *_MODELS["claude-code"], "gateway-demo-model")
_TASKS_ROUTE = re.compile(r"/api/eval-sets/([^/]+)/tasks")
_RUN_ROUTE = re.compile(r"/api/runs/([1-9][0-9]*)(?:/(attempts|events|log))?")
_ARTIFACT_ROUTE = re.compile(r"/api/versions/([^/]+)/artifacts")
_OBSERVATION_ROUTE = re.compile(r"/api/runs/([1-9][0-9]*)/attempts/([1-9][0-9]*)/(artifacts|model-io|rounds|tests)(?:/([^/]+))?")
_WRAPPERS = {"items", "data", "results"}
_MAX_BODY = 128 * 1024 * 1024  # The integrated OpenCode program includes its pinned CLI archive.
_SMALL_FIXTURE = 64 * 1024
_SEED_DATE = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
_STAGES = (("queued", "平台已接收任务。"), ("running", "智能体开始做题。"),
           ("judging", "平台开始判题。"), ("done", "判题完成。"))


@dataclass(frozen=True)
class MockRun:
    registration: int
    spec: dict
    created_at: datetime
    tick: float | None = None
    abilities: tuple[str, ...] | None = None
    aborted: float | None = None

    @property
    def evaluation(self) -> int:
        return 9000 + self.registration

    def view(self, elapsed: float) -> tuple[dict, list[dict], list[dict]]:
        stage = sum((elapsed if self.aborted is None else self.aborted) >= delay for delay in (2, 6, 9))
        judge = self.spec.get("start_judge", True)
        stages = _STAGES if judge else (*_STAGES[:2], ("agent_done", "智能体已做完题。"))
        stage = min(stage, len(stages) - 1)
        status = stages[stage][0] if self.aborted is None else "aborted"
        events = [{"created_at": (self.created_at + timedelta(seconds=offset)).isoformat(),
                   "event_type": name, "message": message} for offset, (name, message) in enumerate(stages[:stage + 1])]
        if self.aborted is not None:
            events.append({"created_at": (self.created_at + timedelta(seconds=self.aborted)).isoformat(),
                           "event_type": "aborted", "message": "评测已停止。"})
        ids = self.spec["tasks_subset"]
        attempts = []
        if stage >= 2:
            for index, short_id in enumerate(ids):
                outcome = (index + self.spec["repeat_index"] - 1) % 3
                error = outcome == 2 and status == "done"
                needed = 1 + sha256(short_id.encode()).digest()[0] % len(abilities.ALL)
                no_patch = (status == "done" and outcome == 0 and self.abilities is not None
                            and needed > 4 + len(self.abilities) // 2)
                started = self.created_at + timedelta(seconds=2 + index)
                terminal = status in ("done", "agent_done", "aborted")
                finished = started + timedelta(seconds=35 + index % 5 * 12)
                attempts.append({"id": self.evaluation * 10_000 + index + 1, "simulated": True,
                                 "short_id": short_id, "task": {"short_id": short_id},
                                 "status": "error" if error else "failed" if no_patch else status,
                                 "resolved": outcome == 0 if status == "done" and not (error or no_patch) else None,
                                 "started_at": started.isoformat(), "finished_at": finished.isoformat() if terminal else None,
                                 **({"error": "模拟执行错误"} if error else {})})
        run = {**self.spec, "id": self.registration, "evaluation_id": self.evaluation, "status": status, "simulated": True,
               "created_at": self.created_at.isoformat(), "task_count": len(ids),
               "resolved_count": sum(row["resolved"] is True for row in attempts),
               "tokens_total": 1804 * len(attempts), "tool_calls": 8 * len(attempts)}
        return run, attempts, events


class MockEvalPlatform:
    def __init__(self, *, speed: float = 1, auth_token: str = "", faults: str = "",
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not math.isfinite(speed) or speed <= 0:
            raise ValueError("Mock platform speed must be finite and greater than zero")
        self.speed, self.clock, self._token = speed, clock, auth_token.encode()
        self.faults = set(faults.split(","))
        self._lock = Lock()
        self.suites = [{"slug": slug, "name": name, "task_count": count} for slug, name, count, _ in _SUITES]
        self.tasks = {slug: [{"short_id": f"{prefix}-{number:02}"} for number in range(1, 5)]
                      for slug, _, _, prefix in _SUITES}
        self.tasks["perf-acceptance"].append({"short_id": "expr-try-catch-errors"})
        self.tasks["perf-acceptance"].extend({"short_id": f"perf-{number:02}"} for number in range(5, 12))
        self.versions = [{"id": index, "label": label, "engine": engine,
                          "created_at": (_SEED_DATE - timedelta(days=5 - index)).isoformat(),
                          "file_size": 12_288_000}
                         for index, (label, engine) in enumerate(_VERSIONS, 1)]
        self.runs: dict[int, MockRun] = {}
        self.uploads: dict[int, bytes] = {}
        self.version_abilities: dict[int, tuple[str, ...] | None] = {}
        self.log_reads: dict[int, int] = {}
        self.run_posts = 0
        self.upload_posts = 0
        if "no-versions" in self.faults:
            self.versions.clear()
        else:
            self._seed_history()

    def _seed_history(self) -> None:
        for index in range(20):
            engine = ENGINES[index % 2]
            version = self.versions[(index % 2) * 2 + (index < 12)]
            suite = self.suites[index % len(self.suites)]["slug"]
            model = _MODELS[engine][(index // 2) % 3]
            if engine == "opencode":
                model = f"myai/{model}"
            spec = {"eval_set": suite, "label": f"demo-{index + 1}", "agent_engine": engine,
                    "model": model, "version_id": version["id"],
                    "version_label": version["label"], "repeat_index": 1,
                    "tasks_subset": [row["short_id"] for row in self.tasks[suite]]}
            run = MockRun(index + 1, spec, _SEED_DATE + timedelta(hours=index))
            self.runs[run.evaluation] = run

    def _authorized(self, headers) -> bool:
        if not self._token:
            return True
        authorization = headers.get("Authorization", "")
        if authorization.startswith("Bearer ") and hmac.compare_digest(authorization[7:].encode(), self._token):
            return True
        try:
            cookie = SimpleCookie(headers.get("Cookie", ""))
        except CookieError:
            return False
        return "eval_token" in cookie and hmac.compare_digest(cookie["eval_token"].value.encode(), self._token)

    def _view(self, run: MockRun) -> tuple[dict, list[dict], list[dict]]:
        elapsed = float("inf") if run.tick is None else (self.clock() - run.tick) * self.speed
        if {"missing-cli-package", "finished-fallback"} & self.faults and run.tick is not None:
            detail, attempts, events = run.view(10 if "finished-fallback" in self.faults else 3)
            events.extend([{"message": "按版本下载 cli_package 失败（回退本地 OPENCODE_BIN）"},
                           {"message": f"version {run.spec['version_label']} has no cli_package artifact"},
                           {"message": "run start bin=<本地 OPENCODE_BIN>"}])
            return detail, attempts, events
        return run.view(elapsed)

    def _get(self, path: str, query: dict[str, list[str]], *, empty: bool) -> tuple[int, object]:
        if path in {"", "/", "/_mock/status"}:
            return 200, {"ready": True, "run_posts": self.run_posts, "upload_posts": self.upload_posts}
        if path == "/llm/v1/models":
            return 200, {"data": [{"id": model, "context_window": 1_000_000} if model == "gateway-demo-model"
                                  else {"id": model} for model in _GATEWAY_MODELS]}
        if path == "/api/eval-sets":
            return 200, [] if empty else self.suites
        if match := _TASKS_ROUTE.fullmatch(path):
            rows = self.tasks.get(unquote(match[1]))
            return (200, rows) if rows is not None else (404, {"detail": "评测集不存在"})
        if path == "/api/versions":
            limit = _number(query, "limit", 200, maximum=1000)
            return 200, list(reversed(self.versions))[:limit]
        if {"file-only", "changed-inventory"} & self.faults:
            if path == "/openapi.json":
                upload = {"requestBody": {"content": {"multipart/form-data": {"schema": {"properties": {
                    "file": {"type": "string", "format": "binary"}}}}}}}
                listing = {"responses": {"200": {"content": {"application/json": {}}}}}
                return 200, {"paths": {"/api/versions/{ref}/artifacts": {"post": upload, "get": listing}}}
            if match := _ARTIFACT_ROUTE.fullmatch(path):
                version = self._version(unquote(match[1]))
                if "changed-inventory" in self.faults and version and version.get("file_sha256"):
                    kind = "binary" if self.run_posts else "cli_package"
                    return 200, {"artifacts": [{"kind": kind, "version_id": version["id"], "filename": "private-filename",
                                                 "sha256": version["file_sha256"], "bytes": version["file_size"]}]}
                return 200, {"artifacts": []}
        if path == "/api/runs":
            limit, page = _number(query, "limit", 50, maximum=500), _number(query, "page", 1)
            suite = query.get("eval_set", [""])[0]
            runs = [run for run in reversed(self.runs.values()) if not suite or run.spec["eval_set"] == suite]
            return 200, [self._view(run)[0] for run in runs[(page - 1) * limit:page * limit]]
        if match := _RUN_ROUTE.fullmatch(path):
            run = self.runs.get(int(match[1]))
            if run is not None:
                detail, attempts, events = self._view(run)
                if match[2] == "events":
                    return 200, events[-_number(query, "limit", 50, maximum=200):]
                if match[2] == "log":
                    if "missing-cli-package" in self.faults:
                        return 200, {"evaluation_id": run.evaluation, "log": "(no log)\n\nAuthorized users only." +
                                    " All activities may be monitored and reported."}
                    tail = _number(query, "tail", 100, maximum=200)
                    return 200, "\n".join(f"{event['created_at']}  {event['message']}" for event in events[-tail:]) + "\n"
                return 200, attempts if match[2] == "attempts" else detail
        if match := _OBSERVATION_ROUTE.fullmatch(path):
            run, aid = self.runs.get(int(match[1])), int(match[2])
            if run is not None:
                attempt = next((row for row in self._view(run)[1] if row["id"] == aid), None)
                if attempt is not None:
                    return self._observe(run, attempt, match[3], match[4], query)
        return 404, {"detail": "找不到这条评测记录或接口"}

    def _observe(self, run: MockRun, attempt: dict, kind: str, name: str | None,
                 query: dict[str, list[str]]) -> tuple[int, object]:
        if kind == "artifacts":
            aid = attempt["id"]
            artifacts = _attempt_artifacts(run, attempt)
            if name is None:
                return 200, [{"id": aid * 10 + index, "kind": artifact_kind, "name": filename,
                              "bytes": len(content.encode()), "historical": False}
                             for index, (artifact_kind, filename, content) in enumerate(artifacts, 1)]
            for index, (artifact_kind, _, content) in enumerate(artifacts, 1):
                if name == str(aid * 10 + index):
                    if artifact_kind == "agent_log" and "finished-fallback" in self.faults:
                        self.log_reads[aid] = self.log_reads.get(aid, 0) + 1
                        if self.log_reads[aid] == 1:
                            return 404, {"detail": "答题日志尚未生成"}
                        if self.log_reads[aid] == 2:
                            return 200, "\x1b[0m\n> build · private-model\n← Edit private-file.py\nprivate mock answer"
                        return 200, {"attempt_id": aid, "log": json.dumps({"type": "result", "is_error": False,
                                                                         "result": "private mock answer"})}
                    late = "late-logs" in self.faults or "late-logs" in query.get("fault", [""])[0].split(",")
                    if artifact_kind == "agent_log" and late:
                        self.log_reads[aid] = self.log_reads.get(aid, 0) + 1
                        if self.log_reads[aid] <= 2:
                            return 404, {"detail": "答题日志尚未生成"}
                    return 200, content
        elif kind == "tests" and name is None:
            return 200, _test_rows(attempt)
        elif kind == "rounds" and name is None:
            return 200, _model_rounds(run, attempt)
        elif kind == "model-io":
            if name is None:
                return 200, ["turns.json", "turns-incremental.json"]
            if unquote(name) in {"turns.json", "turns-incremental.json"}:
                turns = _model_rounds(run, attempt)
                if unquote(name) == "turns-incremental.json":
                    turns = [{**turn, "request": {**turn["request"], "messages": turn["request"]["messages"][-1:]}}
                             if index else turn for index, turn in enumerate(turns)]
                return 200, {"turns": turns}
        return 404, {"detail": "找不到这份答题记录"}

    def _patch(self, path: str, raw: bytes) -> tuple[int, dict]:
        match = _RUN_ROUTE.fullmatch(path)
        if not match or match[2] is not None or (run := self.runs.get(int(match[1]))) is None:
            return 404, {"detail": "找不到要停止的评测"}
        if json.loads(raw) != {"status": "aborted"}:
            raise ValueError
        if run.aborted is None:
            if self._view(run)[0]["status"] in ("done", "agent_done"):
                return 409, {"detail": "这轮评测已经结束"}
            run = replace(run, aborted=(self.clock() - run.tick) * self.speed)
            self.runs[run.evaluation] = run
        return 200, {"id": run.registration, "evaluation_id": run.evaluation, "status": "aborted"}

    def _upload(self, ref: str, stream: BinaryIO, length: int, content_type: str) -> tuple[int, dict]:
        version = self._version(unquote(ref))
        if version is None:
            return 404, {"detail": "智能体版本不存在"}
        size, trailer, cli = _artifact(stream, length, content_type)
        digest, checksum = sha256(), md5(usedforsecurity=False)
        with SpooledTemporaryFile(max_size=_SMALL_FIXTURE) as binary:
            while remaining := size - binary.tell():
                block = stream.read(min(remaining, 1024 * 1024))
                if not block:
                    raise ValueError
                digest.update(block)
                checksum.update(block)
                binary.write(block)
            if stream.read(len(trailer)) != trailer:
                raise ValueError
            self.version_abilities[version["id"]] = _uploaded_abilities(binary)
            # Only small fixtures need to be available for byte-level assertions.
            self.uploads.pop(version["id"], None)
            if size <= _SMALL_FIXTURE:
                binary.seek(0)
                self.uploads[version["id"]] = binary.read()
        self.upload_posts += 1
        version.update(file_size=size, file_sha256=digest.hexdigest())
        if cli and not {"file-only", "changed-inventory"} & self.faults:
            version["has_cli_package"] = True
        else:
            version.pop("has_cli_package", None)
        return 201, {"sha256": version["file_sha256"], "md5": checksum.hexdigest(), "bytes": size}

    def _post(self, path: str, raw: bytes, content_type: str) -> tuple[int, dict]:
        if match := _ARTIFACT_ROUTE.fullmatch(path):
            return self._upload(match[1], BytesIO(raw), len(raw), content_type)
        if path not in {"/api/versions", "/api/runs"}:
            return 404, {"detail": "接口不存在"}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        if path == "/api/versions":
            label, engine = data.get("label"), data.get("engine", "opencode")
            if not isinstance(label, str) or not label or engine not in ENGINES:
                raise ValueError
            if self._version(label) is not None:
                return 409, {"detail": "此版本已登记"}
            record = {key: data[key] for key in ("label", "alias", "commit_sha", "binary_version", "notes")
                      if key in data}
            record.update(id=len(self.versions) + 1, engine=engine, file_size=None,
                          created_at=datetime.now(timezone.utc).isoformat())
            self.versions.append(record)
            return 201, record
        return self._submit(data)

    def _version(self, ref: object) -> dict | None:
        return next((row for row in self.versions if ref in (row["id"], str(row["id"]), row["label"])), None)

    def _submit(self, data: dict) -> tuple[int, dict]:
        suite, model = data.get("eval_set"), data.get("model")
        if model == "missing" or not isinstance(model, str) or not model.strip():
            return 422, {"detail": [{"loc": ["body", "model"], "msg": "unknown model", "type": "value_error"}]}
        if not isinstance(suite, str) or suite not in self.tasks:
            raise ValueError
        version = self._version(data.get("version"))
        if version is None or data.get("agent_engine", version["engine"]) != version["engine"]:
            raise ValueError
        if not version.get("file_size"):
            return 422, {"detail": "请先上传这个版本的程序"}
        ids = [row["short_id"] for row in self.tasks[suite]]
        subset, repeats = data.get("tasks") or ids, data.get("repeats", [1])
        if (not isinstance(subset, list) or any(short_id not in ids for short_id in subset)
                or not isinstance(repeats, list) or not repeats or any(type(rep) is not int or rep < 1 for rep in repeats)):
            raise ValueError
        receipt = None
        for rep in repeats:
            reg = len(self.runs) + 1
            spec = {"eval_set": suite, "label": data.get("label") or f"demo-{reg}", "model": model,
                    "version_id": version["id"], "version_label": version["label"], "agent_engine": version["engine"],
                    "tasks_subset": subset, "repeat_index": rep, "start_judge": data.get("start_judge", True),
                    "variant": data.get("variant", "new"), "kind": data.get("kind", "tuning"),
                    "remark": data.get("remark")}
            run = MockRun(reg, spec, datetime.now(timezone.utc), self.clock(), self.version_abilities.get(version["id"]))
            self.runs[run.evaluation] = run
            if receipt is None:
                receipt = {"id": reg, "label": spec["label"], "status": "queued"}
        assert receipt is not None
        return 200, receipt

    def handler(self) -> type[BaseHTTPRequestHandler]:
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def do_GET(self) -> None:
                self._handle()

            def do_POST(self) -> None:
                self._handle()

            def do_PATCH(self) -> None:
                self._handle()

            def _handle(self) -> None:
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                faults = state.faults | set(query.get("fault", [""])[0].split(","))
                path = url.path
                with state._lock:
                    if path in {"/eval", "/eval/", "/eval/_mock/status", "/eval/openapi.json"} or path.startswith("/eval/api/"):
                        path = path.removeprefix("/eval")
                    elif path != "/llm/v1/models" and not path.startswith("/api/"):
                        self._send(404, {"detail": "请使用 /eval"})
                        return
                    if self.command == "POST" and path == "/api/runs":
                        state.run_posts += 1
                    if "302" in faults:
                        self._send(302, {}, location="/eval/login")
                        return
                    if "401" in faults or not state._authorized(self.headers):
                        self._send(401, {"detail": "需要有效的鉴权凭据"})
                        return
                    try:
                        if self.command == "GET":
                            status, result = state._get(path, query, empty="empty" in faults)
                        else:
                            length = int(self.headers.get("Content-Length", "0"))
                            if not 0 <= length <= _MAX_BODY:
                                self._send(413, {"detail": "模拟平台收到的请求内容过大"})
                                return
                            content_type = self.headers.get("Content-Type", "")
                            if self.command == "POST" and (match := _ARTIFACT_ROUTE.fullmatch(path)):
                                status, result = state._upload(match[1], self.rfile, length, content_type)
                            elif self.command == "PATCH":
                                status, result = state._patch(path, self.rfile.read(length))
                            else:
                                status, result = state._post(path, self.rfile.read(length), content_type)
                    except (ValueError, RecursionError):
                        status, result = 422, {"detail": "请检查发送给模拟平台的参数"}
                    wrapper = query.get("wrap", ["items" if "wrapped" in faults else ""])[0]
                    self._send(status, {wrapper: result} if wrapper in _WRAPPERS and isinstance(result, list) else result)

            def _send(self, status: int, data: object, *, location: str = "") -> None:
                body = (data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, allow_nan=False)).encode()
                self.send_response(status)
                mime = "text/plain" if isinstance(data, str) else "application/json"
                self.send_header("Content-Type", f"{mime}; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        return Handler


def _uploaded_abilities(binary: BinaryIO) -> tuple[str, ...] | None:
    try:
        with zipfile.ZipFile(binary) as archive:
            try:
                info = archive.getinfo(f"ases/{abilities.CONFIG_FILE}")
            except KeyError:
                return abilities.ALL if "ases/eval_agent.py" in archive.namelist() else None
            if info.file_size > 4_096:
                return None
            config = json.loads(archive.read(info))
            if isinstance(config, dict) and isinstance(config.get("abilities"), list):
                return abilities.validate(config["abilities"])
    except (zipfile.BadZipFile, ValueError, OSError, RecursionError, RuntimeError, NotImplementedError):
        pass
    return None


def _agent_log(run: MockRun, attempt: dict) -> str:
    selected = run.abilities or ()
    names = [schema["function"]["name"] for schema in tools_for(selected).values()]
    advanced = {
        "map": ("read_symbol", {"symbol": "engine.parse"}, "engine.py:20 parse(expression)"),
        "knowledge": ("read", {"address": "docs/parser.md#errors"}, "Report the original token position."),
        "experts": ("ask_region", {"region": "r0", "question": "Where is the position lost?"}, "See engine.py:L20-24"),
        "overview": ("expand", {"node": "root"}, "r0 · Parser, tokenizer and error handling"),
        "board": ("board", {"op": "note", "text": "The error loses its position."}, "Board: c000001 [proposed]"),
        "verify": ("board", {"op": "verify", "id": "c000001", "reason": "Stored at engine.py:22"}, "Board: c000001 [verified]"),
        "consult": ("consult", {"question": "Check related parser errors"}, "The fallback preserves the position."),
    }
    available = [advanced[ability] for ability in selected if ability in advanced]
    offset = attempt["id"] % len(available) if available else 0
    # Rotate the optional calls across tasks so individual trajectories stay small.
    calls = [("Grep", {"pattern": "parse", "path": "src"}, "src/engine.py:20: def parse(expression):"),
             ("Bash", {"command": "python -m pytest -q"}, "退出码 1\nAssertionError: wrong error position"),
             *(available[offset:] + available[:offset])[:4],
             ("Edit", {"file": "src/engine.py", "old": "return error()", "new": "return error(position=position)"},
              "replace applied to src/engine.py"),
             ("done", {"summary": "保留解析错误的原始位置。"}, "保留解析错误的原始位置。")]

    def message(role: str, block: dict) -> dict:
        return {"type": role, "message": {"role": role, "content": [block]}}

    events = [{"type": "system", "subtype": "init", "cwd": "/app", "model": run.spec["model"], "tools": names},
              message("assistant", {"type": "thinking", "thinking": "先定位解析失败，再用测试核对修改。"})]
    for index, (tool, args, result) in enumerate(calls, 1):
        ident = f"toolu_{index}"
        events.extend((message("assistant", {"type": "tool_use", "id": ident, "name": tool, "input": args}),
                       message("user", {"type": "tool_result", "tool_use_id": ident, "content": result,
                                        "is_error": tool == "Bash"})))
    failed = attempt["status"] in ("error", "aborted")
    events.extend((message("assistant", {"type": "text", "text": "已检查解析路径和相关测试。"}), {
        "type": "result", "subtype": "error_during_execution" if failed else "success", "is_error": failed,
        "result": "已检查解析路径和相关测试。", "num_turns": len(calls), "duration_ms": 35_000,
        "usage": {"input_tokens": 1520, "output_tokens": 284, "cache_read_input_tokens": 400},
        "ases": {"simulated": True, "abilities": selected, "regions": 16 if "map" in selected else None,
                 "calls": {"main": len(calls), "expert": sum(tool == "ask_region" for tool, _, _ in calls),
                           "consult": 2 * sum(tool == "consult" for tool, _, _ in calls)},
                 "splits": int("recursive" in selected and any(tool == "ask_region" for tool, _, _ in calls))},
    }))
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"


def _test_rows(attempt: dict) -> list[dict]:
    resolved = attempt["resolved"]
    if resolved is None:
        return []
    return [{"nodeid": "tests/test_parser.py::test_error_position", "outcome": "passed" if resolved else "failed",
             "passed": resolved}, {"name": "tests/test_parser.py::test_empty_input", "status": "passed", "ok": True}]


def _attempt_artifacts(run: MockRun, attempt: dict) -> list[tuple[str, str, str]]:
    artifacts = [("agent_log", "agent.log", _agent_log(run, attempt))]
    if attempt["status"] not in ("failed", "aborted"):
        patch = ("diff --git a/src/engine.py b/src/engine.py\n--- a/src/engine.py\n+++ b/src/engine.py\n"
                 "@@ -20,2 +20,2 @@\n def parse(expression):\n-    return error()\n+    return error(position=position)\n")
        artifacts.append(("patch", "changes.patch", patch))
    if tests := _test_rows(attempt):
        stdout = "\n".join(f"{row.get('nodeid', row.get('name'))} {row.get('outcome', row.get('status'))}" for row in tests)
        artifacts.extend((("test_stdout", "tests.log", stdout + "\n"), ("grade", "grade.json",
                           json.dumps({"resolved": attempt["resolved"], "tests": tests}, ensure_ascii=False, indent=2))))
    return artifacts


def _model_rounds(run: MockRun, attempt: dict) -> list[dict]:
    messages = [{"role": "system", "content": "Edit the task repository and verify the result."},
                {"role": "user", "content": f"修复 {attempt['short_id']} 对应的行为。"}]
    rounds = []
    for index, response in enumerate(("先检查解析函数。", "已找到错误位置。", "编辑完成并运行了测试。"), 1):
        answer = {"role": "assistant", "content": response}
        rounds.append({"index": index, "request": {"model": run.spec["model"], "messages": messages.copy(),
                       "headers": {"Authorization": "Bearer synthetic-log-fixture"}},
                       "response": {"choices": [{"message": answer}], "usage": {"total_tokens": 480 + index * 30}}})
        messages.extend((answer, {"role": "user", "content": "请结合最新的文件和测试输出继续。"}))
    return rounds


def _number(query: dict[str, list[str]], key: str, default: int, *, maximum: int | None = None) -> int:
    value = int(query.get(key, [str(default)])[0])
    if value < 1 or maximum is not None and value > maximum:
        raise ValueError
    return value


def _artifact(stream: BinaryIO, length: int, content_type: str, *, cli: bool = False) -> tuple[int, bytes, bool]:
    """Read the optional CLI selector and file headers. Never MIME-decode the binary."""
    if content_type == "application/octet-stream":
        return length, b"", False
    parser = BytesHeaderParser(policy=policy.default)
    message = parser.parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode())
    if message.get_content_type() != "multipart/form-data" or not (boundary := message.get_boundary()):
        raise ValueError
    marker = b"--" + boundary.encode("ascii")
    trailer = b"\r\n" + marker + b"--\r\n"
    selector = marker + b'\r\nContent-Disposition: form-data; name="kind"\r\n\r\ncli_package\r\n'
    headers = bytearray()
    limit = min(length - len(trailer), 64 * 1024)
    while len(headers) < limit:
        line = stream.readline(limit - len(headers))
        if not line:
            raise ValueError
        headers.extend(line)
        if line == b"\r\n":
            break
    if not headers.startswith(marker + b"\r\n") or not headers.endswith(b"\r\n\r\n"):
        raise ValueError
    part = parser.parsebytes(bytes(headers[len(marker) + 2:]))
    if not cli and part.get_param("name", header="Content-Disposition") == "kind":
        if bytes(headers) + stream.read(len(b"cli_package\r\n")) != selector:
            raise ValueError
        return _artifact(stream, length - len(selector), content_type, cli=True)
    if part.get_param("name", header="Content-Disposition") != "file":
        raise ValueError
    return length - len(headers) - len(trailer), trailer, cli


class _IPv6MockServer(ThreadingHTTPServer):
    address_family = AF_INET6


def serve(host: str, port: int, *, speed: float, auth_token: str, faults: str) -> None:
    state = MockEvalPlatform(speed=speed, auth_token=auth_token, faults=faults)
    ipv6 = ":" in host
    server_type = _IPv6MockServer if ipv6 else ThreadingHTTPServer
    with server_type((host, port), state.handler()) as server:
        authority = f"[{host}]" if ipv6 else host
        print(f"ASES mock eval at http://{authority}:{server.server_port}/eval", flush=True)
        server.serve_forever()
