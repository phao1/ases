"""A clock-driven, in-memory implementation of the eval review API for local trials."""

from __future__ import annotations

import hmac
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from hashlib import md5, sha256
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import AF_INET6
from threading import Lock
from urllib.parse import parse_qs, unquote, urlsplit

from ases.eval_platform import ENGINES

_SUITES = (
    ("swe-bench-pro-v2-python", "SWE-Bench Pro V2", 237, "pro-v2-py"),
    ("swe-bench-pro-21", "SWE-Bench Pro 18", 20, "pro-18"),
    ("swe-bench-verified", "SWE-bench Verified", 500, "verified"),
    ("multi-swe-bench-java", "Multi-SWE-bench Java", 128, "multi-java"),
    ("swe-bench-pro-v2-go-js", "SWE-Bench Pro V2 · Go/JS", 405, "pro-v2-go-js"),
    ("deepswe", "DeepSWE（Datacurve）", 113, "deepswe"),
    ("vibench-v1", "ViBench v1（Replit）", 24, "vibench"),
    ("zero2repo", "Zero2Repo（OpenEdgeHQ）", 43, "zero2repo"),
    ("perf-acceptance", "性能纵队验收", 29, "perf"),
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
_RUN_ROUTE = re.compile(r"/api/runs/([1-9][0-9]*)(?:/(attempts|events))?")
_ARTIFACT_ROUTE = re.compile(r"/api/versions/([^/]+)/artifacts")
_WRAPPERS = {"items", "data", "results"}
_MAX_BODY = 64 * 1024 * 1024
_SEED_DATE = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
_STAGES = (("queued", "平台已接收任务。"), ("running", "智能体开始做题。"),
           ("judging", "平台开始判题。"), ("done", "判题完成。"))


@dataclass(frozen=True)
class MockRun:
    registration: int
    spec: dict
    created_at: datetime
    tick: float | None = None

    @property
    def evaluation(self) -> int:
        return 9000 + self.registration

    def view(self, elapsed: float) -> tuple[dict, list[dict], list[dict]]:
        stage = sum(elapsed >= delay for delay in (2, 6, 9))
        judge = self.spec.get("start_judge", True)
        stages = _STAGES if judge else (*_STAGES[:2], ("agent_done", "智能体已做完题。"))
        stage = min(stage, len(stages) - 1)
        status = stages[stage][0]
        events = [{"created_at": (self.created_at + timedelta(seconds=offset)).isoformat(),
                   "event_type": name, "message": message} for offset, (name, message) in enumerate(stages[:stage + 1])]
        ids = self.spec["tasks_subset"]
        attempts = []
        if stage >= 2:
            for index, short_id in enumerate(ids):
                outcome = (index + self.spec["repeat_index"] - 1) % 3
                error = outcome == 2 and status == "done"
                attempts.append({"short_id": short_id, "task": {"short_id": short_id},
                                 "status": "error" if error else status,
                                 "resolved": outcome == 0 if status == "done" and not error else None,
                                 **({"error": "模拟执行错误"} if error else {})})
        run = {**self.spec, "id": self.registration, "evaluation_id": self.evaluation, "status": status,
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
        self.versions = [{"id": index, "label": label, "engine": engine,
                          "created_at": (_SEED_DATE - timedelta(days=5 - index)).isoformat(),
                          "file_size": 12_288_000}
                         for index, (label, engine) in enumerate(_VERSIONS, 1)]
        self.runs: dict[int, MockRun] = {}
        self.uploads: dict[int, bytes] = {}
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
        return run.view(elapsed)

    def _get(self, path: str, query: dict[str, list[str]], *, empty: bool) -> tuple[int, object]:
        if path in {"", "/", "/_mock/status"}:
            return 200, {"ready": True, "run_posts": self.run_posts, "upload_posts": self.upload_posts}
        if path == "/llm/v1/models":
            return 200, {"data": [{"id": model} for model in _GATEWAY_MODELS]}
        if path == "/api/eval-sets":
            return 200, [] if empty else self.suites
        if match := _TASKS_ROUTE.fullmatch(path):
            rows = self.tasks.get(unquote(match[1]))
            return (200, rows) if rows is not None else (404, {"detail": "评测集不存在"})
        if path == "/api/versions":
            limit = _number(query, "limit", 200, maximum=1000)
            return 200, list(reversed(self.versions))[:limit]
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
                return 200, attempts if match[2] == "attempts" else detail
        return 404, {"detail": "找不到这条评测记录或接口"}

    def _post(self, path: str, raw: bytes, content_type: str) -> tuple[int, dict]:
        if match := _ARTIFACT_ROUTE.fullmatch(path):
            version = self._version(unquote(match[1]))
            if version is None:
                return 404, {"detail": "智能体版本不存在"}
            binary = _artifact(raw, content_type)
            self.uploads[version["id"]] = binary
            self.upload_posts += 1
            version.update(file_size=len(binary), file_sha256=sha256(binary).hexdigest())
            return 201, {"sha256": version["file_sha256"], "md5": md5(binary, usedforsecurity=False).hexdigest(),
                         "bytes": len(binary)}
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
            run = MockRun(reg, spec, datetime.now(timezone.utc), self.clock())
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

            def _handle(self) -> None:
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                faults = state.faults | set(query.get("fault", [""])[0].split(","))
                path = url.path
                with state._lock:
                    if path in {"/eval", "/eval/", "/eval/_mock/status"} or path.startswith("/eval/api/"):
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
                            status, result = state._post(path, self.rfile.read(length), self.headers.get("Content-Type", ""))
                    except (ValueError, RecursionError):
                        status, result = 422, {"detail": "请检查发送给模拟平台的参数"}
                    wrapper = query.get("wrap", ["items" if "wrapped" in faults else ""])[0]
                    self._send(status, {wrapper: result} if wrapper in _WRAPPERS and isinstance(result, list) else result)

            def _send(self, status: int, data: object, *, location: str = "") -> None:
                body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        return Handler


def _number(query: dict[str, list[str]], key: str, default: int, *, maximum: int | None = None) -> int:
    value = int(query.get(key, [str(default)])[0])
    if value < 1 or maximum is not None and value > maximum:
        raise ValueError
    return value


def _artifact(body: bytes, content_type: str) -> bytes:
    if content_type == "application/octet-stream":
        return body
    if content_type.startswith("multipart/form-data"):
        message = BytesParser(policy=policy.default).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
        for part in message.iter_parts():
            if part.get_param("name", header="Content-Disposition") == "file":
                return part.get_payload(decode=True)
    raise ValueError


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
