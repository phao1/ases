"""Small end-to-end experiment and its scripted loopback model."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer
from typing import Literal

from ases.agents.isolation import Isolation, work_root
from ases.agents.kernels import KernelSelection
from ases.bench.runners import RunContext, run_many
from ases.bench.schema import Task
from ases.gateway.client import ProxyClient
from ases.gateway.proxy import make_server
from ases.ledger import Ledger
from ases.models import ModelProfile
from ases.platform import rmtree
from ases.privacy import SecretRedactor
from ases.repository import tree_sha256

_FILE = "shop/value.py"
_BEFORE, _AFTER = "VALUE = 7", "VALUE = 8"


def _script(body: dict) -> tuple[str, dict | None]:
    messages = body.get("messages", [])
    system = messages[0].get("content", "") if messages else ""
    text = json.dumps(messages, ensure_ascii=False)
    tools = {tool["function"]["name"]: tool["function"] for tool in body.get("tools") or []}
    if tools:
        edit = "Change VALUE" in text
        if any(message.get("role") == "tool" for message in messages):
            return ("Updated VALUE to 8." if edit else "ANSWER=7"), None
        name = "ases_probe" if "ases_probe" in tools else "edit" if edit else "read"
        fields = tools[name].get("parameters", {}).get("properties", {})
        path_key = next((key for key in ("filePath", "file_path", "path") if key in fields), "path")
        args = {} if name == "ases_probe" else {path_key: _FILE}
        if name == "edit":
            if "filePath" in fields:
                args.update(oldString=_BEFORE, newString=_AFTER)
            elif "file_path" in fields:
                args.update(old_string=_BEFORE, new_string=_AFTER)
            else:
                args["edits"] = [{"oldText": _BEFORE, "newText": _AFTER}]
        tool = {"id": "call_smoke", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        return "", tool
    if "orchestrator of ASES" in system:
        if "changing a Python repository" not in system:
            action = {"action": "answer", "value": 7}
        elif "worker finished" in text or "Cannot finish" in text:
            action = {"action": "done", "summary": "Updated VALUE to 8."}
        else:
            action = {"action": "delegate", "file": _FILE, "instruction": "Change VALUE from 7 to 8."}
        return json.dumps(action), None
    if body.get("response_format"):
        return '{"ok":true}', None
    return ("ANSWER=7" if "VALUE" in text else "OK"), None


def _response(body: dict) -> tuple[str, bytes]:
    text, tool = _script(body)
    usage = {"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220}
    finish = "tool_calls" if tool else "stop"
    header = {"id": "chatcmpl-ases-smoke", "created": 1, "model": body["model"]}
    if not body.get("stream"):
        message = {"role": "assistant", "content": text or None}
        if tool:
            message["tool_calls"] = [tool]
        data = {**header, "object": "chat.completion", "usage": usage,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}]}
        return "application/json", json.dumps(data).encode()
    delta = {"tool_calls": [{"index": 0, **tool}]} if tool else {"content": text}
    events = [{"choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
              for part, reason in [({"role": "assistant"}, None), (delta, None), ({}, finish)]]
    events.append({"choices": [], "usage": usage})
    frames = ["data: " + json.dumps({**header, "object": "chat.completion.chunk", **event}) + "\n\n" for event in events]
    return "text/event-stream", ("".join(frames) + "data: [DONE]\n\n").encode()


@contextmanager
def scripted_model() -> Iterator[ModelProfile]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            mime, data = _response(body)
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield ModelProfile("smoke-fake", f"http://127.0.0.1:{server.server_port}/v1", "ases-smoke", 32_000,
                               max_output=2_048, free=True, timeout_s=15, max_retries=0)
        finally:
            server.shutdown()
            thread.join()


def smoke(kernel: KernelSelection, isolation: Isolation, profile: ModelProfile, key: str | None, *,
          sandbox_tests: bool = False) -> list[tuple[str, Literal["pass", "fail"], str]]:
    redact = SecretRedactor(key, base_url=profile.base_url, header_values=profile.headers().values())
    with TemporaryDirectory(prefix="ases-doctor-") as temp:
        root = Path(temp)
        source, exp = root / "repo", root / "exp"
        (source / "shop").mkdir(parents=True)
        (source / "tests").mkdir()
        (source / _FILE).write_text(_BEFORE + "\n", encoding="utf-8", newline="\n")
        (source / "tests/test_value.py").write_text(
            "from shop.value import VALUE\n\ndef test_value():\n    assert VALUE == 8\n", encoding="utf-8", newline="\n")
        repo = {"kind": "path", "path": str(source), "tree_sha256": tree_sha256(source)}
        tasks = [Task("smoke-qa", "T2", 0, 0, "Read shop/value.py and report VALUE as an integer.",
                      answer=7, tools_mode="readonly", repo=repo),
                 Task("smoke-edit", "T1", 0, 0, "Change VALUE from 7 to 8 in shop/value.py.", repo=repo)]
        ledger, stop = Ledger(exp / "ledger.jsonl"), Event()
        deadline = Timer(120, stop.set)
        deadline.daemon = True
        workspace = work_root(exp) if kernel.local else None
        deadline.start()
        try:
            with make_server(0, key, ledger, 1.0, profile=profile, cancelled=stop) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    port = server.server_port
                    runner = kernel.create(port, exp / "pi", profile=profile, redact=redact, cancelled=stop,
                                           isolation=isolation)
                    ctx = RunContext(exp, ledger, ProxyClient(profile.model, port=port, timeout_s=profile.client_timeout_s),
                                     runner, small_window=min(16_000, profile.context_window),
                                     big_window=min(32_000, profile.context_window), port=port, profile=profile,
                                     kernel=kernel, isolation=isolation if kernel.local else None,
                                     test_isolation=isolation if sandbox_tests else None, redact=redact, cancelled=stop)
                    rows = run_many(["C", "B", "B0"], tasks, ctx, concurrency=1, budget_usd=1.0,
                                    results_path=exp / "results.jsonl")
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            deadline.cancel()
            if workspace is not None:
                rmtree(workspace, ignore_errors=True)
    results = {(row.task_id, row.group): row for row in rows}
    checks = []
    for task, label, groups in (("smoke-qa", "问答", ("C", "B", "B0")), ("smoke-edit", "修改", ("C", "B"))):
        for group in groups:
            row = results.get((task, group))
            ok = bool(row and row.success and row.n_calls > 0)
            reason = row.error or row.meta.get("grade_detail", "") if row else "未运行"
            detail = f"通过，{row.n_calls} 次模型调用" if ok else f"失败，{reason or '请检查模型输出'}"
            checks.append((f"{task}_{group}", "pass" if ok else "fail", f"冒烟 {label} {group} {detail}。"))
    return checks
