#!/usr/bin/env python3
"""Run the eval-agent contract against scripted OpenAI and Anthropic loopback endpoints."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
MODEL = "myai/example-model"
KEY = "synthetic-contract-credential"
PREFIX = "/contract/attempt-route/v1"
PROMPT = 'Set value to 2. Preserve "$(example)" and "two words".'
EDIT = {"file": "value.py", "old": "value = 1", "new": "value = 2"}
Reply = dict | tuple[int, dict]
Responder = Callable[[int, dict, Path], Reply]


def require(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def call(name: str, args: dict | str, ident: str | None = "tool-1") -> dict:
    arguments = args if isinstance(args, str) else json.dumps(args)
    return {"type": "function", "id": ident, "function": {"name": name, "arguments": arguments}}


def completion(*calls: dict, text: str | None = None, reason: str = "stop", prompt_tokens: int = 100) -> dict:
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = list(calls)
        reason = "tool_calls"
    return {"choices": [{"message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 10}}


def invoke(name: str, **args: object) -> dict:
    return completion(call(name, args))


def done(summary: str = "Fixed value.py.") -> dict:
    return invoke("done", summary=summary)


def scripted(*replies: Reply | Callable[[dict, Path], Reply]) -> Responder:
    def respond(number: int, body: dict, root: Path) -> Reply:
        require(number <= len(replies), "The agent made an unexpected additional model request")
        reply = replies[number - 1]
        return reply(body, root) if callable(reply) else reply

    return respond


def user(body: dict) -> str:
    return body["messages"][1]["content"]


def latest_observation(body: dict) -> str:
    return user(body).rsplit("# Observation ", 1)[-1].split("# BOARD", 1)[0]


@dataclass
class Run:
    root: Path
    requests: list[tuple[str, dict]]
    events: list[dict]
    stdout: str
    stderr: str

    @property
    def result(self) -> dict:
        return self.events[-1]

    @property
    def bodies(self) -> list[dict]:
        return [body for _, body in self.requests]

    def value(self) -> str:
        return (self.root / "value.py").read_text(encoding="utf-8")


class Contract:
    def __init__(self, binary: Path | None) -> None:
        self.binary = binary
        self.argv = [str(binary.resolve())] if binary else [sys.executable, "-m", "ases.eval_agent"]

    @contextmanager
    def run(self, respond: Responder, *, files: dict[str, str] | None = None, argv: list[str] | None = None,
            env: dict[str, str | None] | None = None,
            prepare: Callable[[Path], dict[str, str | None]] | None = None, status: int = 0,
            stop_at_bash: bool = False) -> Iterator[Run]:
        requests, failures = [], []
        request_lock = threading.Lock()
        with TemporaryDirectory(prefix="ases-agent-contract-") as directory:
            root = Path(directory) / "app"
            root.mkdir()
            sources = {"value.py": "value = 1\n", **(files or {})}
            for name, text in sources.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")

            class Gateway(BaseHTTPRequestHandler):
                def log_message(self, *_: object) -> None:
                    pass

                def do_POST(self) -> None:
                    try:
                        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                        with request_lock:
                            requests.append((self.path, body))
                            number = len(requests)
                        reply = respond(number, body, root)
                        code, payload = reply if isinstance(reply, tuple) else (200, reply)
                    except Exception as exc:
                        failures.append(str(exc) or type(exc).__name__)
                        code, payload = 422, {"error": "Mock gateway assertion failed"}
                    encoded = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    with suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(encoded)

            with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
                server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                server_thread.start()
                try:
                    port = server.server_port
                    home = root.parent / "home"
                    home.mkdir()
                    environment = {
                        "PATH": os.environ.get("PATH", os.defpath), "HOME": str(home),
                        "PYTHONPATH": str(ROOT / "src"), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
                        "OPENAI_BASE_URL": f"http://127.0.0.1:{port}{PREFIX}", "OPENAI_API_KEY": KEY,
                        **(env or {}), **(prepare(root) if prepare is not None else {}),
                    }
                    environment = {key: value.replace("{PORT}", str(port)) for key, value in environment.items()
                                   if value is not None}
                    args = self.argv + (argv if argv is not None else ["run", "--model", MODEL, PROMPT])
                    with subprocess.Popen(args, cwd=root, env=environment, start_new_session=True, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as agent:
                        try:
                            if stop_at_bash:
                                deadline = time.monotonic() + 30
                                while not (root / "bash-ready").is_file() and agent.poll() is None:
                                    require(time.monotonic() < deadline, "Bash did not start in time for the SIGTERM test")
                                    time.sleep(0.01)
                                require(agent.poll() is None, "The agent exited before SIGTERM")
                                for _ in range(3):
                                    with suppress(ProcessLookupError):
                                        os.killpg(agent.pid, signal.SIGTERM)
                                    time.sleep(0.01)
                            raw_out, raw_err = agent.communicate(timeout=180)
                        except BaseException:
                            with suppress(ProcessLookupError):
                                os.killpg(agent.pid, signal.SIGKILL)
                            agent.communicate(timeout=10)
                            raise
                finally:
                    server.shutdown()
                    server_thread.join()

            require(not failures, f"Mock gateway failed: {failures[0]}" if failures else "")
            stdout, stderr = raw_out.decode("utf-8"), raw_err.decode("utf-8")
            events = [json.loads(line) for line in stdout.splitlines()]
            require(events and events[0]["type"] == "system" and events[0]["subtype"] == "init",
                    "stdout must start with a stream-json system/init record")
            require(events[0]["cwd"] == str(root.resolve()), "system/init reported the wrong checkout")
            require(len({event["session_id"] for event in events}) == 1, "stream session ID changed")
            pending = None
            for event in events[1:-1]:
                require(event["type"] in {"assistant", "user"}, "Unexpected stream-json record")
                block = event["message"]["content"][0]
                if block["type"] == "tool_use":
                    require(pending is None, "Tool use arrived before the previous result")
                    pending = block["id"]
                if block["type"] == "tool_result":
                    require(pending is not None and block["tool_use_id"] == pending, "Tool result ID does not match")
                    pending = None
            result = events[-1]
            require(result["type"] == "result" and pending is None, "Result missing or an open tool call remained")
            require(set(result["usage"]) >= {"input_tokens", "output_tokens", "cache_read_input_tokens"},
                    "Result usage is incomplete")
            require(agent.returncode == status,
                    f"Expected exit {status}, got {agent.returncode} ({result.get('subtype')})")
            require(result["is_error"] == bool(status), "Result error flag disagrees with the exit code")
            yield Run(root, requests, events, stdout, stderr)


def replies(contract: Contract) -> None:
    steps = [
        completion(call("Edit", EDIT, "used"), call("Write", {"file": "ignored.py", "content": "ignored"}, "ignored")),
        completion(call("Write", '{"file":"bad.py","content":', "bad")),
        completion(call("Read", "[]", "array")),
        completion(call("Read", {"file": "value.py"}, None)),
        invoke("UnknownTool"),
        completion(text="", reason="length"),
        (500, {"error": "temporary failure"}), (507, {"error": "temporary failure"}),
        invoke("Read", file="value.py"), completion(text="The fix is in place."),
        completion(text="Verified the change."),
    ]
    with contract.run(scripted(*steps)) as run:
        require(run.value() == "value = 2\n" and not (run.root / "ignored.py").exists(), "Wrong patch after recovery")
        first_replay = run.bodies[1]["messages"][-2:]
        require([entry["id"] for entry in first_replay[0]["tool_calls"]] == ["used"], "Wrong calls replayed")
        require("were not run" in first_replay[1]["content"], "Missing message about skipped calls")
        reasons = ("Malformed", "JSON object", "missing an ID", "Unknown tool", "truncated", "HTTP 500", "HTTP 507")
        for body, reason in zip(run.bodies[2:9], reasons, strict=True):
            require(len(body["messages"]) == 2 and reason in user(body), f"Missing clean recovery for {reason}")
        require("prose without an action" in user(run.bodies[-1]), "Plain prose did not get a correction")
        require(run.result["result"] == "Verified the change.", "Second prose reply did not finish")
    with contract.run(scripted(*([completion(text="No action")] * 8)), status=1) as run:
        require(len(run.requests) == 8 and "consecutive unusable" in run.result["result"], "Wrong invalid-reply limit")


def output_allowance(contract: Contract) -> None:
    def ask(body: dict, root: Path) -> dict:
        match = re.search(r"\br[0-9a-f]{12}\b", user(body))
        require(match, "The repository map exposed no region for ask_region")
        return invoke("ask_region", region=match[0], question="What does value.py do?")

    source = "data = [\n" + "    1, 2, 3, 4, 5, 6, 7, 8,\n" * 400 + "]\n"
    with contract.run(scripted(ask, completion(text='{"kind":"finding","claims":[]}', prompt_tokens=90_000),
                               invoke("Write", file="large.py", content=source), done())) as run:
        require(len(run.requests) == 4 and "tools" not in run.bodies[1], "Expert call missing")
        require(all(body["max_tokens"] == 16_384 for body in run.bodies), "Wrong model output allowance")
        require((run.root / "large.py").read_text() == source, "Large write changed or truncated")


def _serialized_prompt(body: dict) -> int:
    frame = {key: body[key] for key in ("messages", "tools") if key in body}
    return math.ceil(len(json.dumps(frame, ensure_ascii=False, separators=(",", ":"))) / 3.2)


def context_budget(contract: Contract) -> None:
    cap = 100_000
    overflow_at = 22

    def respond(number: int, body: dict, root: Path) -> Reply:
        count = _serialized_prompt(body)
        require(count + body["max_tokens"] <= cap, "Serialized request left insufficient output room")
        if number == overflow_at:
            return 400, {"error": {"message": "maximum context length is 100000; requested 100003"}}
        if number <= 28:
            return invoke("Read", file="quoted.txt", start_line=1, end_line=240)
        return invoke("Edit", **EDIT) if number == 29 else done()

    text = ('"quoted" "\\escaped" "payload" "more" ' * 5 + "\n") * 240
    with contract.run(respond, files={"quoted.txt": text}) as run:
        rejected, retried = run.bodies[overflow_at - 1:overflow_at + 1]
        require(_serialized_prompt(rejected) > 40_000, "Fixture did not fill the context")
        require(_serialized_prompt(retried) < _serialized_prompt(rejected), "Retry did not reduce the prompt")
        require(rejected["messages"][-2:] == retried["messages"][-2:], "Retry lost the valid tool exchange")
        require(run.value() == "value = 2\n", "No patch after context recovery")


def limits(contract: Contract) -> None:
    with contract.run(lambda number, body, root: invoke("LS"), status=1) as run:
        require(run.result["num_turns"] == len(run.requests) == 200, "Step limit is not 200")
        require(run.result["subtype"] == "error_max_turns", "Step limit used the wrong subtype")

    rounds = [{"scope": "code", "ask": f"Describe source behaviour, round {i}"} for i in range(8)]

    def consult(number: int, body: dict, root: Path) -> Reply:
        require(number <= 800, "Call limit exceeded 800 upstream requests")
        if "tools" in body:
            return invoke("consult", question="Describe the implementation", rounds=rounds)
        return completion(text='{"kind":"finding","claims":[],"requests":[]}')

    with contract.run(consult, status=1) as run:
        require(len(run.requests) == 800 and run.result["num_turns"] < 200, "Call limit is not 800")
        require(run.result["subtype"] == "error_max_turns", "Call limit used the wrong subtype")


def bash(contract: Contract) -> None:
    command = """test -z "${OPENAI_BASE_URL+x}${OPENAI_API_KEY+x}${ANTHROPIC_AUTH_TOKEN+x}${ASES_CHILD_TEST+x}" &&
test -z "${OPENCODE_CONFIG_CONTENT+x}${_MEI_CONTRACT+x}${STATICX_CONTRACT+x}" &&
test -n "$NO_PROXY" && test -n "$NODE_EXTRA_CA_CERTS" &&
printf 'value = 2\n' > value.py && rm removed.txt && printf 'new\n' > added.txt &&
printf 'HEAD\n'; printf '%040000d\n' 0; printf 'TAIL\n' >&2"""
    environment = {"ASES_CHILD_TEST": "fixture", "OPENCODE_CONFIG_CONTENT": "{}", "_MEI_CONTRACT": "fixture",
                   "STATICX_CONTRACT": "fixture", "NODE_EXTRA_CA_CERTS": "/missing-contract-ca.pem"}
    sleep = "(sleep 1; printf 'leaked' > leaked.txt) & wait"
    with contract.run(scripted(invoke("Bash", command="sh check.sh"), invoke("Bash", command=command),
                               invoke("Bash", command="sh check.sh"), invoke("Bash", command=sleep, timeout=0.2),
                               done()), env=environment,
                      files={"check.sh": "grep -qx 'value = 2' value.py\n", "removed.txt": "old\n"}) as run:
        first, changed, last, timeout = [latest_observation(body) for body in run.bodies[1:]]
        require("Bash exit code 1" in first and "Bash exit code 0" in last, "Tests did not go from failing to passing")
        require(all(word in changed for word in ("HEAD", "TAIL", "output truncated", "added.txt", "removed.txt", "value.py")),
                "Bash output or tracked changes are incomplete")
        require("timed out" in timeout, "Bash did not report its timeout")
        require(run.value() == "value = 2\n" and not (run.root / "removed.txt").exists(), "Bash patch missing")
        time.sleep(1)
        require(not (run.root / "leaked.txt").exists(), "A timed-out Bash descendant kept running")


def _git_fixture(root: Path) -> dict[str, str]:
    (root / ".git").mkdir()
    directory = root.parent / "bin"
    directory.mkdir()
    git = directory / "git"
    trace = shlex.quote(str(root.parent / "git-trace"))
    git.write_text(f"""#!/bin/sh
printf '%s\n' "${{LD_LIBRARY_PATH-unset}}" >> {trace}
exit 1
""")
    git.chmod(0o755)
    return {"PATH": str(directory) + os.pathsep + os.environ.get("PATH", os.defpath)}


def library_path(contract: Contract) -> None:
    for original in ("/tmp/contract-system-lib", None):
        def prepare(root: Path) -> dict[str, str | None]:
            settings = _git_fixture(root)
            if contract.binary is not None:
                return {**settings, "LD_LIBRARY_PATH": original}
            # In source mode, reproduce the bootloader's starting environment before importing the agent.
            site = root.parent / "sitecustomize.py"
            site.write_text("import sys\nsys.frozen = True\n")
            return {**settings, "PYTHONPATH": os.pathsep.join((str(site.parent), str(ROOT / "src"))),
                    "LD_LIBRARY_PATH": "/tmp/_MEI-contract", "LD_LIBRARY_PATH_ORIG": original}

        with contract.run(scripted(invoke("Edit", **EDIT), done()), prepare=prepare) as run:
            traces = (run.root.parent / "git-trace").read_text().splitlines()
            require(traces and set(traces) == {original or "unset"}, "Indexing git inherited the bootloader path")


def model_ids(contract: Contract) -> None:
    route = "runner/team/model"
    env = {"OPENCODE_CONFIG_CONTENT": '{"provider":{"runner":{}}}'}
    with contract.run(scripted((404, {"error": {"message": "model not found"}}), invoke("Edit", **EDIT), done()),
                      argv=["run", "--model", route, PROMPT], env=env) as run:
        require(run.events[0]["model"] == route, "Init lost the requested route")
        require([body["model"] for body in run.bodies] == ["team/model", route, route], "Model fallback was not remembered")
        require(all(path == PREFIX + "/chat/completions" for path, _ in run.requests), "OpenAI path prefix changed")

    def anthropic(name: str, args: dict, ident: str | None) -> Reply:
        block = {"type": "tool_use", "name": name, "input": args}
        if ident is not None:
            block["id"] = ident
        return {"content": [block], "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 2}}

    env = {"OPENAI_BASE_URL": None, "OPENAI_API_KEY": None, "ANTHROPIC_AUTH_TOKEN": KEY,
           "ANTHROPIC_BASE_URL": "http://127.0.0.1:{PORT}/contract/anthropic-route"}
    with contract.run(scripted(anthropic("Read", {"file": "value.py"}, None), anthropic("Edit", EDIT, "edit1"),
                               anthropic("done", {"summary": "Edited"}, "done1")), env=env) as run:
        require(all(path == "/contract/anthropic-route/v1/messages" and body["model"] == "example-model"
                    for path, body in run.requests), "Anthropic path or model is incorrect")
        require(len(run.bodies[1]["messages"]) == 1, "Malformed Anthropic tool call was replayed")
        require(run.bodies[2]["messages"][-1]["content"][0]["tool_use_id"] == "edit1", "Valid Anthropic pair lost")


def redaction(contract: Contract) -> None:
    for key, expected in (("EMPTY", "EMPTY"), (KEY, "[REDACTED]")):
        update = EDIT | {"new": f"value = {key}\npath = '/tiny'"}
        env = {"OPENAI_API_KEY": key, "OPENAI_BASE_URL": "http://127.0.0.1:{PORT}/tiny/v1"}
        with contract.run(scripted(invoke("Edit", **update), done(f"Updated {key}")), env=env) as run:
            require(run.value() == f"value = {expected}\npath = '/tiny'\n", "Redaction changed the wrong code")
            require(KEY not in run.stdout + run.stderr, "A synthetic credential was exposed in the stream")


def absolute_paths(contract: Contract) -> None:
    steps = [
        lambda body, root: invoke("Read", file=str(root / "value.py")),
        lambda body, root: invoke("LS", prefix=str(root)),
        lambda body, root: invoke("Grep", pattern="value = 1", path=str(root / "value.py")),
        lambda body, root: invoke("read", address=str(root / "value.py") + ":L1-1"),
        lambda body, root: invoke("Write", file=str(root.parent / "outside.py"), content="outside"),
        lambda body, root: invoke("Write", file=str(root / "added.py"), content="data = 0\n"),
        lambda body, root: invoke("Edit", **(EDIT | {"file": str(root / "value.py")})),
        done(),
    ]
    with contract.run(scripted(*steps)) as run:
        expected = ("1: value = 1", "Files matching ''", "matches in 1 files", "# value.py:L1-1",
                    "within the task workdir", "Created added.py", "replace applied")
        for body, message in zip(run.bodies[1:], expected, strict=True):
            require(message in latest_observation(body), f"Absolute path test missed {message}")
        require(run.value() == "value = 2\n" and (run.root / "added.py").is_file(), "In-tree path changes missing")
        require(not (run.root.parent / "outside.py").exists(), "An external absolute path was written")


def functions(contract: Contract) -> None:
    existing = invoke("Write", file="value.py", content="Wrong", scratchpad="Keep this plan")
    legacy = completion(text=json.dumps({"action": "replace", "args": EDIT}))
    with contract.run(scripted(existing, invoke("Read", file="long.txt"), legacy, done()),
                      files={"long.txt": "a" * 2_400 + "\nfinal line\n"}) as run:
        first = run.bodies[0]
        schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in first["tools"]}
        require(set(schemas) == {"Read", "Edit", "Write", "LS", "Grep", "Bash", "read_symbol", "callers", "impact",
                                 "read", "expand", "ask_region", "consult", "board", "done"}, "Function set incomplete")
        for schema in schemas.values():
            require(schema["properties"]["scratchpad"]["type"] == "string" and "scratchpad" not in schema["required"],
                    "Scratchpad must be an optional string")
        system = first["messages"][0]["content"]
        require("Call exactly one function" in system and "Call exactly one function" in user(first),
                "The system and turn instructions disagree")
        require("run_tests" not in system + user(first) and "tests with Bash" in system, "Wrong test guidance")
        require("Use Edit" in user(run.bodies[1]) and "Keep this plan" in user(run.bodies[2]), "Write or scratchpad feedback missing")
        require("full result is in the latest Observation" in run.bodies[2]["messages"][-1]["content"]
                and "final line" in user(run.bodies[2]), "Truncated replay did not direct the model to the observation")
        require(run.value() == "value = 2\n", "Legacy JSON action did not work")


def packaged_abilities(contract: Contract) -> None:
    with TemporaryDirectory(prefix="ases-agent-abilities-") as directory:
        binary = Path(directory) / "ases-agent"
        subprocess.run([sys.executable, "-m", "ases.eval_agent", "eval", "package", "--out", str(binary),
                        "--abilities", "board"],
                       cwd=ROOT, env={"PATH": os.environ.get("PATH", os.defpath), "PYTHONPATH": str(ROOT / "src")},
                       check=True, capture_output=True)
        with Contract(binary).run(scripted(invoke("ask_region", region="r0", question="Find the source"),
                                           invoke("board", op="query"), invoke("Edit", **EDIT), done())) as run:
            body = run.bodies[0]
            names = [schema["function"]["name"] for schema in body["tools"]]
            require(set(names) == {"Read", "Edit", "Write", "LS", "Grep", "Bash", "board", "done"},
                    "The package still offers disabled tools")
            require(names == run.events[0]["tools"], "Init tools differ from the request schemas")
            require("Repository map" not in user(body) and "Unknown tool name" in user(run.bodies[1]),
                    "The package exposed a disabled tool or the repository map")
            require(run.result["ases"]["abilities"] == ["board"] and run.value() == "value = 2\n",
                    "The packaged ability settings are missing from the result")


def no_change(contract: Contract) -> None:
    with contract.run(scripted(done("First"), done("No patch available"))) as run:
        require(len(run.requests) == 2 and "No files have changed" in user(run.bodies[1]), "Missing first done refusal")
        require(run.result["result"] == "No patch available", "Second done did not finish")


def lazy_index(contract: Contract) -> None:
    git_calls = []

    def respond(number: int, body: dict, root: Path) -> Reply:
        git_calls.append(len((root.parent / "git-trace").read_text().splitlines()))
        return scripted(invoke("board", op="note", text="Initial value", addresses=["value.py"]),
                        invoke("Edit", **EDIT), invoke("board", op="query", filter="stale"),
                        invoke("Read", file="value.py"), invoke("read", address="sym:value.value"), done())(number, body, root)

    with contract.run(respond, prepare=_git_fixture) as run:
        require(len(set(git_calls[:-1])) == 1 and git_calls[-1] > git_calls[0], "Index refreshed at the wrong time")
        require("[stale" in user(run.bodies[3]), "Board was not invalidated immediately")


def runtime(contract: Contract) -> None:
    env = {"PYTHONIOENCODING": "latin-1", "SSL_CERT_FILE": "/missing-contract-ssl.pem",
           "NODE_EXTRA_CA_CERTS": "/missing-contract-node.pem", "HTTP_PROXY": "http://127.0.0.1:9",
           "http_proxy": "http://127.0.0.1:9"}
    with contract.run(scripted(invoke("Edit", **(EDIT | {"new": "value = 2  # 中文"})), done("已修复")), env=env) as run:
        require("已修复" in run.stdout and "中文" in run.stderr, "UTF-8 output was not enforced")
        require(all(f"warning: {name}" in run.stderr for name in ("SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")),
                "Missing CA warnings")
    shell = "(sleep 1; printf 'leaked' > leaked.txt) & printf 'ready' > bash-ready; sleep 20"
    with contract.run(scripted(invoke("Bash", command=shell)), status=143, stop_at_bash=True) as run:
        require("SIGTERM" in run.result["result"], "Termination did not finish with a signal result")
        time.sleep(1)
        require(not (run.root / "leaked.txt").exists(), "SIGTERM left the Bash process group running")


def launch_arguments(contract: Contract) -> None:
    prompt = '-mfoo crashes when value is missing. Keep "$(literal)" intact.'
    for argv in (["run", "--model", MODEL, prompt], ["-p", prompt, "--model", MODEL, "--dangerously-skip-permissions"]):
        with contract.run(scripted(invoke("Edit", **EDIT), done()), argv=argv) as run:
            require(prompt in user(run.bodies[0]), "Prompt changed during argument parsing")
            require(run.events[0]["model"] == MODEL, "Init model disagrees with the launch argument")


CHECKS = [
    ("Recover model replies", replies), ("16384 output tokens, including experts", output_allowance),
    ("Context budgeting and retry", context_budget), ("Step and call limits", limits),
    ("Bash tests, edits, environment and timeout", bash), ("Restore library path before git", library_path),
    ("Model routing and Anthropic translation", model_ids), ("Placeholder and credential redaction", redaction),
    ("Absolute checkout paths", absolute_paths), ("Function protocol and scratchpad", functions),
    ("Ability settings in the packaged executable", packaged_abilities),
    ("One refusal to finish without edits", no_change), ("Lazy index and immediate board invalidation", lazy_index),
    ("CA warnings, UTF-8, proxy and repeated SIGTERM", runtime), ("Both launch shapes and dash-leading prompts", launch_arguments),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, help="Path to a built ases-agent (default: python -m ases.eval_agent)")
    args = parser.parse_args()
    if args.binary is not None and not args.binary.is_file():
        parser.error("--binary must name an existing file")
    contract = Contract(args.binary)
    failures = 0
    print(f"{'Item':<5} {'Status':<6} Check", flush=True)
    for number, (title, check) in enumerate(CHECKS, 1):
        try:
            check(contract)
        except Exception as exc:
            failures += 1
            print(f"{number:<5} {'FAIL':<6} {title} ({exc})", flush=True)
        else:
            print(f"{number:<5} {'PASS':<6} {title}", flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
