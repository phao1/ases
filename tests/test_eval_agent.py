import hashlib
import io
import json
import os
import re
import signal
import socket
import sys
from contextlib import nullcontext
from dataclasses import replace
from itertools import repeat
from pathlib import Path
from threading import Barrier
from urllib.error import HTTPError
from unittest.mock import Mock

import pytest

from ases import abilities, cli, cli_solve, eval_agent, eval_bundle, eval_opencode, eval_patch
from ases import eval_tools, eval_trace, eval_transport, platform
from ases.bench.schema import Task
from ases.core import git_patch, orchestrator
from ases.core.bash import BashResult, run_bash
from ases.core.edit_history import ReadHistory
from ases.core.edit_opening import select_regions
from ases.core.edit_recovery import EditRecovery
from ases.core.handoff import Address, Claim, HandoffRecorder
from ases.core.protocol import Action
from ases.core.techniques import Techniques
from ases.gateway.chat import estimate_prompt
from ases.gateway.client import ContextOverflow, FakeClient
from ases.index.partition import Region


_SUITE = "python -m pytest -q"
_PY_PASS = BashResult("Bash exit code 0.\n1 passed in 0.01s\n", returncode=0)


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch, tmp_path):
    # Successful model scripts include an explicit full-suite turn. Never run host pytest.
    real_bash = eval_agent.run_bash

    def fixture_bash(root, args, *rest, **kwargs):
        if args.get("command") == _SUITE:
            return _PY_PASS
        return real_bash(root, args, *rest, **kwargs)

    monkeypatch.setattr(eval_agent, "run_bash", fixture_bash)
    # Never discover the developer's or CI runner's real OpenCode settings.
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "test-home"))
    for name in ("XDG_CONFIG_HOME", "OPENCODE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    for name in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENAI_BASE_URL", "OPENAI_API_KEY",
                 "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL", "ASES_MODEL", "ASES_UPSTREAM_BASE_URL",
                 "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "ASES_TRACE_DIR"):
        monkeypatch.delenv(name, raising=False)


def test_opencode_run_applies_edits_without_external_workers(tmp_path, monkeypatch, capsys):
    source = tmp_path / "value.js"
    source.write_text("export const value = 1;\n", encoding="utf-8")
    settings = tmp_path / "provider.json"
    settings.write_text(json.dumps({"provider": {"myai": {"options": {"baseURL": "http://fixture.invalid/v1",
                        "apiKey": "test-credential"}, "models": {"selected": {"id": "upstream-model",
                        "limit": {"context": 32_000, "output": 1_500}}}}}}), encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", str(settings))
    monkeypatch.setattr("sys.stdin", io.StringIO("Update the value to 2."))
    monkeypatch.chdir(tmp_path)

    actions = [("read_file", {"file": settings.name}), ("replace", {"file": source.name, "old": "= 1", "new": "= 2"}),
               ("bash", {"command": _SUITE}), ("done", {"summary": "Updated value.js"})]
    fake = FakeClient([json.dumps({"action": action, "args": args}) for action, args in actions])
    gateway = Mock(return_value=nullcontext(Mock(server_port=1)))
    monkeypatch.setattr(cli_solve, "make_server", gateway)
    client = Mock(return_value=fake)
    monkeypatch.setattr(eval_agent, "EvalToolClient", client)

    assert eval_agent.main(["run", "--pure", "--format", "json", "-m", "myai/selected"]) == 0
    stdout, stderr = capsys.readouterr()
    events = [json.loads(line) for line in stdout.splitlines()]
    assert [e["type"] for e in events] == ["step_start", "text", "step_finish"]
    assert events[1]["part"]["text"] == "Updated value.js" and events[-1]["part"]["reason"] == "stop"
    assert len({e["part"]["messageID"] for e in events}) == 1
    assert source.read_text() == "export const value = 2;\n"
    assert set(tmp_path.iterdir()) == {source, settings}
    assert "replace" in stderr and "test-credential" not in stdout + stderr + json.dumps(fake.calls)
    assert all(c["window"] == eval_tools.prompt_window(32_000) for c in fake.calls)
    assert "Update the value to 2." in json.dumps(fake.calls[0]["messages"])
    assert "Call exactly one function" in fake.calls[0]["messages"][0]["content"]
    assert client.call_args.kwargs["model"] == "upstream-model"
    assert client.call_args.kwargs["context_window"] == 32_000
    assert gateway.call_args.kwargs["profile"].base_url == "http://fixture.invalid/v1"
    assert gateway.call_args.args[1] == "test-credential"


def test_run_persists_trace_under_configured_dir(tmp_path, monkeypatch, capsys):
    source = tmp_path / "value.js"
    source.write_text("export const value = 1;\n", encoding="utf-8")
    settings = tmp_path / "provider.json"
    settings.write_text(json.dumps({"provider": {"myai": {"options": {"baseURL": "http://fixture.invalid/v1",
                        "apiKey": "test-credential"}, "models": {"selected": {"id": "upstream-model",
                        "limit": {"context": 32_000, "output": 1_500}}}}}}), encoding="utf-8")
    trace_dir = tmp_path / "collected" / "traces"
    monkeypatch.setenv("OPENCODE_CONFIG", str(settings))
    monkeypatch.setenv("ASES_TRACE_DIR", str(trace_dir))
    monkeypatch.setattr("sys.stdin", io.StringIO("Update the value to 2."))
    monkeypatch.chdir(tmp_path)

    actions = [("read_file", {"file": settings.name}), ("replace", {"file": source.name, "old": "= 1", "new": "= 2"}),
               ("bash", {"command": _SUITE}), ("done", {"summary": "Updated value.js"})]
    fake = FakeClient([json.dumps({"action": action, "args": args}) for action, args in actions])
    monkeypatch.setattr(cli_solve, "make_server", Mock(return_value=nullcontext(Mock(server_port=1))))
    monkeypatch.setattr(eval_agent, "EvalToolClient", Mock(return_value=fake))

    assert eval_agent.main(["run", "--pure", "--format", "json", "-m", "myai/selected"]) == 0
    capsys.readouterr()

    jsonl = list(trace_dir.glob("*.jsonl"))
    spans = list(trace_dir.glob("*.spans.json"))
    assert len(jsonl) == 1 and len(spans) == 1
    run_stem = jsonl[0].name[: -len(".jsonl")]
    assert spans[0].name == run_stem + ".spans.json"
    events = [json.loads(line) for line in jsonl[0].read_text(encoding="utf-8").splitlines()]
    assert events and all({"name", "ph", "ts"} <= set(event) for event in events)
    tree = json.loads(spans[0].read_text(encoding="utf-8"))
    assert tree["run"]["run_id"] == run_stem and tree["run"]["outcome"] == "ok"
    assert isinstance(tree["steps"], list) and tree["steps"]


def test_trace_dir_is_on_by_default_and_env_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("ASES_TRACE_DIR", raising=False)
    state = tmp_path / "state"
    assert eval_agent._trace_dir(state) == state / "traces"
    monkeypatch.setenv("ASES_TRACE_DIR", str(tmp_path / "collected"))
    assert eval_agent._trace_dir(state) == tmp_path / "collected"


def test_inline_provider_and_env_only_routes(monkeypatch):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"model": "myai/team/model", "provider": {
        "myai": {"options": {"baseURL": "http://proxy.invalid/prefix/v1", "apiKey": "{env:RUNNER_TEST_KEY}"}}}}))
    monkeypatch.setenv("RUNNER_TEST_KEY", "test-only")
    selected = eval_agent._model(None)
    assert selected.profile.base_url == "http://proxy.invalid/prefix/v1"
    assert (selected.route, selected.profile.model, selected.key, selected.anthropic) == (
        "myai/team/model", "team/model", "test-only", False)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://attempt.invalid/route/v1")
    selected = eval_agent._model(None)
    assert selected.profile.base_url == "http://attempt.invalid/route/v1"
    assert (selected.profile.model, selected.key, selected.anthropic) == ("team/model", None, False)
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "not valid JSON")
    monkeypatch.setenv("ANTHROPIC_MODEL", "myai/default")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://messages.invalid/prefix")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "messages-test")
    assert eval_agent._model("myai/cli").profile.model == "cli"
    assert eval_agent._model("namespace/cli").profile.model == "namespace/cli"
    monkeypatch.delenv("OPENAI_BASE_URL")
    selected = eval_agent._model(None)
    assert selected.profile.base_url == "http://messages.invalid/prefix"
    assert (selected.profile.model, selected.key, selected.anthropic) == ("default", "messages-test", True)


def _default_provider(root, *, name="opencode.json", url="http://attempt.invalid/route/v1"):
    root.mkdir(parents=True, exist_ok=True)
    source = root / name
    source.write_text(json.dumps({"provider": {"myai": {"options": {"baseURL": url}}}}), encoding="utf-8")
    return source


@pytest.mark.parametrize("location", ["xdg", "home", "dot", "custom"])
def test_default_provider_locations_and_model_selection(tmp_path, monkeypatch, location):
    home = tmp_path / "test-home"
    if location == "xdg":
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        folder = tmp_path / "xdg" / "opencode"
        _default_provider(home / ".config/opencode", url="http://unused.invalid")
    elif location == "custom":
        folder = tmp_path / "mounted"
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(folder))
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", " ")
    else:
        folder = home / (".opencode" if location == "dot" else ".config/opencode")
    path = _default_provider(folder)
    selected = eval_agent._model("myai/team/model", window=200_000)
    assert selected.profile.base_url == "http://attempt.invalid/route/v1"
    assert selected.profile.model == "team/model" and path in selected.profile.private_paths()


def test_default_files_merge_jsonc_and_preserve_url_strings(tmp_path, monkeypatch):
    folder = tmp_path / "test-home/.config/opencode"
    legacy = _default_provider(folder, name="config.json", url="http://obsolete.invalid")
    config = _default_provider(folder)
    overlay = folder / "opencode.jsonc"
    overlay.write_text(r'''{
        // OpenCode accepts JSONC, even with a final comma.
        "model": "myai/short",
        "provider": {"myai": {
            "options": {"baseURL": "http://fixture.invalid/a//b/v1", "apiKey": "{env:MOCK_AUTH}",},
            /* preserve comment characters inside quoted strings */
            "models": {"short": {"id": "upstream", "limit": {"context": 64000, "output": 3000,},},},
        }},
        "ignored": "quote \" /* not a comment */ ,} //",
    }''', encoding="utf-8-sig")
    monkeypatch.setenv("MOCK_AUTH", "test-only")
    selected = eval_agent._model(None, window=200_000)
    assert (selected.route, selected.profile.model) == ("myai/short", "upstream")
    assert selected.profile.base_url == "http://fixture.invalid/a//b/v1" and selected.key == "test-only"
    assert (selected.profile.context_window, selected.profile.max_output) == (64_000, 3000)
    assert {legacy, config, overlay} <= set(selected.profile.private_paths())
    assert "test-only" not in repr(selected) and "fixture.invalid" not in repr(selected)


@pytest.mark.parametrize("key", ["OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "ASES_UPSTREAM_BASE_URL",
                                 "OPENCODE_CONFIG_CONTENT", "OPENCODE_CONFIG"])
def test_explicit_endpoints_do_not_load_broken_user_defaults(tmp_path, monkeypatch, key):
    default = _default_provider(tmp_path / "test-home/.config/opencode")
    default.write_text("broken", encoding="utf-8")
    endpoint = "https://explicit.invalid/attempt/v1"
    if key.startswith("OPENCODE_"):
        path = _default_provider(tmp_path / "explicit", url=endpoint)
        monkeypatch.setenv(key, str(path) if key == "OPENCODE_CONFIG" else path.read_text(encoding="utf-8"))
    else:
        monkeypatch.setenv(key, endpoint)
    selected = eval_agent._model("myai/route", window=1_000_000)
    assert selected.profile.base_url == endpoint
    assert selected.anthropic == (key == "ANTHROPIC_BASE_URL")
    assert default not in selected.profile.private_paths()


def test_provider_defaults_fill_partial_runner_config_without_crossing_endpoints(tmp_path, monkeypatch):
    folder = tmp_path / "test-home/.config/opencode"
    config = _default_provider(folder)
    config.write_text(json.dumps({"provider": {"myai": {"options": {
        "baseURL": "http://old.invalid/v1", "apiKey": "{env:UNAVAILABLE_ON_PURPOSE}"}}}}), encoding="utf-8")
    _default_provider(folder, name="opencode.jsonc", url="{env:MOCK_ENDPOINT}")
    monkeypatch.setenv("MOCK_ENDPOINT", "http://current.invalid/route/v1")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"provider": {
        "myai": {"models": {"short": {"id": "resolved", "limit": {"context": 55000}}}}}}))
    selected = eval_agent._model("myai/short", window=200_000)
    assert selected.profile.base_url == "http://current.invalid/route/v1" and selected.key is None
    assert (selected.profile.model, selected.profile.context_window) == ("resolved", 55000)


def test_user_config_errors_are_safe_and_checkout_cannot_redirect_requests(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _default_provider(tmp_path)
    _default_provider(tmp_path / ".opencode")
    info = {}
    with pytest.raises(ValueError, match="Supply OPENAI_BASE_URL"):
        eval_agent._model("myai/model", telemetry=info)
    assert info == {"opencode_config": "no_default_file"}
    source = _default_provider(tmp_path / "test-home/.config/opencode")
    with pytest.raises(ValueError, match="Supply OPENAI_BASE_URL"):
        eval_agent._model("different/model", telemetry=info)
    assert info["opencode_config"] == "provider_not_found"
    source.write_text('{"provider":{"myai":{}}}', encoding="utf-8")
    with pytest.raises(ValueError, match="Supply OPENAI_BASE_URL"):
        eval_agent._model("myai/model", telemetry=info)
    assert info["opencode_config"] == "no_base_url"
    source.write_text('{"private-marker":', encoding="utf-8")
    assert eval_agent.main(["run", "--model", "myai/model", "Fix"]) == 1
    out, err = capsys.readouterr()
    assert "private-marker" not in out + err and str(source) not in out + err
    assert eval_trace.parse(out)["summary"]["startup_code"] == "invalid_default_config"


def test_missing_proxy_fails_before_solving(tmp_path, capsys):
    assert cli.main(["agent", "--dir", str(tmp_path), "--format", "json", "-m", "myai/m", "Fix it"]) == 1
    event = json.loads(capsys.readouterr().out)
    assert event["type"] == "error" and "OPENAI_BASE_URL" in event["error"]["data"]["message"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", [False, True])
def test_runner_argv_stream_and_tool_exchange(tmp_path, monkeypatch, capsys, failure):
    source = tmp_path / "value.py"
    source.write_text("value = 1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1/internal/attempt/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    monkeypatch.setenv("OPENCODE_CONFIG", str(tmp_path / "missing-provider.json"))
    prompt = "Set value to 2.\nPreserve this literal argument: $(example) and \"two words\"."
    ledgers, requests = [], []

    def server(port, key, ledger, budget, **kwargs):
        ledgers.append(ledger)
        return nullcontext(Mock(server_port=1))

    def request(self, body, *, run_id, window):
        requests.append(body)
        if len(requests) == 2 and failure:
            raise RuntimeError("upstream failed at /internal/attempt/v1 with fixture-only")
        ledgers[0].record({"run_id": run_id, "prompt_tokens": 13, "cache_miss": 10, "cache_hit": 3,
                           "completion_tokens": 4, "secs": 0.25})
        if len(requests) == 1:
            call = {"type": "function", "id": "call-1", "function": {"name": "Edit", "arguments":
                    json.dumps({"file": "value.py", "old": "value = 1", "new": "value = 2"})}}
            message = {"role": "assistant", "tool_calls": [call], "content": None}
        elif len(requests) == 2:
            message = _suite()["choices"][0]["message"]
        else:
            message = {"role": "assistant", "content": '{"action":"done","args":{"summary":"Updated value.py"}}'}
        return json.dumps({"choices": [{"message": message}]}).encode()

    monkeypatch.setattr(cli_solve, "make_server", server)
    monkeypatch.setattr(eval_tools.EvalToolClient, "request", request)
    assert eval_agent.main(["run", "--model", "myai/team/model", prompt]) == int(failure)
    stdout, stderr = capsys.readouterr()
    events = [json.loads(line) for line in stdout.splitlines()]
    assert prompt in requests[0]["messages"][1]["content"]
    assert all(r["model"] == "team/model" and r["max_tokens"] == 16_384 for r in requests)
    assert set(t["function"]["name"] for t in requests[0]["tools"]) == {
        "Read", "Edit", "Write", "LS", "Grep", "Bash", "read_symbol", "callers", "impact", "read",
        "expand", "ask_region", "consult", "board", "done",
    }
    assert source.read_text() == "value = 2\n" and set(tmp_path.iterdir()) == {source}
    assert all(e["session_id"] == events[0]["session_id"] for e in events)
    after_edit = [] if failure else ["assistant", "user", "assistant"]
    assert [e["type"] for e in events] == ["system", "assistant", "user", *after_edit, "result"]
    assert events[0]["cwd"] == str(tmp_path)
    assert events[0]["model"] == "myai/team/model"
    use = events[1]["message"]["content"][0]
    observed = events[2]["message"]["content"][0]
    assert use["name"] == "Edit" and use["input"]["file"] == "value.py"
    assert use["id"] == observed["tool_use_id"] == requests[1]["messages"][-1]["tool_call_id"] == "call-1"
    assert observed["content"].startswith("replace applied") and requests[1]["messages"][-1]["content"] == observed["content"]
    last = events[-1]
    turns = 1 if failure else 3
    assert last["num_turns"] == turns and last["is_error"] is failure
    assert last["usage"] == {"input_tokens": 10 * turns, "output_tokens": 4 * turns,
                             "cache_read_input_tokens": 3 * turns, "cache_creation_input_tokens": 0}
    assert last["duration_api_ms"] == 250 * turns and "fixture-only" not in stdout + stderr
    measured = {} if failure else {
        "expansions": 0, "max_depth": 0, "unused_expansions": 0, "location_cost": None,
        "unused_expansion_rate": None, "retrievals": 0, "retrieval_hits": 0, "retrieval_tokens": 0,
        "wasted_tokens": 0, "repeat_retrievals": 0, "retrieval_hit_rate": None, "wasted_token_share": None,
    }
    assert last["ases"] == {"abilities": list(abilities.ALL), "regions": 1,
                            "calls": {"main": turns, "expert": 0, "consult": 0}, "splits": 0, **measured}
    assert "/internal/attempt" not in stdout + stderr


def test_messages_transport_preserves_tool_pairs_and_usage():
    req = {"model": "myai/model", "max_tokens": 90, "tools": list(eval_tools.TOOLS.values()), "messages": [
        {"role": "system", "content": "instructions"}, {"role": "user", "content": "task"},
        {"role": "assistant", "tool_calls": [{"id": "read1", "function": {"name": "Read", "arguments": '{"file":"a"}'}}]},
        {"role": "tool", "tool_call_id": "read1", "content": "observation"}]}
    msg = eval_transport._messages_request(req)
    assert msg["model"] == req["model"] and msg["system"] == "instructions"
    assert msg["tools"][0]["input_schema"] == req["tools"][0]["function"]["parameters"]
    assert msg["messages"][-2]["content"][0] == {"type": "tool_use", "name": "Read", "id": "read1", "input": {"file": "a"}}
    assert msg["messages"][-1]["content"][0]["tool_use_id"] == "read1"
    converted = eval_transport._chat_response({"content": msg["messages"][-2]["content"], "stop_reason": "tool_use",
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 4, "output_tokens": 2}})
    assert converted["choices"][0]["message"]["tool_calls"][0]["id"] == "read1"
    assert converted["usage"] == {"prompt_tokens": 17, "completion_tokens": 2, "prompt_cache_hit_tokens": 3,
                                  "prompt_cache_miss_tokens": 14, "cache_creation_input_tokens": 4}


def test_sigterm_finishes_the_stream_and_ignores_repeated_signals(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://example.invalid/v1")

    def during_solve(*args, **kwargs):
        try:
            signal.raise_signal(signal.SIGTERM)
        except Exception:
            pytest.fail("SIGTERM reached the solver's Exception handler")
        finally:
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(eval_agent, "solve_workspace", during_solve)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        assert eval_agent.main(["run", "--dir", str(tmp_path), "-m", "myai/test", "Task"]) == 128 + signal.SIGTERM
        # A repeated request during interpreter shutdown must not replace exit code 143.
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, previous)
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["type"] == "result" and events[-1]["is_error"] and "SIGTERM" in events[-1]["result"]


def _call(name, args, ident="tool-1"):
    return {"id": ident, "type": "function", "function": {"name": name, "arguments": args if isinstance(args, str)
             else json.dumps(args)}}


def _reply(*calls, text=None, finish=None, input_tokens=100):
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = list(calls)
    return {"choices": [{"message": message, "finish_reason": finish or ("tool_calls" if calls else "stop")}],
            "usage": {"prompt_tokens": input_tokens, "completion_tokens": 10}}


def _function(name, **args):
    return _reply(_call(name, args))


def _edit(**args):
    return _function("Edit", **({"file": "value.py", "old": "value = 1", "new": "value = 2"} | args))


def _suite():
    return _function("Bash", command=_SUITE)


def _done(summary="Finished"):
    return _function("done", summary=summary)


@pytest.fixture
def mock_attempt(monkeypatch, request, tmp_path, capsys):
    def no_socket(*args, **kwargs):
        raise PermissionError("The evaluation agent tests use an in-process gateway")

    monkeypatch.setattr(socket, "socket", no_socket)
    request.getfixturevalue("loopback_http")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1/mock-attempt/fixture-route/v1")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "value.py").write_text("value = 1\n", encoding="utf-8")

    def run(replies, *, argv=None, status=0, inspect=None, capture=True):
        requests = []
        replies = iter(replies)

        def open_request(request, *, timeout):
            body = json.loads(request.data)
            requests.append((request, body))
            if inspect is not None:
                inspect(len(requests), body)
            reply = next(replies, (418, {"error": "Unexpected model request"}))
            if callable(reply):
                reply = reply(body)
            code, payload = reply if isinstance(reply, tuple) else (200, reply)
            encoded = json.dumps(payload).encode()
            headers = {"Content-Type": "application/json"}
            if code >= 400:
                raise HTTPError(request.full_url, code, "Mock failure", headers, io.BytesIO(encoded))
            response = io.BytesIO(encoded)
            response.status, response.headers = code, headers
            return response

        monkeypatch.setattr(eval_transport, "build_opener", lambda *args: Mock(open=open_request))
        args = argv if argv is not None else ["run", "--model", "myai/model", "Fix value.py"]
        assert eval_agent.main(args) == status
        if not capture:
            return requests
        stdout, stderr = capsys.readouterr()
        events = [json.loads(line) for line in stdout.splitlines()]
        assert events[0]["type"] == "system" and events[0]["subtype"] == "init"
        assert events[-1]["type"] == "result" and events[-1]["is_error"] is bool(status)
        assert sum(event["type"] == "result" for event in events) == 1
        return [body for _, body in requests], events, stderr

    return run


def _user(body):
    return body["messages"][1]["content"]


def _lock_window(monkeypatch, window, **options):
    raw = json.dumps({"abilities": list(abilities.ALL), "window": window, **options}).encode()
    monkeypatch.setattr(eval_agent.pkgutil, "get_data", lambda *_: raw)


@pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="The uploaded executable runs on Linux")
def test_quick_limit_interrupts_retries_and_restores_signal(monkeypatch):
    _lock_window(monkeypatch, 200_000, opencode="scout", time_limit_s=300)
    previous = signal.getsignal(signal.SIGALRM)
    alarm = Mock()
    monkeypatch.setattr(signal, "alarm", alarm)
    telemetry = {}
    with pytest.raises(RuntimeError, match="300s agent time limit"):
        with eval_agent._attempt_limit(eval_agent._package_settings().time_limit_s, telemetry):
            signal.getsignal(signal.SIGALRM)(signal.SIGALRM, None)
    assert [entry.args for entry in alarm.call_args_list] == [(300,), (0,)]
    assert previous == signal.getsignal(signal.SIGALRM)
    assert telemetry == {"time_limit_s": 300, "timed_out": True}


def test_locked_window_meters_expert_and_main_calls_and_rejects_overflow(mock_attempt, monkeypatch, tmp_path):
    _lock_window(monkeypatch, 200_000)
    monkeypatch.setattr(eval_agent.config, "SMALL_WINDOW", 32_000)
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"provider": {"myai": {
        "models": {"model": {"limit": {"context": 1_000_000}}}}}}))
    requests, events, _ = mock_attempt([
        lambda body: _function("ask_region", region=re.search(r"\br[0-9a-f]{12}\b", _user(body))[0],
                               question="Where is value assigned?"),
        _reply(text='{"kind":"finding","claims":[],"requests":[]}', input_tokens=195_000),
        _reply(_call("Write", {"file": "should-not-exist", "content": "rejected"}), input_tokens=200_000),
        _edit(), _suite(), _done(),
    ])
    assert not (tmp_path / "should-not-exist").exists()
    telemetry = events[-1]["ases"]
    assert len(requests) == 6 and telemetry["calls"] == {"main": 5, "expert": 1, "consult": 0}
    assert telemetry["requested_window"] == telemetry["window"] == 200_000
    assert telemetry["max_delivered_tokens"] == 195_010
    assert telemetry["unmetered"] == 0 and telemetry["rejected"] == 1
    assert eval_trace.parse(json.dumps(events))["summary"]["ases"] == telemetry


def test_locked_window_honors_smaller_provider_capacity_under_alias(mock_attempt, monkeypatch):
    _lock_window(monkeypatch, 200_000)
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"provider": {"myai": {
        "models": {"other-name": {"id": "model", "limit": {"context": 65_536, "output": 4096}}}}}}))
    requests, events, _ = mock_attempt([_edit(), _suite(), _done()])
    assert all(req["model"] == "model" and req["max_tokens"] == 4096 for req in requests)
    telemetry = events[-1]["ases"]
    assert telemetry["requested_window"] == 200_000 and telemetry["window"] == 65_536


def test_locked_profile_resolves_model_alias_and_bounds_both_engines_output(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://fixture.invalid/v1")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"provider": {"myai": {
        "models": {"short": {"id": "model", "limit": {"context": 1_000_000, "output": 65_536}}}}}}))
    profile = eval_agent._model("myai/short", window=200_000).profile
    assert (profile.model, profile.context_window, profile.max_output) == ("model", 200_000, eval_tools.MAX_OUTPUT)


def test_locked_profile_flags_estimated_usage_in_opencode_json(mock_attempt, monkeypatch, capsys):
    _lock_window(monkeypatch, 200_000)
    reply = _edit()
    del reply["usage"]
    mock_attempt([reply, _suite(), _done()], argv=["run", "--format", "json", "-m", "myai/model", "Fix"], capture=False)
    summary = eval_trace.parse(capsys.readouterr().out)["summary"]
    assert summary["ases"]["window"] == 200_000 and summary["ases"]["unmetered"] == 1
    assert summary["failed"] is False


@pytest.mark.parametrize("role,window", [("native", 1_000_000), ("scout", 200_000)])
@pytest.mark.parametrize("use_default", [False, True])
def test_packaged_opencode_role_and_patch_collection(mock_attempt, monkeypatch, tmp_path, role, window, use_default):
    if use_default:
        monkeypatch.delenv("OPENAI_BASE_URL")
        _default_provider(tmp_path / "test-home/.config/opencode", url="http://127.0.0.1/mock-attempt/fixture-route/v1")
    enabled = [] if role == "native" else list(abilities.ALL)
    _lock_window(monkeypatch, window, opencode=role, abilities=enabled)
    platform.run_git("init", "-q", cwd=tmp_path, check=True)
    before = Mock(wraps=git_patch.initial_paths)
    expose = Mock(wraps=eval_patch.expose_new_files)
    monkeypatch.setattr(git_patch, "initial_paths", before)
    monkeypatch.setattr(eval_patch, "expose_new_files", expose)
    monkeypatch.setattr(eval_bundle, "extract_opencode", lambda state: state / "opencode")

    def run(self, prompt, workdir, state_dir, *, port, profile, run_id, redact):
        assert self.path == state_dir / "opencode" and self.mode == role
        assert profile.context_window == window and workdir == tmp_path
        assert profile.base_url == "http://127.0.0.1/mock-attempt/fixture-route/v1"
        self.stream.opencode_tool("opencode_read", "oc", {"filePath": "value.py"}, "value = 1", False)
        if self.mode == "scout":
            before.assert_not_called()
            self.stream.opencode_plan("Investigate value.py")
        else:
            before.assert_called_once_with(workdir)
            (workdir / "helper.py").write_text("v = 2\n")
        self.steps = 1
        self.status = "succeeded"
        return "Investigate value.py"

    monkeypatch.setattr(eval_opencode.OpenCodeRun, "run", run)
    requests, events, _ = mock_attempt([_function("Write", file="helper.py", content="v = 2\n"), _suite(), _done()])
    before.assert_called_once_with(tmp_path)
    diff = platform.run_git("diff", cwd=tmp_path, capture_output=True, check=True).stdout
    assert b"+++ b/helper.py" in diff and b"+v = 2" in diff and b"value.py" not in diff
    assert not platform.run_git("diff", "--cached", cwd=tmp_path, capture_output=True, check=True).stdout
    if role == "native":
        expose.assert_called_once()
        assert events[-1]["ases"]["new_files"] == 1
        assert requests == [] and events[0]["tools"] == []
    else:
        expose.assert_not_called()
        assert "new_files" not in events[-1]["ases"]
        assert "Investigate value.py" in _user(requests[0])
    summary = eval_trace.parse(json.dumps(events))["summary"]
    assert summary["tools"]["opencode_read"] == 1 and "knowledge" not in summary["abilities"]
    telemetry = summary["ases"]
    if use_default:
        assert telemetry["opencode_config"] == summary["ases"]["opencode_config"] == "default"
        assert "mock-attempt" not in json.dumps(events)
    assert telemetry["opencode"] == role and telemetry["opencode_version"] == eval_bundle.VERSION
    assert telemetry["opencode_status"] == "succeeded" and telemetry["opencode_steps"] == 1
    assert telemetry["abilities"] == enabled and telemetry["window"] == window


def test_handoff_counters_require_final_context_and_exact_claim_identity(tmp_path):
    recorder = HandoffRecorder(tmp_path / "handoffs" / "r.jsonl", "r")
    claim = Claim("initial assignment", (Address("value.py", 1, 1),), polarity="positive")
    recorder.record("claim", step=1, src="expert:r0", dst="board",
                    claims=(claim, replace(claim, polarity="negative"), replace(claim, item="dep", verdict="dependency")))
    recorder.record("claim", step=2, src="expert:r1", dst="orchestrator", claims=(claim,))
    assert eval_agent._handoff_counts(tmp_path, "r") == {}
    recorder.record("claim", step=3, src="orchestrator", dst=eval_agent.FINAL_CONTEXT,
                    claims=(replace(claim, verdict="retained"), replace(claim, item="new claim")))
    assert eval_agent._handoff_counts(tmp_path, "r") == {"expert_claims": 2, "retained_claims": 1}


def test_unusable_replies_are_observed_and_only_the_first_valid_call_is_replayed(mock_attempt, tmp_path):
    replies = [
        _reply(_call("Edit", {"file": "value.py", "old": "value = 1", "new": "value = 2", "scratchpad": "Plan retained"},
                     "executed"), _call("Write", {"file": "unwanted.py", "content": "ignored"}, "ignored")),
        _reply(_call("Write", '{"file":"bad.py","content":', "bad-json")),
        _reply(_call("Read", "[1, 2]", "not-object")),
        _reply(_call("Read", {"file": "value.py"}, None)),
        _reply(_call("unknown", {}, "unknown-name")),
        _reply(text="", finish="length"),
        (500, {"error": "temporary failure"}),
        (507, {"error": "temporary storage failure"}),
        _function("Read", file="value.py"),
        _suite(), _reply(text="It should be fixed."),
        _reply(text="Fixed value.py and checked its contents."),
    ]
    requests, events, _ = mock_attempt(replies)
    assert len(requests) == len(replies)
    assert (tmp_path / "value.py").read_text() == "value = 2\n"
    assert not (tmp_path / "unwanted.py").exists() and not (tmp_path / "bad.py").exists()
    assistant, observed = requests[1]["messages"][-2:]
    assert [call["id"] for call in assistant["tool_calls"]] == ["executed"]
    assert observed["tool_call_id"] == "executed" and "additional tool call(s) were not run" in observed["content"]
    assert "# SCRATCHPAD (yours, from last turn)\nPlan retained" in _user(requests[-1])
    for request, issue in zip(requests[2:9], ("Malformed or truncated JSON", "must be a JSON object", "missing an ID",
                                              "Unknown tool name", "was truncated", "HTTP 500", "HTTP 507"), strict=True):
        assert issue in _user(request)
        assert "Call exactly one listed function" in _user(request)
        assert len(request["messages"]) == 2
    assert "prose without an action" in _user(requests[-1])
    assert events[-1]["result"] == "Fixed value.py and checked its contents."
    assert events[-1]["num_turns"] == len(replies)


def test_unusable_limit_with_prose_and_an_unchanged_checkout(mock_attempt, tmp_path):
    requests, events, _ = mock_attempt([_reply(text="I might be done")] * 9, status=1)
    assert len(requests) == events[-1]["num_turns"] == 8
    assert "consecutive unusable" in events[-1]["result"]
    summary = eval_trace.parse_records(events)["summary"]
    assert summary["stop_code"] == "unusable" and summary["last_reply"] == "prose"
    assert (tmp_path / "value.py").read_text() == "value = 1\n"


def test_same_successful_read_can_precede_different_solver_failures(mock_attempt):
    reads = []
    for reply, expected in [
        (_reply(text="", finish="length"), "output_limit"),
        (_reply(_call("Edit", '{"file":"value.py","new":')), "tool_json"),
    ]:
        requests, events, _ = mock_attempt([_function("Read", file="value.py")] + [reply] * 8, status=1)
        parsed = eval_trace.parse_records(events)
        assert len(requests) == parsed["summary"]["turns"] == 9
        assert parsed["summary"]["stop_code"] == "unusable" and parsed["summary"]["last_reply"] == expected
        assert "value = 1" in parsed["events"][0]["result"]
        reads.append(parsed["source_steps"][0]["retrieval"])
    assert reads[0] == reads[1] and reads[0]["hit"] is False


def test_context_retry_recomposes_and_preserves_the_pair_and_full_gateway_window(mock_attempt, tmp_path):
    lines = "".join(f'entry_{i} = "quoted\\text" * {i}\n' for i in range(70))
    (tmp_path / "quoted.py").write_text(lines + "final_line = 42\n")
    overflow = (400, {"error": {"message": "maximum context length is 100000, requested 100003"}})
    requests, events, _ = mock_attempt([
        _function("Read", file="quoted.py"), overflow,
        lambda body: _function("ask_region", region=re.search(r"\br[0-9a-f]{12}\b", _user(body))[0],
                               question="Where is value assigned?"),
        _reply(text='{"kind":"finding","claims":[],"requests":[]}', input_tokens=90_000),
        _edit(new="value = 2\n" + "# new code line\n" * 420),
        _suite(), _done(),
    ])
    assert events[-1]["num_turns"] == 5
    assert all(body["max_tokens"] == 16_384 and estimate_prompt(body) + 16_384 <= 100_000 for body in requests)
    assert "tools" not in requests[3] and "response_format" in requests[3]
    assert events[-1]["usage"]["input_tokens"] == 90_500
    assert "final_line = 42" in _user(requests[1])
    assert "full result is in the latest Observation" in requests[1]["messages"][-1]["content"]
    assert requests[1]["messages"][-2:] == requests[2]["messages"][-2:]
    assert estimate_prompt(requests[2]) < estimate_prompt(requests[1])
    assert (tmp_path / "value.py").read_text().count("# new code line") == 420


def test_overflow_on_the_first_turn_can_shrink_a_small_map(mock_attempt):
    overflow = (400, {"error": {"code": "context_length_exceeded", "message": "context window exceeded"}})
    requests, events, _ = mock_attempt([overflow, _edit(), _suite(), _done()])
    assert estimate_prompt(requests[1]) < estimate_prompt(requests[0])
    assert events[-1]["num_turns"] == 3


def test_evaluation_step_and_call_limits(mock_attempt, monkeypatch):
    assert (eval_agent.MAX_STEPS, eval_agent.MAX_CALLS) == (200, 800)
    read = _function("Read", file="value.py")
    with monkeypatch.context() as scoped:
        scoped.setattr(eval_agent, "MAX_STEPS", 3)
        requests, events, _ = mock_attempt([read] * 4, status=1)
    assert len(requests) == events[-1]["num_turns"] == 3
    assert events[-1]["subtype"] == "error_max_turns" and "Step limit" in events[-1]["result"]
    assert eval_trace.parse_records(events)["summary"]["stop_code"] == "step_limit"

    monkeypatch.setattr(eval_agent, "MAX_CALLS", 3)
    missing = (404, {"error": {"code": "model_not_found", "message": "Unknown model"}})
    requests, events, _ = mock_attempt([missing, read, read, read], status=1)
    assert [body["model"] for body in requests] == ["model", "myai/model", "myai/model"]
    assert events[-1]["subtype"] == "error_max_turns" and events[-1]["num_turns"] == 2


def _standard_scout(monkeypatch, steps=None):
    _lock_window(monkeypatch, 200_000, opencode="scout")
    if steps is not None:
        monkeypatch.setattr(eval_agent, "STANDARD_MAX_STEPS", steps)
    monkeypatch.setattr(eval_bundle, "extract_opencode", lambda state: state / "opencode")
    monkeypatch.setattr(eval_opencode.OpenCodeRun, "run", lambda *a, **kw: "Investigate value.py")


def _plan_project(tmp_path, monkeypatch):
    _standard_scout(monkeypatch)
    (tmp_path / "api.py").write_text("from amounts import adjust\n\ndef quote(n):\n    return adjust(n)\n")
    (tmp_path / "amounts.py").write_text("def adjust(n):\n    return n + 1\n\ndef unrelated():\n    return 7\n")
    (tmp_path / "test_quote.py").write_text("from api import quote\n\ndef test_quote():\n    assert quote(1) == 3\n")
    return ["run", "--model", "myai/model", "Fix the quote result in api.py for positive inputs."]


def test_cross_module_plan_in_the_actual_edit_request(mock_attempt, monkeypatch, tmp_path, named_pytest_project):
    argv = _plan_project(tmp_path, monkeypatch)
    if not platform.WINDOWS:
        monkeypatch.setattr(eval_agent, "run_bash", run_bash)
    pad = {}

    def inspect(number, body):
        if match := re.search(r"\[path-[0-9a-f]{12}\]", _user(body)):
            pad["scratchpad"] = "Apply " + match[0]

    requests, events, _ = mock_attempt([
        _function("Read", file="api.py"), _function("Read", file="amounts.py"),
        lambda body: _edit(file="amounts.py", old="n + 1", new="n + 2", **pad), _suite(), _done(),
    ], argv=argv, inspect=inspect)
    assert len(requests) == 5
    plans = [(step, _user(body)) for step, body in enumerate(requests, 1) if "# Cross-module plan" in _user(body)]
    assert len(plans) == 1
    step, prompt = plans[0]
    assert step == 2 and "sym:api.quote" in prompt and "sym:amounts.adjust" in prompt
    assert "test_quote.py" in prompt and argv[-1] in prompt and "return adjust(n)" in prompt
    assert (tmp_path / "amounts.py").read_text().startswith("def adjust(n):\n    return n + 2")
    record = events[-1]["ases"]
    plan = record["cross_module_plan"]
    assert plan["plan_step"] == step and plan["source_verified"] is True
    assert plan["first_change_step"] == plan["adopt_step"] == record["last_change_step"] == 3
    assert plan["read_steps"] == [2, 3] and plan["item"] in pad["scratchpad"]
    edit, = [block for event in events if event["type"] == "assistant"
             for block in event["message"]["content"] if block.get("name") == "Edit"]
    args = edit["input"]
    receipt = json.dumps([plan["item"], args["file"], args["old"], args["new"]], separators=(",", ":"))
    assert hashlib.sha256(receipt.encode()).hexdigest() == plan["edit_digest"]
    assert any(block.get("tool_use_id") == edit["id"] and "replace applied" in block["content"]
               for event in events if event["type"] == "user" for block in event["message"]["content"])
    assert record["verified_test_step"] == 4 and record["done_step"] == 5
    assert record["calls"]["main"] == len(requests)
    assert "return adjust" not in json.dumps(plan)
    assert all(body["max_tokens"] == eval_tools.MAX_OUTPUT for body in requests)


@pytest.mark.parametrize("shared_line", [False, True])
def test_java_plan_on_first_edit_needs_an_unambiguous_member(mock_attempt, monkeypatch, tmp_path, shared_line):
    _standard_scout(monkeypatch)
    (tmp_path / "Entry.java").write_text(
        "package shop;\npublic class Entry {\n    public String label() { return Labels.format(); }\n}\n")
    joiner = " " if shared_line else "\n"
    (tmp_path / "Labels.java").write_text(
        'package shop;\npublic class Labels {\n    public static String format() { return "old"; }' + joiner +
        '    public static String unrelated() { return "other"; }\n}\n')

    def change(body):
        prompt = _user(body)
        assert "sym:shop.Entry.label" in prompt and "sym:shop.Labels.format" in prompt
        assert "Downstream contract [read]" in prompt and "replace failed" in prompt
        tag = re.search(r"\[path-[0-9a-f]{12}\]", prompt)[0]
        return _edit(file="Labels.java", old='"other"' if shared_line else '"old"', new='"new"', scratchpad=tag)

    requests, events, _ = mock_attempt([
        _function("Read", file="Labels.java"), _edit(old="missing"),
        _function("Read", file="Entry.java"), change, _suite(), _done(),
    ], argv=["run", "--model", "myai/model", "Correct Entry.label."])
    record = events[-1]["ases"]["cross_module_plan"]
    assert sum("# Cross-module plan" in _user(body) for body in requests) == 1
    assert record["plan_step"] == record["first_change_step"] == 4
    assert record["read_steps"] == [4, 4]
    assert record["source_verified"] is not shared_line
    assert record["adopt_step"] == (0 if shared_line else 4)


def test_plan_survives_unrelated_edit_but_does_not_certify_completion(mock_attempt, monkeypatch, tmp_path):
    argv = _plan_project(tmp_path, monkeypatch)
    tag = ""

    def remember(number, body):
        nonlocal tag
        if match := re.search(r"\[path-[0-9a-f]{12}\]", _user(body)):
            tag = match[0]

    requests, events, _ = mock_attempt([
        _function("read_symbol", symbol="api.quote"),
        _function("read", address="sym:amounts.adjust"), _edit(),
        lambda body: _edit(file="amounts.py", old="n + 1", new="n + 2", scratchpad=tag),
        _suite(), _edit(old="value = 2", new="value = 3"), _done(), _suite(), _done(),
    ], argv=argv, inspect=remember)
    stats = events[-1]["ases"]
    plan = stats["cross_module_plan"]
    assert plan["source_verified"] and plan["read_steps"] == [2, 3]
    assert (plan["plan_step"], plan["first_change_step"], plan["adopt_step"]) == (2, 3, 4)
    assert (stats["last_change_step"], stats["verified_test_step"], stats["done_step"]) == (6, 8, 9)
    assert stats["rejected_done"] == 1 and "Cannot finish yet" in _user(requests[7])


@pytest.mark.parametrize("case", ["no_overview", "no_verify", "single", "unrelated", "wrong_scout",
                                  "ambiguous", "partial", "after_edit", "tight", "closing", "clipped"])
def test_plan_fallback_preserves_original_turns(mock_attempt, monkeypatch, tmp_path, case):
    argv = _plan_project(tmp_path, monkeypatch)
    first = _function("Read", file="api.py")
    if case in ("no_overview", "no_verify"):
        _lock_window(monkeypatch, 200_000, opencode="scout", abilities=list(abilities.without(case[3:])))
    elif case == "single":
        (tmp_path / "api.py").write_text("def adjust(n): return n\n\ndef quote(n): return adjust(n)\n")
    elif case == "unrelated":
        # The other file exports the right spelling but the call has no resolved edge.
        (tmp_path / "api.py").write_text("def quote(n, adjust): return adjust(n)\n")
    elif case == "wrong_scout":
        argv[-1] = "Update value.py"
        monkeypatch.setattr(eval_opencode.OpenCodeRun, "run", lambda *a, **kw: "Change api.quote in api.py")
    elif case == "ambiguous":
        (tmp_path / "other.py").write_text((tmp_path / "api.py").read_text())
        argv[-1] = "Fix quote."
    elif case == "partial":
        first = _function("Read", file="api.py", end_line=3)
    elif case == "clipped":
        # A fitted observation lost a line, although Read returned the full source.
        compose = orchestrator._compose

        def clipped(*args, **kwargs):
            messages = compose(*args, **kwargs)
            view = kwargs["view"]
            for i, text in enumerate(view.observations):
                if "return adjust(n)" in text:
                    shortened = text.partition("return adjust(n)")[0] + "\n[...truncated]"
                    view.observations[i] = shortened
                    messages[1]["content"] = messages[1]["content"].replace(text, shortened)
            return messages

        monkeypatch.setattr(orchestrator, "_compose", clipped)
    elif case == "after_edit":
        first = _function("Write", file="new.py", content="value = 1")
    elif case == "tight":
        # Simulate a full request at the final serialized size check. No eviction to fit the plan.
        def size(body):
            return 200_000 if "# Cross-module plan" in str(body.get("messages")) else estimate_prompt(body)
        monkeypatch.setattr(eval_tools, "estimate_prompt", size)
    elif case == "closing":
        monkeypatch.setattr(eval_agent, "_SOFT_FINISH_S", 800)
    requests, events, _ = mock_attempt([
        first, _function("Read", file="api.py" if case == "after_edit" else "amounts.py"),
        _edit(), _suite(), _done(),
    ], argv=argv)
    assert len(requests) == 5
    assert all("# Cross-module plan" not in _user(body) and argv[-1] in _user(body) for body in requests)
    stats = events[-1]["ases"]
    if case in ("no_overview", "no_verify"):
        assert "cross_module_plan" not in stats
    else:
        plan = stats["cross_module_plan"]
        assert plan["plan_step"] == plan["adopt_step"] == 0
        assert plan["first_change_step"] == (1 if case == "after_edit" else 3)


@pytest.mark.parametrize("case", ["wrong_item", "same_file", "comment", "unread", "failed", "stale", "rejected",
                                  "overflow", "diverged"])
def test_plan_adoption_requires_delivered_version_and_effective_edit(mock_attempt, monkeypatch, tmp_path, case):
    argv = _plan_project(tmp_path, monkeypatch)
    tag = ""

    def inspect(number, body):
        nonlocal tag
        if match := re.search(r"\[path-[0-9a-f]{12}\]", _user(body)):
            tag = match[0]

    def apply(body):
        old, new = "n + 1", "n + 2"
        if case == "same_file":
            old = (tmp_path / "amounts.py").read_text()
            new = old.replace("return 7", "return 8")
        elif case == "comment":
            new = "n + 1  # note"
        elif case == "failed":
            old = "not present"
        elif case == "diverged":
            # The other endpoint changed after the last delivered source read.
            (tmp_path / "api.py").write_text("def quote(n): return 0\n")
        return _edit(file="amounts.py", old=old, new=new, scratchpad="other" if case == "wrong_item" else tag)

    turns = [_function("Read", file="api.py"), _function("Read", file="amounts.py")]
    if case == "unread":
        turns[1] = _function("Read", file="amounts.py", end_line=1)
    elif case == "stale":
        turns.append(_edit(file="api.py", old="adjust(n)", new="adjust(n + 1)"))
    elif case == "rejected":
        turns.insert(1, (500, {"error": {"message": "unavailable"}}))
    elif case == "overflow":
        turns.insert(1, (400, {"error": {"code": "context_length_exceeded", "message": "context window exceeded"}}))
    turns.append(apply)
    if case == "failed":
        turns.append(_edit())
    requests, events, _ = mock_attempt([*turns, _suite(), _done()], argv=argv, inspect=inspect)
    plan = events[-1]["ases"]["cross_module_plan"]
    assert tag and sum("# Cross-module plan" in _user(body) for body in requests) == 1
    assert "edit_digest" not in plan
    if case in ("rejected", "overflow"):
        assert plan["plan_step"] is plan["adopt_step"] is plan["source_verified"] is None
    else:
        assert plan["plan_step"] == 2 and not plan["source_verified"] and not plan["adopt_step"]
        assert plan["first_change_step"] == (4 if case == "failed" else 3)
        assert plan["stale_step"] == (0 if case == "failed" else 3)
        if case == "unread":
            assert plan["read_steps"] == [2, 0]


def test_standard_scout_can_repair_a_failed_recheck_after_step_200(mock_attempt, monkeypatch, tmp_path):
    _standard_scout(monkeypatch)
    read = _function("Read", file="value.py")
    checked = []

    def run(root, args, *a, **kw):
        assert args["command"] == _SUITE
        checked.append((root / "value.py").read_text().strip())
        if checked[-1] in ("value = 3", "value = 4"):
            return BashResult("entry point failed", returncode=1)
        return _PY_PASS

    monkeypatch.setattr(eval_agent, "run_bash", run)
    # The suite at 183 passes. Edits at 188 and 199 both need repairs.
    requests, events, _ = mock_attempt([
        *[read] * 181, _edit(), _suite(), *[read] * 4, _edit(old="value = 2", new="value = 3"),
        *[read] * 9, _edit(old="value = 3", new="value = 4"),
        _done("premature"), _edit(old="value = 4", new="value = 5"), *[read] * 5, _done("verified"),
    ])
    stats = events[-1]["ases"]
    assert stats["step_limit"] == 400
    assert [(c["step"], c["outcome"]) for c in stats["verification_checkpoints"]] == [
        (183, "passed"), (191, "nonzero"), (200, "nonzero"), (208, "passed")]
    assert "entry point failed" in _user(requests[198])
    assert "Cannot finish yet" in _user(requests[199])
    assert checked == ["value = 2", "value = 3", "value = 4", "value = 5"]
    assert stats["last_change_step"] == 202 and stats["verified_test_step"] == 208
    assert stats["done_step"] == 209 and stats["calls"]["main"] == len(requests) == 206
    assert (tmp_path / "value.py").read_text() == "value = 5\n"


@pytest.mark.parametrize("seconds,limit", [(None, 400), (300, 200)])
def test_scout_budget_never_certifies_a_failed_final_suite(mock_attempt, monkeypatch, seconds, limit):
    _standard_scout(monkeypatch)
    if seconds:
        if not hasattr(signal, "SIGALRM"):
            pytest.skip("Timed checks use the Linux agent")
        _lock_window(monkeypatch, 200_000, opencode="scout", time_limit_s=seconds)
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: BashResult("failed", returncode=1))
    read = _function("Read", file="value.py")
    requests, events, _ = mock_attempt([*[read] * (limit - 3), _edit(), _suite(), _done()], status=1)
    assert len(requests) == events[-1]["num_turns"] == limit
    assert events[-1]["subtype"] == "error_max_turns" and events[-1]["result"] == "Step limit reached"
    assert "Cannot finish yet" in str(events[-2])
    if seconds is None:
        stats = events[-1]["ases"]
        assert stats["step_limit"] == 400 and stats["step_closing_turns"] == 40
        assert stats["last_test_step"] == 399 and stats["verified_test_step"] == stats["done_step"] == 0
    else:
        assert events[-1]["ases"]["time_limit_s"] == seconds


def test_extended_budget_keeps_early_verification_and_reserves_actual_last_turns():
    state = EditRecovery(finish_by=4500)
    state.changed(1)
    for used in range(161):
        state.prepare(0, True, used=used, limit=400)
        if state.verify_now:
            state.record(Action("invalid", {"error": "Unknown tool name"}))
    assert [(c.step, c.phase) for c in state.checkpoints] == [(101, 1), (103, 1), (161, 2)]
    state.observe_bash(190, "go test ./pkg", _GO_PASS)
    state.prepare(0, True, used=190, limit=400)
    assert state.verify_now and state.checkpoints[-1].phase == 3 and not state.verified
    state.observe_bash(191, "go test ./...", _GO_PASS)
    state.prepare(0, True, used=199, limit=400)
    assert state.verified and not state.done_only
    state.prepare(3600, True, used=210, limit=400)
    assert state.closing and state.remaining == 900 and not state.done_only
    state.prepare(3700, True, used=390, limit=400)
    assert state.done_only and state.early_finish_step == 391


@pytest.mark.parametrize("elapsed", [3599.99, 3600])
def test_soft_finish_preserves_standard_step_checkpoints(mock_attempt, monkeypatch, elapsed):
    step = 101
    _standard_scout(monkeypatch)
    clock = Mock(wraps=eval_agent.time)
    clock.monotonic.return_value = 1000
    monkeypatch.setattr(eval_agent, "time", clock)
    monkeypatch.setattr(orchestrator, "time", clock)

    def advance_clock(number, body):
        # The next prepare() sees the boundary, with no sleep or extra model call.
        if number == 98:
            clock.monotonic.return_value += elapsed

    def react(body):
        if [t["function"]["name"] for t in body["tools"]] == ["Bash"]:
            return _suite()
        return _done() if "1 passed" in _user(body) else read

    read = _function("Read", file="value.py")
    requests, events, _ = mock_attempt(
        [*[read] * 88, _edit(), *[read] * 9, *[react] * 4], inspect=advance_clock)
    assert "Verification checkpoint" in _user(requests[step - 1])
    assert requests[step]["tools"] == requests[0]["tools"]
    stats = events[-1]["ases"]
    assert "early_verification" not in stats
    assert stats["verification_checkpoints"] == [
        {"step": step, "phase": 1, "bash_only": True, "outcome": "passed"}]
    assert (stats["last_change_step"], stats["verified_test_step"], stats["done_step"]) == (89, step, step + 1)
    assert stats["calls"]["main"] == len(requests) == step + 1 and stats["step_limit"] == 400


@pytest.fixture
def named_pytest_project(tmp_path, monkeypatch):
    # Nested pytest must not inherit this repository's -q when --basetemp
    # is inside the checkout. It would print dots instead of named events.
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    return tmp_path


@pytest.mark.skipif(platform.WINDOWS, reason="The Bash tool requires POSIX process groups")
def test_real_suite_timeout_is_reported_without_directing_main_requests(mock_attempt, monkeypatch, named_pytest_project):
    _standard_scout(monkeypatch)
    # Restore the real executor for this temporary pytest project, including the full command.
    monkeypatch.setattr(eval_agent, "run_bash", run_bash)
    (named_pytest_project / "test_value.py").write_text(
        "import time\nfrom value import value\n\n"
        "def test_fast():\n    assert value > 0\n\n"
        "def test_slow():\n    if value == 2:\n        time.sleep(30)\n")
    full = _function("Bash", command=_SUITE, timeout=1)
    subset = _function("Bash", command=_SUITE + " test_value.py::test_fast")
    requests, events, _ = mock_attempt([
        _edit(), full, subset, _done("too early"), full, _function("Read", file="value.py"),
        _edit(old="value = 2", new="value = 3"), _suite(), _done(),
    ])
    # The tool result remains visible. The rejected T8 intervention must not be present.
    assert all("Diagnose the delay" not in _user(body) for body in requests)
    assert requests[2]["tools"] == requests[0]["tools"]
    assert "Bash timed out after 1 second" in _user(requests[3]) and "1 passed" in _user(requests[3])
    assert "Cannot finish yet" in _user(requests[4])
    stats = events[-1]["ases"]
    assert stats["suite_timeout_steps"] == [2, 5]
    assert "suite_recoveries" not in stats
    assert stats["rejected_done"] == 1 and stats["verification_checkpoints"] == []
    assert (stats["last_change_step"], stats["verified_test_step"], stats["done_step"]) == (7, 8, 9)
    assert stats["calls"]["main"] == len(requests) == 9 and stats["step_limit"] == 400


@pytest.mark.parametrize("timed_out", [False, True])
def test_checkpoint_timeout_affects_only_telemetry(mock_attempt, monkeypatch, timed_out):
    _standard_scout(monkeypatch)
    # Identical tool text and no exit status. Only one actually hit the Bash deadline.
    result = BashResult("Bash timed out after 600 seconds (exit code -9).", timed_out=timed_out)
    results = iter([result, _PY_PASS])
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: next(results))
    read = _function("Read", file="value.py")
    requests, events, _ = mock_attempt([*[read] * 99, _edit(), _suite(), read, _suite(), _done()])
    stats = events[-1]["ases"]
    assert stats["verification_checkpoints"] == [
        {"step": 101, "phase": 1, "bash_only": True, "outcome": "unknown"}]
    assert requests[101]["tools"] == requests[0]["tools"]
    assert all("Diagnose the delay" not in _user(body) for body in requests)
    assert stats.get("suite_timeout_steps", []) == ([101] if timed_out else [])
    assert "suite_recoveries" not in stats
    assert stats["verified_test_step"] == 103 and stats["done_step"] == 104


def test_public_behavior_check_drives_repairs_without_certifying_done(mock_attempt, monkeypatch, named_pytest_project):
    tmp_path = named_pytest_project
    _standard_scout(monkeypatch, 200)
    # A real entry point depends on the implementation in another module.
    (tmp_path / "api.py").write_text("def amount():\n    return 1\n")
    test = "from api import amount\n\ndef test_amount():\n    assert amount() == 2\n"
    (tmp_path / "test_api.py").write_text(test)
    check = _function("Bash", command="python -m pytest -v test_api.py::test_amount")
    connect = _edit(file="api.py", old="return 1", new="from value import value\n    return value")
    requests, events, _ = mock_attempt([
        check, _edit(), check, _reasoning_limit(), connect, check, _done("focused only"),
        _function("Bash", command="python -m pytest -v"), _done("verified"),
    ])
    assert "public entry" in _user(requests[0])
    assert "test_amount" in _user(requests[1]) and "failed at step 1" in _user(requests[1])
    assert "failed at step 3" in _user(requests[4])  # retained across compact recovery
    assert "Rerun" in _user(requests[5])
    assert "passed at step 6" in _user(requests[6])
    assert "Cannot finish yet" in _user(requests[7])
    stats = events[-1]["ases"]
    assert stats["behavior_check"] == {"first_run_step": 1, "first_failed_step": 1,
                                       "first_pass_after_failure_step": 6, "current_pass_step": 6}
    assert stats["verified_test_step"] == 8 and stats["done_step"] == 9
    assert len(requests) == stats["calls"]["main"] == 9
    assert (tmp_path / "test_api.py").read_text() == test


@pytest.mark.parametrize("create_test", [True, False], ids=["create", "quiet"])
def test_named_case_after_preparation_still_requires_full_suite(mock_attempt, monkeypatch, named_pytest_project, create_test):
    _standard_scout(monkeypatch)
    (named_pytest_project / "api.py").write_text("def amount():\n    return 1\n")
    connect = _edit(file="api.py", old="return 1", new="from value import value\n    return value")
    test = "from api import amount\n\ndef test_amount():\n    assert amount() == 2\n"
    if create_test:
        prepare = _function("Write", file="test_api.py", content=test)
    else:
        (named_pytest_project / "test_api.py").write_text(test)
        prepare = _function("Bash", command="python -m pytest -q test_api.py::test_amount")
    check = _function("Bash", command="python -m pytest -v test_api.py::test_amount")
    requests, events, _ = mock_attempt([
        connect, prepare, check, _edit(), check, _done("focused only"),
        _function("Bash", command="python -m pytest -v"), _done(),
    ])
    assert "public entry" in _user(requests[1])
    assert [m["role"] for m in requests[2]["messages"][-2:]] == ["assistant", "tool"]
    assert ("Created test_api.py" if create_test else "1 failed") in requests[2]["messages"][-1]["content"]
    assert requests[2]["tools"] == requests[0]["tools"]
    assert "failed at step 3" in _user(requests[3]) and "Rerun" in _user(requests[4])
    assert "Cannot finish yet" in _user(requests[6])
    stats = events[-1]["ases"]
    assert stats["behavior_check"] == {"first_run_step": 3, "first_failed_step": 3,
                                       "first_pass_after_failure_step": 5, "current_pass_step": 5}
    assert stats["last_change_step"] == 4 and stats["verified_test_step"] == 7
    assert stats["calls"]["main"] == stats["done_step"] == len(requests) == 8


def test_missing_behavior_evidence_prompts_before_first_suite_checkpoint(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 200)
    read = _function("Read", file="value.py")
    requests, events, _ = mock_attempt([*[read] * 20, _edit(), _suite(), _done()])
    assert "public entry" in _user(requests[8]) and "public entry" in _user(requests[21])
    assert sum("public entry" in _user(body) for body in requests[:22]) == 3
    assert "no focused failure was recorded" in _user(requests[22])
    assert requests[0]["tools"] == requests[20]["tools"]
    stats = events[-1]["ases"]
    assert stats["verified_test_step"] == 22 and requests[22]["tools"] == requests[0]["tools"]
    assert not any(stats["behavior_check"].values())
    assert stats["verification_checkpoints"] == [] and stats["done_step"] == 23


def test_unverified_edit_keeps_bash_until_last_two_turns(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 43)
    read = _function("Read", file="value.py")
    commands = []

    def run(root, args, *a, **kw):
        commands.append(args["command"])
        return _PY_PASS

    monkeypatch.setattr(eval_agent, "run_bash", run)
    replies = [_edit(), *([read] * 39), _done("unchecked"), _suite(), _done("verified")]
    replies[22] = _function("Bash", command="pytest -q tests/unit | tail")
    replies[35] = _reply(text="Everything passed.")
    requests, events, _ = mock_attempt(replies)
    assert commands == [_SUITE]
    checks = events[-1]["ases"]["verification_checkpoints"]
    assert [(c["step"], c["outcome"]) for c in checks] == [
        (23, "command_rejected"), (25, "unknown_tool"), (36, "no_tool_call"), (38, "unknown_tool"),
    ]
    assert all(c["bash_only"] for c in checks)
    assert "No shell command ran" in _user(requests[23])
    assert "Use Bash to run the full local suite" in _user(requests[36])
    assert "steps left" not in _user(requests[2])
    assert "40 of 43 steps left" in _user(requests[3])
    assert "source address was read recently" in _user(requests[3])
    assert "full local suite" in _user(requests[-10])
    assert "Cannot finish" in _user(requests[-2])
    assert "Bash" in [t["function"]["name"] for t in requests[-2]["tools"]]
    assert [t["function"]["name"] for t in requests[-1]["tools"]] == ["done"]
    assert "Close out the current patch" in _user(requests[-1])
    assert events[-1]["result"] == "verified" and events[-1]["num_turns"] == 43
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["step_limit"] == 43 and stats["step_closing_turns"] == 40
    assert stats["last_change_step"] == 1 and "closing_turns" not in stats
    assert stats["verified_test_step"] == 42 and stats["early_finish_step"] == 0 and stats["done_step"] == 43


_GO_PASS = BashResult("Bash exit code 0.\n?  example/lib [no test files]\nok\texample/app\t0.12s\n", returncode=0)


def test_verification_checkpoints_spend_normal_turns_and_reopen_repairs(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 100)
    read = _function("Read", file="value.py")
    results = iter([BashResult("test failed in another package", returncode=1), _PY_PASS])
    monkeypatch.setattr(eval_agent, "run_bash", lambda *args, **kw: next(results))
    requests, events, _ = mock_attempt([
        _edit(), *[read] * 49, _suite(), _edit(old="value = 2", new="value = 3"),
        *[read] * 28, _suite(), _done("repaired and tested"),
    ])
    checkpoints = [i for i, body in enumerate(requests, 1)
                   if [t["function"]["name"] for t in body["tools"]] == ["Bash"]]
    # The repair at 52 gets two offers of its own in phase 1. The scripted
    # reads miss both, leaving the next phase's first attempt at 81.
    assert checkpoints == [51, 59, 61, 81]
    for turn in checkpoints:
        params = requests[turn - 1]["tools"][0]["function"]["parameters"]
        assert _SUITE in params["properties"]["command"]["enum"]
        assert params["required"] == ["command"]
    assert "enum" not in eval_tools.TOOLS["bash"]["function"]["parameters"]["properties"]["command"]
    assert "Verification checkpoint" in _user(requests[50]) and "steps left" not in _user(requests[50])
    assert "test failed in another package" in _user(requests[51])
    assert "Retry:" not in _user(requests[58]) and "Retry:" in _user(requests[60])
    assert "Edit" in [t["function"]["name"] for t in requests[51]["tools"]]
    assert "Edit" in [t["function"]["name"] for t in requests[81]["tools"]]
    stats = events[-1]["ases"]
    assert stats["turns_test"] == 2 and stats["step_closing_turns"] == 22
    assert [row["outcome"] for row in stats["verification_checkpoints"]] == [
        "nonzero", "unknown_tool", "unknown_tool", "passed"]
    assert stats["last_change_step"] == 52 and stats["verified_test_step"] == 81
    assert stats["done_step"] == stats["calls"]["main"] == len(requests) == 82


@pytest.mark.parametrize("first_miss", ["unknown_tool", "reasoning_limit"])
def test_late_edit_retries_only_missed_verifications_in_the_main_loop(mock_attempt, monkeypatch, first_miss):
    _standard_scout(monkeypatch, 200)
    read = _function("Read", file="value.py")
    replies = [read] * 163
    replies[154] = _edit()
    if first_miss == "reasoning_limit":
        replies[155] = _reasoning_limit()
    # Reads on 156/158/161 are not valid calls. Keep 162 free for a repair.
    replies[161] = _edit(old="value = 2", new="value = 3")
    replies[162] = lambda body: _suite() if "Verification checkpoint" in body["messages"][-1]["content"] else read
    requests, events, _ = mock_attempt([*replies, _done()])
    checks = events[-1]["ases"]["verification_checkpoints"]
    assert checks == [
        {"phase": 1, "step": 156, "bash_only": True, "outcome": first_miss},
        {"phase": 1, "step": 158, "bash_only": True, "outcome": "unknown_tool"},
        {"phase": 2, "step": 161, "bash_only": True, "outcome": "unknown_tool"},
        {"phase": 2, "step": 163, "bash_only": True, "outcome": "passed"},
    ]
    for row in checks:
        body = requests[row["step"] - 1]
        assert [m["role"] for m in body["messages"]] == ["system", "user"]
        assert "Verification checkpoint" in _user(body)
        assert [t["function"]["name"] for t in body["tools"]] == ["Bash"]
    assert "replace applied" in _user(requests[155]) and "replace applied" in _user(requests[162])
    # A rejected tool has no replay pair.
    assert [m["role"] for m in requests[156]["messages"]] == ["system", "user"]
    assert requests[154]["messages"][-1]["role"] == "tool"
    assert requests[163]["messages"][-1]["role"] == "tool"
    assert "Retry:" in _user(requests[157]) and "Retry:" in _user(requests[162])
    assert "Edit" in [t["function"]["name"] for t in requests[161]["tools"]]
    stats = events[-1]["ases"]
    assert stats["last_change_step"] == 162 and stats["verified_test_step"] == 163
    assert stats["turns_test"] == 1 and stats["turns_no_action"] == 3
    assert stats["turns_explore"] == 157
    assert stats["calls"]["main"] == stats["done_step"] == len(requests) == 164


@pytest.mark.skipif(platform.WINDOWS, reason="The Eval Bash runner uses POSIX process groups")
@pytest.mark.parametrize("exit_code", [0, 1])
def test_checkpoint_retry_requires_the_shell_receipt(mock_attempt, monkeypatch, tmp_path, exit_code):
    _standard_scout(monkeypatch, 50)
    # Exercise the actual shell tool with a local runner. Both cases print an
    # identical passing line, and the nonzero process must still block done.
    runner = tmp_path / "go"
    runner.write_text("#!/bin/sh\n[ \"$*\" = 'test ./...' ] || exit 2\necho 'ok example/pkg 0.01s'\n"
                      f"exit {exit_code}\n")
    runner.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    read = _function("Read", file="value.py")
    replies = [read] * 50
    replies[44] = _edit()
    replies[46] = _edit(old="value = 2", new="value = 3")
    replies[47] = _function("Bash", command="go test ./...")
    replies[48:] = [_done(), _done()]
    _, events, _ = mock_attempt(replies, status=exit_code)
    stats = events[-1]["ases"]
    assert [(c["step"], c["outcome"]) for c in stats["verification_checkpoints"]] == [
        (46, "unknown_tool"), (48, "nonzero" if exit_code else "passed")]
    assert stats["turns_test"] == 1 and stats["last_change_step"] == 47
    assert stats["verified_test_step"] == (0 if exit_code else 48)
    assert stats["done_step"] == (0 if exit_code else 49)


@pytest.mark.skipif(platform.WINDOWS, reason="The Eval Bash runner uses POSIX process groups")
@pytest.mark.parametrize("final_status", [0, 1])
def test_recheck_runs_on_latest_edit_and_returns_receipt_before_done(mock_attempt, monkeypatch, tmp_path, final_status):
    _standard_scout(monkeypatch, 200)
    # The local runner reads the actual checkout. The scripted model never
    # requests another test after step 161, even on the penultimate turn.
    runner = tmp_path / "go"
    runner.write_text("#!/bin/sh\n"
                      "[ \"$*\" = 'test ./...' ] || exit 2\n"
                      "read name op revision < value.py\n"
                      "echo \"checked revision $revision\"\n"
                      "echo 'ok example/pkg 0.01s'\n"
                      f"case $revision in 3|5) exit 0;; 9) exit {final_status};; *) exit 1;; esac\n")
    runner.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    edits = (152, 160, 163, 166, 173, 180, 187, 198)
    seen = {}

    def reply(body):
        step = int(re.search(r"# Step (\d+)\.", _user(body))[1])
        seen[step] = body
        if step in edits:
            old = edits.index(step) + 1
            return _edit(old=f"value = {old}", new=f"value = {old + 1}")
        if step == 153:
            return _reply(_call("Bash", {"command": "go test ./..."}), finish="length")
        if step in (155, 161):
            return _function("Bash", command="go test ./...")
        return _done() if step == 200 else _function("Read", file="value.py")

    requests, events, _ = mock_attempt(repeat(reply, 200), status=final_status)
    stats = events[-1]["ases"]
    checks = stats["verification_checkpoints"]
    assert [(c["step"], c["phase"], c["outcome"]) for c in checks] == [
        (153, 1, "tool_limit"), (155, 1, "nonzero"), (161, 2, "passed"),
        (169, 2, "passed"), (177, 2, "nonzero"), (185, 2, "nonzero"),
        (193, 2, "nonzero"), (199, 2, "nonzero" if final_status else "passed"),
    ]
    for step, revision in [(169, 5), (177, 6), (185, 7), (193, 8), (199, 9)]:
        assert step not in seen
        assert f"checked revision {revision}" in _user(seen[step + 1])
        assert seen[step + 1]["messages"][-1]["role"] == "user"
    assert "Edit" in [t["function"]["name"] for t in seen[178]["tools"]]
    assert stats["last_change_step"] == 198 and stats["last_test_step"] == 199
    assert stats["verified_test_step"] == (0 if final_status else 199)
    assert stats["done_step"] == (0 if final_status else 200)
    assert stats["calls"]["main"] == len(requests) == 195
    assert events[-1]["num_turns"] == 200


def test_late_partial_check_after_checkpoint_truncation_can_still_finish(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 50)
    read = _function("Read", file="value.py")
    results = iter([BashResult("FAIL", returncode=1), _GO_PASS, _GO_PASS])
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: next(results))
    full = _function("Bash", command="go test ./...")
    requests, events, _ = mock_attempt([
        _edit(), *[read] * 24, full, _edit(old="value = 2", new="value = 3"), *[read] * 13,
        _reasoning_limit(), *[read] * 6, _function("Bash", command="go test ./pkg"), full, _done(),
    ])
    assert "Verification checkpoint" in _user(requests[40])
    assert "Edit" in [t["function"]["name"] for t in requests[41]["tools"]]
    assert "did not verify the full suite" in _user(requests[48])
    assert [t["function"]["name"] for t in requests[48]["tools"]] == ["Bash"]
    assert [t["function"]["name"] for t in requests[49]["tools"]] == ["done"]
    stats = events[-1]["ases"]
    assert stats["turns_test"] == 3 and stats["reasoning_cutoffs"] == 1
    assert stats["verified_test_step"] == 49 and stats["done_step"] == 50


@pytest.mark.parametrize("command", eval_tools._SUITE_COMMANDS)
def test_offered_commands_require_a_real_passing_summary(command):
    state = EditRecovery(finish_by=9999)
    state.changed(1)
    state.observe_bash(2, command, BashResult("no tests ran", returncode=0))
    assert state.last_test_result == "no_summary" and not state.verified
    state.observe_bash(3, command, BashResult(_GO_PASS.text, returncode=1))
    assert state.last_test_result == "nonzero" and not state.verified


@pytest.mark.parametrize("command", ["go test ./pkg", "go test ./... 2>&1 | tail -10"])
def test_late_partial_success_gets_one_full_check_before_done(command):
    state = EditRecovery(finish_by=9999)
    state.changed(194)
    state.prepare(0, True, used=194, limit=200)
    assert state.verify_now  # Missed earlier phases do not pile up after a late first edit.
    state.prepare(0, True, used=195, limit=200)
    assert not state.verify_now
    state.observe_bash(198, command, _GO_PASS)
    state.prepare(0, True, used=198, limit=200)
    assert state.verify_now and not state.done_only and not state.check_completion()[0]
    assert "did not verify the full suite" in state.instruction()
    state.observe_bash(199, "go test ./...", _GO_PASS)
    state.prepare(0, True, used=199, limit=200)
    assert not state.verify_now and state.done_only and state.check_completion()[0]
    assert state.verified_test_step == 199 and state.done_step == 0


def test_checkpoint_never_converts_a_partial_or_truncated_reply_to_a_pass():
    state = EditRecovery(finish_by=9999)
    state.changed(12)
    checkpoints = []
    for used in range(12, 200):
        state.prepare(0, True, used=used, limit=200)
        if state.verify_now:
            checkpoints.append(used + 1)
            if len(checkpoints) == 1:
                state.length_stop = "reasoning_limit"
                state.record(Action("invalid", {}))
        if used >= 185:
            state.observe_bash(used + 1, "go test ./lib", _GO_PASS)
        assert not state.done_only and not state.check_completion()[0]
    assert checkpoints == [101, 103, 161, 163, 191, 193]
    assert state.total_cutoffs == 1 and state.last_passed_test_step == 0


def test_checkpoint_waits_for_an_edit_and_never_repeats_a_known_failure():
    state = EditRecovery(finish_by=9999)
    state.prepare(0, False, used=100, limit=200)
    assert not state.verify_now
    state.changed(110)
    state.prepare(0, True, used=110, limit=200)
    assert state.verify_now
    state.observe_bash(111, "go test ./...", BashResult("FAIL", returncode=1))
    state.prepare(0, True, used=160, limit=200)
    assert not state.verify_now and not state.done_only
    state.changed(161)
    state.prepare(0, True, used=161, limit=200)
    assert state.verify_now
    state.observe_bash(162, "go test ./...", _GO_PASS)
    state.prepare(0, True, used=190, limit=200)
    assert not state.verify_now and state.done_only


def test_same_step_recomposition_does_not_consume_an_offer_or_hide_it():
    state = EditRecovery(finish_by=9999)
    state.changed(155)
    for _ in range(2):
        state.prepare(0, True, used=155, limit=200)
        assert state.verify_now and "Verification checkpoint" in state.instruction()
    assert len(state.checkpoints) == 1
    state.observe_bash(156, "go test ./...", BashResult("FAIL", returncode=1))
    state.changed(157)
    state.prepare(0, True, used=157, limit=200)
    assert not state.verify_now and not state.verified
    assert state.checkpoints[0].outcome == "nonzero"


def test_two_missed_checks_only_exhaust_the_current_patch():
    state = EditRecovery(finish_by=9999)
    state.changed(160)
    for step in range(161, 201):
        state.prepare(0, True, used=step - 1, limit=200)
        if step in (164, 165, 166, 167, 198):
            assert not state.verify_now
            state.changed(step)
        if state.verify_now:
            assert state.recheck() is None
            state.record(Action("invalid", {"error": "Unknown tool name"}))
    assert [c.step for c in state.checkpoints] == [161, 163, 171, 173, 199]
    assert not state.check_completion()[0]


def test_suite_writing_to_the_checkout_cannot_rearm_itself():
    state = EditRecovery(finish_by=9999)
    state.changed(160)
    state.prepare(0, True, used=160, limit=200)
    state.observe_bash(161, "go test ./...", _GO_PASS)
    state.changed(162)
    state.prepare(0, True, used=168, limit=200)
    assert state.recheck() == Action("bash", {"command": "go test ./..."})
    state.observe_bash(169, "go test ./...", replace(_GO_PASS, changed=frozenset({"generated"})))
    state.changed(169)
    for used in range(169, 198):
        state.prepare(0, True, used=used, limit=200)
        assert not state.verify_now and not state.check_completion()[0]
    state.changed(198)
    state.prepare(0, True, used=198, limit=200)
    assert state.recheck() == Action("bash", {"command": "go test ./..."})


def test_recheck_never_replays_custom_shell_text_or_only_a_failed_command():
    state = EditRecovery(finish_by=9999)
    state.changed(160)
    state.observe_bash(161, "cd . && go test ./... 2>&1", _GO_PASS)
    assert state.verified
    state.changed(162)
    state.prepare(0, True, used=162, limit=200)
    assert state.verify_now and state.recheck() is None
    state.observe_bash(163, "go test ./...", BashResult("FAIL", returncode=1))
    state.changed(164)
    state.prepare(0, True, used=198, limit=200)
    assert state.verify_now and state.recheck() is None
    assert not state.check_completion()[0]


def test_missed_late_offer_never_takes_the_done_turn():
    state = EditRecovery(finish_by=9999)
    state.changed(197)
    state.observe_bash(198, "go test ./sub", _GO_PASS)
    state.prepare(0, True, used=198, limit=200)
    assert state.verify_now
    state.record(Action("invalid", {"error": "Unknown tool name"}))
    state.prepare(0, True, used=199, limit=200)
    assert not state.verify_now and not state.check_completion()[0]
    assert state.checkpoints[-1].outcome == "unknown_tool"


@pytest.mark.parametrize("finish_by,limit,used", [(None, 200, 160), (9999, 10, 8), (9999, 200, 199)])
def test_no_checkpoint_outside_standard_long_run_or_without_room_for_done(finish_by, limit, used):
    state = EditRecovery(finish_by=finish_by)
    state.changed(1)
    state.prepare(0, True, used=used, limit=limit)
    assert not state.verify_now and not state.done_only


@pytest.mark.parametrize("command,output,expected", [
    ("cd '{root}' && go test -count=1 ./... 2>&1", _GO_PASS.text, "passed"),
    ('cd -- "{root}/" && go test ./... -count 1', _GO_PASS.text, "passed"),
    ("cd . && python3 -m pytest -q", _PY_PASS.text, "passed"),
    ("cd '{root}/sub' && go test ./...", _GO_PASS.text, "unsupported"),
    ("cd '{root}'; go test ./...", _GO_PASS.text, "unsupported"),
    ("cd '{root}' && go test ./pkg 2>&1 | tail -20", _GO_PASS.text, "unsupported"),
    ("cd '{root}' && go test ./... | tee log", _GO_PASS.text, "unsupported"),
    ("go test ./pkg", _GO_PASS.text, "unsupported"),
    ("go test ./...", _GO_PASS.text + "FAIL\texample/pkg\n", "no_summary"),
    ("pytest -q", "1 passed, 1 error in 0.02s", "no_summary"),
    ("cargo test", "test result: ok. 3 passed; 0 failed; 0 filtered out", "passed"),
    ("cargo test", "test result: ok. 3 passed; 0 failed; 1 filtered out", "no_summary"),
    ("npm test", "Tests:  3 passed, 3 total", "passed"),
    ("npm test", "Tests:  2 passed, 1 failed, 3 total", "no_summary"),
])
def test_distinguish_attempts_from_verified_suites(tmp_path, command, output, expected):
    root = tmp_path / "source tree"
    cmd = command.format(root=root.as_posix())
    state = EditRecovery(finish_by=100)
    state.changed(197)
    state.record(Action("bash", {"command": cmd}))
    state.observe_bash(198, cmd, BashResult(output, returncode=0), workdir=root)
    state.prepare(99, True, used=198, limit=200)
    assert state.turn_counts["test"] == 1 and state.last_test_step == 198
    assert state.last_test_result == expected
    assert state.verified == state.done_only == (expected == "passed")


def test_implicit_done_from_prose_also_requires_verification(mock_attempt, monkeypatch):
    monkeypatch.setattr(eval_agent, "MAX_STEPS", 3)
    _, events, _ = mock_attempt([_edit(), _reply(text="Complete."), _reply(text="All tests passed.")], status=1)
    assert events[-1]["result"] == "Step limit reached"


def test_failed_partial_run_cannot_be_overridden_by_repeated_done(mock_attempt, monkeypatch, tmp_path):
    _standard_scout(monkeypatch, 5)
    failed = BashResult(_GO_PASS.text + "FAIL\texample/pkg\n", returncode=1)
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: failed)
    check = _function("Bash", command=f"cd '{tmp_path.as_posix()}' && go test ./pkg")
    requests, events, _ = mock_attempt([_edit(), _function("Read", file="value.py"), check,
                                       _done("not finished"), _done("passed")], status=1)
    assert "Cannot finish" in _user(requests[-1]) and "nonzero" in _user(requests[-1])
    assert {"Bash", "Edit"} <= {t["function"]["name"] for t in requests[-1]["tools"]}
    stats = events[-1]["ases"]
    assert stats["last_test_step"] == 3 and stats["last_test_result"] == "nonzero"
    assert stats["last_passed_test_step"] == stats["done_step"] == 0
    assert events[-1]["result"] == "Step limit reached"


def test_rejected_done_can_repair_then_verify_from_root(mock_attempt, monkeypatch, tmp_path):
    _standard_scout(monkeypatch, 6)
    results = iter([BashResult("FAIL", returncode=1), _GO_PASS])
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: next(results))
    check = _function("Bash", command=f"cd '{tmp_path.as_posix()}' && go test ./... 2>&1")
    requests, events, _ = mock_attempt([_edit(), check, _done("failed"), _edit(old="value = 2", new="value = 3"),
                                       check, _done("verified")])
    assert "Cannot finish" in _user(requests[3])
    stats = events[-1]["ases"]
    assert stats["last_change_step"] == 4 and stats["verified_test_step"] == 5
    assert stats["done_step"] == 6 and events[-1]["result"] == "verified"


def test_current_passing_suite_reserves_ten_steps_but_still_requires_done(mock_attempt, monkeypatch, tmp_path):
    _standard_scout(monkeypatch, 13)
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: _GO_PASS)
    requests, events, _ = mock_attempt([_edit(), _function("Bash", command="go test -count=1 ./..."),
                                       _function("Read", file="value.py"),
                                       _function("Write", file="blocked.py", content="late"), _done("Checked")])
    assert len(requests[2]["tools"]) > 1
    for body in requests[3:]:
        assert [tool["function"]["name"] for tool in body["tools"]] == ["done"]
        assert "Local tests passed at step 2" in _user(body)
    assert not (tmp_path / "blocked.py").exists()
    assert events[-1]["result"] == "Checked"
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["last_change_step"] == 1 and stats["verified_test_step"] == 2
    assert stats["last_passed_test_step"] == 2
    assert stats["early_finish_step"] == 4 and stats["done_step"] == 5


def test_new_edit_reopens_repair_until_retested(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 13)
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: _GO_PASS)
    check = _function("Bash", command="go test ./...")
    requests, events, _ = mock_attempt([_edit(), check, _edit(old="value = 2", new="value = 3"), check, _done()])
    assert len(requests[3]["tools"]) > 1 and len(requests[4]["tools"]) == 1
    stats = events[-1]["ases"]
    assert stats["last_change_step"] == 3 and stats["verified_test_step"] == 4
    assert stats["early_finish_step"] == stats["done_step"] == 5


def test_passing_local_suite_does_not_mask_missing_done(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 5)
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: _GO_PASS)
    _, events, _ = mock_attempt([_edit(), _function("Bash", command="go test ./..."), *[_done(" ")] * 3], status=1)
    assert events[-1]["result"] == "Step limit reached"
    stats = events[-1]["ases"]
    assert stats["early_finish_step"] == 3 and stats["done_step"] == 0


def test_command_tracking_does_not_qualify_a_pipeline(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 4)
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: _GO_PASS)
    requests, events, _ = mock_attempt([_function("Read", file="value.py"), _edit(),
                                       _function("Bash", command="go test ./... | tail"), _done()], status=1)
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert len(requests[3]["tools"]) > 1
    assert stats["last_test_step"] == 3 and stats["last_test_result"] == "unsupported"
    assert stats["turns_explore"] == stats["turns_edit"] == stats["turns_test"] == stats["turns_other"] == 1
    assert stats["turns_no_action"] == stats["verified_test_step"] == 0
    assert stats["done_step"] == 0 and events[-1]["result"] == "Step limit reached"


def test_shell_change_after_tests_invalidates_early_reserve(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 13)
    results = iter([_GO_PASS, BashResult("updated", frozenset({"value.py"}), 0)])
    monkeypatch.setattr(eval_agent, "run_bash", lambda *a, **kw: next(results))
    requests, events, _ = mock_attempt([_edit(), _function("Bash", command="go test ./..."),
                                       _function("Bash", command="format value.py"), *[_done()] * 10], status=1)
    assert "Cannot finish" in _user(requests[4])
    assert len(requests[3]["tools"]) > 1
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["last_change_step"] == 3 and stats["last_passed_test_step"] == 2
    assert stats["verified_test_step"] == stats["early_finish_step"] == 0
    assert stats["done_step"] == 0 and events[-1]["result"] == "Step limit reached"


@pytest.mark.parametrize("cmd,result", [
    ("echo PASS", _GO_PASS), ("go test ./... | tail", _GO_PASS), ("go test ./... || true", _GO_PASS),
    ("go test ./...\necho ok", _GO_PASS), ("go test -run TestSmall ./...", _GO_PASS),
    ("go test ./...", BashResult("ok\tx\t1.0s\nFAIL", returncode=1)),
    ("go test ./...", BashResult(_GO_PASS.text)), ("go test ./...", BashResult(_GO_PASS.text, frozenset({"x"}), 0)),
    ("go test ./...", BashResult("?  x [no test files]\nok\tx\t0.11s [no tests to run]", returncode=0)),
    ("pytest -q", BashResult("no tests ran", returncode=0)),
    ("pytest -q", BashResult("1 passed, 2 deselected in 0.02s", returncode=0)),
    ("pytest --collect-only", BashResult("1 passed in 0.02s", returncode=0)),
])
def test_ambiguous_or_failed_checks_cannot_cut_off_repairs(cmd, result):
    state = EditRecovery(finish_by=9999)
    state.changed(181)
    state.observe_bash(189, "go test ./...", _GO_PASS)
    assert state.verified_test_step == 189
    state.observe_bash(190, cmd, result)
    state.prepare(0, True, used=190, limit=200)
    assert not state.done_only and not state.verified_test_step and not state.early_finish_step
    assert state.last_passed_test_step == 189


def test_unedited_or_nonstandard_runs_never_gain_early_reserve():
    passed = BashResult("Bash exit code 0.\n=== 2 passed in 0.02s ===", returncode=0)
    state = EditRecovery(finish_by=9999)
    state.observe_bash(179, "pytest", passed)
    assert not state.verified_test_step
    state.changed(180)
    state.observe_bash(181, "python3 -m pytest -q", passed)
    state.observe_bash(182, "git diff --check", BashResult("", returncode=0))
    state.prepare(0, True, used=190, limit=200)
    assert state.done_only and state.verified_test_step == 181
    other = EditRecovery()
    other.changed(180)
    other.observe_bash(181, "pytest", passed)
    other.prepare(0, True, used=190, limit=200)
    assert not other.done_only and "verified_test_step" not in other.telemetry()


def test_rereading_same_range_after_an_edit_does_not_trigger_repeat_warning(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 200)
    read = _function("Read", file="value.py")
    requests, _, _ = mock_attempt([read, read, _edit(), read, _suite(), _done()])
    assert "source address was read recently" in _user(requests[2])
    assert "source address was read recently" not in _user(requests[4])


def test_last_turn_cannot_execute_prose_actions_or_mask_failure(mock_attempt, monkeypatch, tmp_path):
    _standard_scout(monkeypatch, 4)
    disguised = _reply(text=json.dumps({"action": "create_file", "args": {"file": "wrong.py", "content": "bad"}}))
    requests, events, _ = mock_attempt([_edit(), _suite(), disguised, _done(" ")], status=1)
    assert not (tmp_path / "wrong.py").exists() and len(requests) == 4
    assert events[-1]["result"] == "Step limit reached"
    assert (tmp_path / "value.py").read_text() == "value = 2\n"


def test_unchanged_worktree_keeps_edit_available_and_cutoff_is_charged(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 5)
    requests, events, _ = mock_attempt([_function("Read", file="value.py"), _reasoning_limit(), _edit(), _suite(), _done()])
    assert all("Edit" in [t["function"]["name"] for t in r["tools"]] for r in requests[:3])
    assert requests[2]["max_tokens"] == 16_384 and len(requests[-1]["tools"]) == 1
    assert events[-1]["num_turns"] == 5 and events[-1]["ases"]["last_change_step"] == 3


def test_evaluation_has_no_dollar_cap(mock_attempt, monkeypatch):
    read_model = eval_agent._model

    def priced(*args, **kwargs):
        selected = read_model(*args, **kwargs)
        return replace(selected, profile=replace(selected.profile, price_input=100_000))

    monkeypatch.setattr(eval_agent, "_model", priced)
    monkeypatch.setenv("ASES_C_RUN_USD", "0")
    monkeypatch.setenv("ASES_C_RUN_CALLS", "1")
    requests, events, _ = mock_attempt([_edit(), _suite(), _done()])
    assert len(requests) == 3 and events[-1]["total_cost_usd"] > 0.15


def test_function_prompt_scratchpad_and_legacy_json(mock_attempt):
    requests, events, _ = mock_attempt([
        _function("Write", file="value.py", content="test", scratchpad="I read the existing file"),
        _reply(text='{"action":"replace","args":{"file":"value.py","old":"value = 1","new":"value = 2"}}'),
        _suite(), _done(),
    ])
    system, user = requests[0]["messages"]
    assert "Call exactly one function" in system["content"] and "Call exactly one function" in user["content"]
    assert "run_tests" not in system["content"] + user["content"]
    assert "Reproduce the problem first" in system["content"] and "relevant tests with Bash" in system["content"]
    for tool in requests[0]["tools"]:
        schema = tool["function"]["parameters"]
        assert schema["properties"]["scratchpad"]["type"] == "string" and "scratchpad" not in schema["required"]
    assert "Use Edit for an existing file" in _user(requests[1])
    assert "I read the existing file" in _user(requests[2])
    # Even an accepted done function has a result, followed by the model's final text.
    uses = [event["message"]["content"][0] for event in events if event["type"] == "assistant"
            and event["message"]["stop_reason"] == "tool_use"]
    results = [event["message"]["content"][0] for event in events if event["type"] == "user"]
    assert [use["id"] for use in uses] == [result["tool_use_id"] for result in results]


_PLAIN_TOOLS = {"Read", "Write", "Edit", "Bash", "LS", "Grep", "done"}
_SWITCH_TOOLS = {"map": {"read_symbol", "callers", "impact"}, "knowledge": {"read"}, "experts": {"ask_region"},
                 "overview": {"expand"}, "board": {"board"}, "consult": {"consult"}}


@pytest.mark.parametrize("disabled", abilities.ALL)
def test_ablated_edit_tool_schemas_prompt_and_execution(disabled, mock_attempt, tmp_path, monkeypatch):
    enabled = []
    for ability, needs in abilities.NEEDS.items():
        if ability != disabled and set(needs) <= set(enabled):
            enabled.append(ability)
    baseline, _, _ = mock_attempt([_edit(), _suite(), _done()])
    (tmp_path / "value.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Notes\nExample documentation.\n", encoding="utf-8")
    monkeypatch.setattr(eval_agent.pkgutil, "get_data", lambda *_: json.dumps({"abilities": enabled}).encode())
    monkeypatch.setattr(eval_agent, "run_bash", lambda *_, **__: _PY_PASS)
    expected = _PLAIN_TOOLS.union(*(_SWITCH_TOOLS[name] for name in enabled if name in _SWITCH_TOOLS))
    if "map" in enabled and "overview" not in enabled:
        expected.add("list_regions")
    helpers = _reply(text='{"kind":"finding","claims":[],"requests":[]}')
    exploratory = {
        "LS": _function("LS"), "Grep": _function("Grep", pattern="value"),
        "Read": _function("Read", file="value.py", start_line=1, end_line=1),
        "Bash": _function("Bash", command="true"), "read_symbol": _function("read_symbol", symbol="value.value"),
        "callers": _function("callers", symbol="value.value"), "impact": _function("impact", symbol="value.value"),
        "read": _function("read", address="README.md#notes"), "expand": _function("expand", node="root"),
        "list_regions": _function("list_regions", page=1),
        "ask_region": _function("ask_region", region="r0", question="Describe the code"),
        "consult": _function("consult", question="Describe the code", rounds=[{"scope": "r0", "ask": "Check value"}]),
        "board": _function("board", op="query"),
    }
    replies = []
    rejected = sorted(set(eval_tools.ACTIONS) - expected)
    if rejected:
        replies.append(_function(rejected[0]))
        replies.append(_reply(text=json.dumps({"action": eval_tools.ACTIONS[rejected[0]], "args": {}})))
    for name, reply in exploratory.items():
        if name in expected:
            replies.append(reply)
            if name in {"ask_region", "consult"}:
                replies.append(helpers)
    replies.extend((_function("Write", file="new.txt", content="A new file."), _edit(), _suite(), _done()))
    requests, events, _ = mock_attempt(replies)
    first = requests[0]
    system, user = (message["content"] for message in first["messages"])
    schemas = {row["function"]["name"]: row["function"] for row in first["tools"]}
    assert set(schemas) == expected and events[0]["tools"] == list(schemas)
    assert all(not re.search(rf"\b{tool}\b", system) for tool in rejected)
    assert first["tools"] != baseline[0]["tools"]
    assert ("# Repository map" in user) is ("map" in enabled)
    assert ("documents and configuration" in system) is ("knowledge" in enabled)
    assert ("the orchestrator" in system) is ("experts" in enabled)
    assert ("# BOARD" in user) is ("board" in enabled)
    if disabled == "verify":
        schema = schemas["board"]
        assert schema["parameters"]["properties"]["op"]["enum"] == ["query", "note"]
        assert "verify" not in schema["description"] and "refute" not in schema["description"]
    if rejected:
        assert all("Unknown tool name" in _user(body) for body in requests[1:3])
    executed = [event["message"]["content"][0] for event in events if event["type"] in {"assistant", "user"}]
    assert {block["name"] for block in executed if block["type"] == "tool_use"} == expected
    assert all("unknown action" not in block["content"].lower() for block in executed if block["type"] == "tool_result")
    assert events[-1]["ases"]["abilities"] == enabled and (tmp_path / "value.py").read_text() == "value = 2\n"


@pytest.mark.parametrize("disabled", abilities.ALL)
def test_knockout_keeps_other_tools_usable(disabled, mock_attempt, monkeypatch, tmp_path):
    (tmp_path / "guide.md").write_text("# Guide\n", encoding="utf-8")
    # The temporary repository has no tracked files in the enclosing worktree.
    monkeypatch.setattr(cli_solve.index_cache, "_tracked_files", lambda root: None)
    selected = list(abilities.without(disabled))
    raw = json.dumps({"abilities": selected, "knockout": disabled}).encode()
    monkeypatch.setattr(eval_agent.pkgutil, "get_data", lambda *_: raw)
    actions = []
    if "overview" in selected:
        actions.append(_function("expand", node="root"))
    if "consult" in selected:
        actions.extend([_function("consult", question="Check", rounds=[{"scope": "code", "ask": "Check"}]),
                        _reply(text='{"kind":"finding","claims":[],"requests":[]}')])
    requests, events, _ = mock_attempt([*actions, _edit(), _suite(), _done()])
    names = {schema["function"]["name"] for schema in requests[0]["tools"]}
    for switch, tools in _SWITCH_TOOLS.items():
        assert (tools <= names) == (switch in selected)
    assert ("# Repository map" in _user(requests[0])) == ("map" in selected)
    if disabled == "knowledge":
        assert "guide.md" not in _user(requests[0]) and "documents and configuration" not in requests[0]["messages"][0]["content"]
    assert events[-1]["ases"]["abilities"] == selected
    if "consult" in selected:
        assert events[-1]["ases"]["calls"]["consult"] == 1
    assert all("unknown action" not in _user(body).lower() for body in requests if "tools" in body)


def test_plain_read_supports_board_review_without_map(mock_attempt, monkeypatch):
    monkeypatch.setattr(eval_agent.pkgutil, "get_data", lambda *_: b'{"abilities":["board","verify"]}')
    _, events, _ = mock_attempt([_function("board", op="note", text="Initial value", addresses=["value.py:L1-1"]),
                                 _function("Read", file="value.py", start_line=1, end_line=1),
                                 _function("board", op="verify", id="c000001", reason="The source shows 1"), _edit(), _suite(), _done()])
    results = [event["message"]["content"][0]["content"] for event in events if event["type"] == "user"]
    assert any("[verified]" in result for result in results)


def test_full_agent_only_verifies_complete_lines_delivered_by_plain_read(mock_attempt, monkeypatch, tmp_path):
    _lock_window(monkeypatch, 200_000)
    (tmp_path / "rules.py").write_text("first = 1\nsecond = 2\n# " + "x" * 4100 + "\n")
    verify = _function("board", op="verify", id="c000001", reason="Source checked")
    claim = {"id": "fact", "text": "Rule", "addresses": ["rules.py:L2-2"], "confidence": "high", "basis": "read"}
    _, events, _ = mock_attempt([
        lambda body: _function("ask_region", region=re.search(r"\br[0-9a-f]{12}\b", _user(body))[0],
                               question="What are the rules?"),
        _reply(text=json.dumps({"kind": "finding", "claims": [claim], "requests": []})),
        _function("Read", file="rules.py", start_line=1, end_line=1), verify,
        _function("Read", file="./rules.py", start_line=2), verify,
        _function("board", op="note", text="Long rule", addresses=["rules.py:L3-3"]),
        _function("board", op="verify", id="c000002", reason="Source checked"), _edit(), _suite(), _done(),
    ])
    results = [event["message"]["content"][0]["content"] for event in events if event["type"] == "user"]
    assert "[verified]" not in results[2] and "[verified]" in results[4] and "[verified]" not in results[6]
    assert "2: second = 2" in results[3]
    telemetry = events[-1]["ases"]
    assert telemetry["board_claims"] == 2 and telemetry["reviewed_claims"] == 1
    assert telemetry["expert_claims"] == telemetry["retained_claims"] == 1
    assert telemetry["retrievals"] == 2 and telemetry["retrieval_hits"] == 0
    parsed = eval_trace.parse_records(events)
    assert parsed["summary"]["ases"]["retrieval_hit_rate"] == 0
    assert "source_steps" not in parsed["summary"]["ases"]
    assert parsed["source_steps"][0]["retrieval"]["address"] == "rules.py:L1-1"


@pytest.mark.parametrize("disabled,recursive", [(None, True), ("verify", True), ("recursive", False),
                                               ("map", False), ("knowledge", False), ("experts", False), ("board", False)])
def test_result_counts_actual_recursive_edit_splits_and_expert_calls(disabled, recursive, mock_attempt, tmp_path, monkeypatch):
    monkeypatch.setattr(eval_agent.config, "SMALL_WINDOW", 32_000)
    enabled = abilities.without(disabled) if disabled else abilities.ALL
    raw = json.dumps({"abilities": enabled, "knockout": disabled}).encode()
    monkeypatch.setattr(eval_agent.pkgutil, "get_data", lambda *_: raw)
    files = [f"part{i}.py" for i in range(5)]
    for name in files:
        (tmp_path / name).write_text("# This source is longer than the region window allows.\n" * 350, encoding="utf-8")
    load = cli_solve.index_cache.load_or_build

    def regions(*args, **kwargs):
        idx = load(*args, **kwargs)
        idx.regions = [Region("r0", files, 50_000), *(Region(f"r{i}", [], 0) for i in range(1, 13))]
        return idx

    monkeypatch.setattr(cli_solve.index_cache, "load_or_build", regions)
    main = iter([_function("ask_region", region="r0", question="Read the source"), _edit(), _suite(), _done()])
    requests, events, _ = mock_attempt(repeat(lambda body: next(main) if "tools" in body else
                                               _reply(text='{"kind":"finding","claims":[],"requests":[]}')))
    telemetry = events[-1]["ases"]
    assert telemetry["regions"] == (None if disabled == "map" else 13)
    assert ("recursive" in telemetry["abilities"]) is recursive
    assert telemetry["splits"] == int(recursive)
    expert = sum("tools" not in body for body in requests)
    assert (expert > 0) == ("experts" in enabled)
    assert telemetry["calls"] == {"main": 4, "expert": expert, "consult": 0}
    assert (expert > 1) is recursive


@pytest.mark.parametrize("configuration", [b"{", b'{"abilities":null}', b'{"abilities":["verify"]}'])
def test_bad_baked_configuration_exits_with_clear_result(tmp_path, monkeypatch, capsys, configuration):
    monkeypatch.setattr(eval_agent.pkgutil, "get_data", lambda *_: configuration)
    assert eval_agent.main(["run", "--dir", str(tmp_path), "-m", "myai/model", "Fix it"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["type"] == "result" and result["is_error"]
    assert "能力" in result["result"] and result["ases"] == {
        "abilities": [], "regions": None, "calls": {"main": 0, "expert": 0, "consult": 0}, "splits": 0,
    }


def test_write_with_invalid_text_leaves_no_file_and_can_be_retried(mock_attempt, tmp_path):
    requests, _, _ = mock_attempt([_function("Write", file="new.py", content="\udcff"),
                                   _function("Write", file="new.py", content="data = 1\n"), _suite(), _done()])
    assert "Write failed" in _user(requests[1])
    assert (tmp_path / "new.py").read_text() == "data = 1\n"


def test_repeated_done_without_edits_is_refused(mock_attempt, monkeypatch):
    monkeypatch.setattr(eval_agent, "MAX_STEPS", 2)
    requests, events, _ = mock_attempt([_done("Nothing required"), _done("No patch is possible")], status=1)
    assert "No files have changed" in _user(requests[1])
    assert requests[1]["messages"][-1]["role"] == "tool"
    assert events[-1]["result"] == "Step limit reached"


def test_absolute_paths_within_workdir(mock_attempt, tmp_path):
    value = str(tmp_path / "value.py")
    new_file = tmp_path / "src" / "new.py"
    outside = tmp_path.parent / "outside-agent-test.py"
    parent_reference = str(tmp_path / ".." / outside.name)
    doc = tmp_path / "README.md"
    doc.write_text("# Notes\nSome evidence\n")
    config = tmp_path / "settings.toml"
    config.write_text("[scope]\nsetting = 23\n")
    replies = [_function("Read", file=value), _function("LS", prefix=str(tmp_path)),
               _function("Grep", pattern="value = 1", path=[value]),
               _function("read", address=value + ":L1-1"), _function("read", address=f"{doc}#notes"),
               _function("read", address=f"key:{config}#scope.setting"),
               _function("Write", file=str(outside), content="unwanted"),
               _function("Read", file=parent_reference), _function("Write", file=str(new_file), content="data = 1\n"),
               _edit(file=value), _suite(), _done()]
    requests, _, _ = mock_attempt(replies)
    for request, text in zip(requests[1:], ("1: value = 1", "Files matching ''", "1 matches in 1 files", "# value.py:L1-1",
                                            "Some evidence", "setting = 23", "within the task workdir",
                                            "within the task workdir", "Created src/new.py", "replace applied", "1 passed"), strict=True):
        assert text in _user(request)
    assert new_file.read_text() == "data = 1\n"
    assert (tmp_path / "value.py").read_text() == "value = 2\n" and not outside.exists()


@pytest.mark.parametrize("key,expected", [("EMPTY", "EMPTY"), ("your_api_key_here", "your_api_key_here"),
                                           ("synthetic-credential-abcdef", "[REDACTED]")])
def test_reply_redaction_preserves_placeholders(mock_attempt, monkeypatch, tmp_path, key, expected):
    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1/test/v1")
    requests, events, stderr = mock_attempt([_edit(new=f"value = {key}\npath = '/test'"), _suite(), _done(f"Updated {key}")])
    assert (tmp_path / "value.py").read_text() == f"value = {expected}\npath = '/test'\n"
    assert events[-1]["result"] == f"Updated {expected}"
    if key != expected:
        assert key not in json.dumps(events) + stderr + json.dumps(requests)


@pytest.mark.parametrize("code", [400, 404])
def test_model_route_fallback_is_remembered(mock_attempt, monkeypatch, code):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"provider":{"runner":{}}}')
    requests, events, _ = mock_attempt([
        (code, {"error": {"message": "Unknown model"}}), _edit(), _suite(), _done(),
    ], argv=["run", "--model", "runner/team/model", "Fix"])
    assert [body["model"] for body in requests] == ["team/model"] + ["runner/team/model"] * 3
    assert events[0]["model"] == "runner/team/model"


def test_anthropic_does_not_replay_malformed_calls(mock_attempt, monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1/mock-attempt/fixture-route")

    def reply(name, args, ident=None):
        block = {"type": "tool_use", "name": name, "input": args}
        if ident is not None:
            block["id"] = ident
        return {"content": [block], "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 2}}

    requests, events, _ = mock_attempt([reply("Read", {"file": "value.py"}),
                                       reply("Edit", {"file": "value.py", "old": "value = 1", "new": "value = 2"}, "edit1"),
                                       reply("Bash", {"command": _SUITE}, "test1"),
                                       reply("done", {"summary": "Edited"}, "done1")])
    assert all(body["model"] == "model" for body in requests)
    assert len(requests[1]["messages"]) == 1 and "missing an ID" in requests[1]["messages"][0]["content"]
    assert requests[2]["messages"][-2]["content"][0]["id"] == "edit1"
    assert requests[2]["messages"][-1]["content"][0]["tool_use_id"] == "edit1"
    assert events[-1]["usage"]["input_tokens"] == 20


@pytest.mark.skipif(platform.WINDOWS, reason="Bash runs in a POSIX process group")
def test_bash_changes_invalidate_board_immediately_and_refresh_index_on_demand(mock_attempt, monkeypatch, tmp_path):
    (tmp_path / "value.py").write_text("def value():\n    return 1\n")
    build = orchestrator.build_index
    builds = []

    def count(*args, **kwargs):
        builds.append(1)
        return build(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "build_index", count)
    seen = []
    replies = [_function("board", op="note", text="Initial return", addresses=["sym:value.value"]),
               _edit(old="return 1", new="return 1\n    pass"),
               _function("Bash", command="printf 'def added():\\n    return 3\\n' > added.py"),
               _function("board", op="query", filter="stale"), _function("Read", file="value.py"),
               _function("read", address="sym:added.added"), _suite(), _done()]
    requests, _, _ = mock_attempt(replies, inspect=lambda *args: seen.append(len(builds)))
    assert seen == [1, 1, 1, 1, 1, 1, 2, 2]
    assert "[stale" in _user(requests[4])
    assert "3:     pass" in _user(requests[5])
    assert "return 3" in _user(requests[6])


@pytest.mark.skipif(platform.WINDOWS, reason="Bash runs in a POSIX process group")
def test_bash_only_edit_completes_and_reproduces_a_failure(mock_attempt, tmp_path):
    requests, events, _ = mock_attempt([_function("Bash", command="grep -q 'value = 2' value.py"),
                                       _function("Bash", command="printf 'value = 2\\n' > value.py"),
                                       _function("Bash", command="grep -q 'value = 2' value.py"), _suite(), _done()])
    assert "Bash exit code 1" in _user(requests[1])
    assert "Changed paths (1): value.py" in _user(requests[2])
    assert "Bash exit code 0" in _user(requests[3])
    assert events[-1]["num_turns"] == 5 and (tmp_path / "value.py").read_text() == "value = 2\n"


@pytest.mark.parametrize("cc", [False, True])
def test_single_dash_leading_prompt_and_missing_ca_warnings(mock_attempt, monkeypatch, tmp_path, cc):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://127.0.0.1/prefix/v1")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing-ssl"))
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(tmp_path / "missing-node"))
    prompt = '-mfoo crashes when value is missing. Preserve "$(quoted)"'
    argv = (["-p", prompt, "--model", "myai/model", "--dangerously-skip-permissions"] if cc
            else ["run", "--model", "myai/model", prompt])
    requests, _, stderr = mock_attempt([_edit(), _suite(), _done()], argv=argv)
    assert prompt in _user(requests[0])
    assert "warning: SSL_CERT_FILE" in stderr and "warning: NODE_EXTRA_CA_CERTS" in stderr


def test_unexpected_exception_still_has_result(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "a-synthetic-credential")

    def during_solve(*args, **kwargs):
        raise TypeError("Unexpected failure with a-synthetic-credential")

    monkeypatch.setattr(eval_agent, "solve_workspace", during_solve)
    assert eval_agent.main(["run", "--dir", str(tmp_path), "-m", "myai/m", "Fix"]) == 1
    stdout, stderr = capsys.readouterr()
    result = json.loads(stdout.splitlines()[-1])
    assert result["type"] == "result" and result["subtype"] == "error_during_execution"
    assert result["result"] == "Unexpected failure with [REDACTED]"
    assert "a-synthetic-credential" not in stdout + stderr


def test_stream_forces_utf8_and_escapes_bad_codepoints(mock_attempt, monkeypatch):
    buffers = [io.BytesIO(), io.BytesIO()]
    streams = [io.TextIOWrapper(buffer, encoding="latin-1") for buffer in buffers]
    with monkeypatch.context() as scoped:
        scoped.setattr("sys.stdout", streams[0])
        scoped.setattr("sys.stderr", streams[1])
        mock_attempt([_edit(new="value = 2  # 中文"), _suite(), _done("已修复\udcff")], capture=False)
    stdout, stderr = (buffer.getvalue().decode("utf-8") for buffer in buffers)
    assert json.loads(stdout.splitlines()[-1])["result"] == "已修复\udcff"
    assert "中文" in stdout and "中文" in stderr
    assert all(stream.encoding == "utf-8" and stream.errors == "backslashreplace" for stream in streams)


@pytest.mark.parametrize("standalone", [False, True])
def test_default_edit_retains_legacy_prompt_tests_and_eager_index(standalone, tmp_path, monkeypatch):
    (tmp_path / "value.py").write_text("value = 1\n")
    fake = FakeClient([
        '{"action":"bash","args":{"command":"touch forbidden.py"}}',
        '{"action":"replace","args":{"file":"value.py","old":"1","new":"2"}}',
        "Done with everything.", "Done with everything.",
        '{"action":"done","args":{"summary":"Explicit done"}}',
    ])
    build = orchestrator.build_index
    calls = []

    def count(*args, **kwargs):
        calls.append(len(fake.calls))
        return build(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "build_index", count)
    monkeypatch.setattr(orchestrator, "_git", lambda *args: "")
    outcome = orchestrator.solve(Task("t", "U1", 0, 0, "Fix"), tmp_path, llm=fake, pi=None, run_id="r",
                                 window=10_000, standalone=standalone,
                                 techniques=Techniques(index="knowledge", protocol="v2"))
    assert outcome.answer_text == "Explicit done" and len(fake.calls) == 5
    assert calls == [0, 2] and not (tmp_path / "forbidden.py").exists()
    assert all(call["max_tokens"] == 1_500 and call["json_mode"] for call in fake.calls)
    assert "Reply with exactly ONE JSON object" in fake.calls[0]["messages"][0]["content"]
    assert "No test command configured." in _user(fake.calls[0])
    assert "Invalid or unknown action 'bash'" in _user(fake.calls[1])


def test_default_overflow_keeps_legacy_handling(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "_git", lambda *args: "")

    def overflow(*args):
        raise ContextOverflow("mock overflow")

    client = FakeClient(responder=overflow)
    task = Task("t", "U1", 0, 0, "Fix")
    bench = orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="r", window=10_000, max_steps=2)
    assert bench.meta["error"] == "step limit" and len(client.calls) == 2
    with pytest.raises(ContextOverflow):
        orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="r", window=10_000, standalone=True)
    assert len(client.calls) == 3


@pytest.mark.parametrize(("status", "recovered"), [(408, True), (429, True), (500, True), (400, False), (401, False)])
def test_rate_limits_and_server_errors_do_not_end_the_attempt(monkeypatch, status, recovered):
    def complete(*args, **kwargs):
        error = eval_tools.LLMError(f"HTTP {status}")
        error.status = status
        raise error

    client = eval_tools.EvalToolClient(exchange=eval_tools.ToolExchange("run"), context_window=100_000, model="m",
                                       port=1, timeout_s=1)
    monkeypatch.setattr(client, "complete", complete)
    if recovered:
        assert json.loads(client.chat([], run_id="run", window=1).text)["action"] == "invalid"
    else:
        with pytest.raises(eval_tools.LLMError):
            client.chat([], run_id="run", window=1)


@pytest.mark.skipif(platform.WINDOWS, reason="Bash runs in a POSIX process group")
def test_write_and_bash_new_files_appear_in_platform_patch(mock_attempt, tmp_path):
    platform.run_git("init", "-q", cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "existing.txt").write_text("existing\n")
    mock_attempt([_function("Write", file="written [1].txt", content="written by agent\n"),
                  _function("Bash", command="echo shell > shell.txt && echo changed >> existing.txt && touch ignored.txt"),
                  _suite(), _done()])
    diff = platform.run_git("diff", cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert diff.count("new file mode") == 2
    assert "written [1].txt" in diff and "+written by agent" in diff
    assert "shell.txt" in diff and "+shell" in diff
    assert "existing.txt" not in diff and "ignored.txt" not in diff
    assert not platform.run_git("diff", "--cached", cwd=tmp_path, capture_output=True, check=True).stdout


def test_trace_counts_write_edit_done_with_reused_call_id(mock_attempt):
    from ases.eval_trace import parse

    _, records, _ = mock_attempt([_function("Write", file="new.txt", content="new"), _edit(), _suite(), _done()])
    trace = parse("\n".join(json.dumps(record) for record in records))
    assert trace["summary"]["tools"] == {"Write": 1, "Edit": 1, "Bash": 1, "done": 1}
    assert all(not event["pending"] for event in trace["events"] if event["kind"] == "tool")


def test_recover_after_length_stop_without_executing_partial_edits(mock_attempt, tmp_path, monkeypatch):
    _lock_window(monkeypatch, 200_000)
    (tmp_path / "another.py").write_text("other_value = 11\n")
    (tmp_path / "earlier.py").write_text("early_evidence = 42\n")
    truncated = _reply(_call("Write", {"file": "partial.py", "content": "bad"}), text="partial", finish="length")
    requests, events, _ = mock_attempt([
        _function("Read", file="earlier.py"), _function("Read", file="another.py"),
        _function("Read", file="value.py", scratchpad="Keep my plan"), truncated, _reply(text="", finish="length"),
        _reply(text='{"kind":"finding","claims":[],"requests":[]}'), _edit(), _suite(), _done(),
    ])
    assert len(requests) == 9
    assert "at most 20 changed lines" in _user(requests[4]) and "early_evidence = 42" in _user(requests[4])
    assert "tools" not in requests[5] and "[ASES automatic recovery]" in _user(requests[5])
    compact = _user(requests[6])
    assert "early_evidence = 42" not in compact
    assert all(x in compact for x in ("Keep my plan", "value = 1", "Fix value.py", "temporarily hidden", "ask_region"))
    assert "early_evidence = 42" in _user(requests[7]) and "temporarily hidden" not in _user(requests[7])
    assert not (tmp_path / "partial.py").exists() and (tmp_path / "value.py").read_text() == "value = 2\n"
    assert all("partial.py" not in str(row) for row in requests + events)
    assert all(estimate_prompt(req) + req["max_tokens"] <= 200_000 for req in requests)
    summary = eval_trace.parse_records(events)["summary"]
    assert summary["turns"] == 8 and summary["tools"]["ask_region"] == 1
    stats = summary["ases"]
    assert stats["calls"] == {"main": 8, "expert": 1, "consult": 0}
    assert stats["output_cutoffs"] == 2 and stats["recovery_expert"] == stats["resumed_after_cutoff"] == 1
    assert "unusable_tail" not in stats


@pytest.mark.parametrize("disabled", [True, False])
def test_cutoff_advisory_obeys_expert_switch_and_eight_turn_stop(mock_attempt, tmp_path, monkeypatch, disabled):
    _lock_window(monkeypatch, 200_000, abilities=abilities.without("experts") if disabled else abilities.ALL)
    (tmp_path / "another.py").write_text("other_value = 11\n")
    cutoff = _reply(text="", finish="length")
    helper = [] if disabled else [_reply(text='{"kind":"finding","claims":[],"requests":[]}')]
    requests, events, _ = mock_attempt([
        _function("Read", file="another.py"), _function("Read", file="value.py"), cutoff, cutoff, *helper,
        _reply(text="try again"), _reply(_call("Edit", '{"file":')), *([cutoff] * 4),
    ], status=1)
    assert len(requests) == 10 + len(helper) and "consecutive unusable" in events[-1]["result"]
    summary = eval_trace.parse_records(events)["summary"]
    stats = summary["ases"]
    assert stats["calls"]["main"] == summary["turns"] == 10
    assert stats["recovery_expert"] == stats["calls"]["expert"] == len(helper)
    assert stats["output_cutoffs"] == 6 and stats["resumed_after_cutoff"] == 0
    assert stats["unusable_tail"] == ["output_limit"] * 2 + ["prose", "tool_json"] + ["output_limit"] * 4
    assert (tmp_path / "value.py").read_text() == "value = 1\n"


def test_cutoff_cannot_consume_last_main_call_or_complete_an_edit(mock_attempt, tmp_path, monkeypatch):
    _lock_window(monkeypatch, 200_000)
    monkeypatch.setattr(eval_agent, "MAX_CALLS", 7)
    (tmp_path / "another.py").write_text("other_value = 11\n")
    cutoff = _reply(text="Incomplete text", finish="length")
    requests, events, _ = mock_attempt([
        _function("Read", file="another.py"), _function("Read", file="value.py"), _edit(), _suite(), cutoff, cutoff, _done("real finish"),
    ])
    assert len(requests) == 7 and events[-1]["result"] == "real finish"
    assert events[-1]["ases"]["recovery_expert"] == 0 and all("tools" in req for req in requests)


def _reasoning_limit(total=16_384):
    reply = _reply(text=None, finish="length")
    reply["choices"][0]["message"]["reasoning_content"] = "private-reasoning-marker"
    reply["usage"].update(completion_tokens=total, output_tokens_details={"reasoning_tokens": total})
    return reply


@pytest.mark.parametrize("cap, retry", [(None, 32_768), (65_536, 32_768), (24_000, 24_000), (4096, 4096)])
def test_reasoning_only_shortens_prompt_and_raises_one_request_within_caps(mock_attempt, tmp_path, monkeypatch, cap, retry):
    _lock_window(monkeypatch, 200_000)
    if cap is not None:
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"provider": {"myai": {
            "models": {"model": {"limit": {"output": cap}}}}}}))
    (tmp_path / "past.py").write_text("old_observation = 42\n")
    normal = min(16_384, cap or 16_384)
    requests, events, stderr = mock_attempt([
        _function("Read", file="past.py"), _function("Read", file="value.py"),
        _function("Read", file="value.py", scratchpad="verified public checkpoint"),
        _reasoning_limit(normal), _edit(), _suite(), _done(),
    ])
    assert [req["max_tokens"] for req in requests] == [normal] * 4 + [retry, normal, normal]
    assert all(estimate_prompt(req) + req["max_tokens"] <= 200_000 for req in requests)
    assert "private-reasoning-marker" not in str(requests) + str(events) + stderr
    assert "old_observation = 42" in _user(requests[3]) and "old_observation = 42" not in _user(requests[4])
    assert all(item in _user(requests[4]) for item in ("past.py:L1-1", "verified public checkpoint", "one local subgoal"))
    assert "old_observation = 42" in _user(requests[5])
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["output_cutoffs"] == stats["reasoning_cutoffs"] == stats["resumed_after_cutoff"] == 1
    assert stats["extended_output"] == (retry if retry > normal else 0)
    assert (tmp_path / "value.py").read_text() == "value = 2\n"


def test_repeated_reasoning_stops_keep_focus_across_usable_actions_and_measure_cost(mock_attempt, monkeypatch, tmp_path):
    _lock_window(monkeypatch, 200_000)
    (tmp_path / "past.py").write_text("old_observation = 42\n")
    clock = iter(range(100))
    monkeypatch.setattr(eval_tools, "monotonic", lambda: next(clock))
    read = _function("Read", file="value.py", scratchpad="keep my checkpoint")
    requests, events, stderr = mock_attempt([
        _function("Read", file="past.py"), _reasoning_limit(), read, _reasoning_limit(), read,
        *([read] * 6), _edit(), _suite(), _done(),
    ])
    assert "old_observation = 42" in _user(requests[3])
    assert "old_observation = 42" not in _user(requests[5])
    assert "Repeated reasoning limits" in _user(requests[5]) and "keep my checkpoint" in _user(requests[5])
    assert "Repeated reasoning limits" not in _user(requests[-1])
    assert [body["max_tokens"] for body in requests].count(32_768) == 1
    assert "private-reasoning-marker" not in str(requests) + str(events) + stderr
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["reasoning_cutoffs"] == stats["resumed_after_cutoff"] == 2
    assert stats["reasoning_wait_ms"] == 2000 and stats["reasoning_output_tokens"] == 32_768
    assert stats["focused_turns"] == 8 and "closing_turns" not in stats
    assert stats["focus_after"] == 2 and stats["reasoning_relapses"] == 1


def test_eval_scout_keeps_short_history_after_first_recovery_without_losing_checkpoint(
        mock_attempt, monkeypatch, tmp_path):
    _lock_window(monkeypatch, 200_000, opencode="scout")
    monkeypatch.setattr(eval_bundle, "extract_opencode", lambda state: state / "opencode")
    monkeypatch.setattr(eval_opencode.OpenCodeRun, "run", lambda *a, **kw: "Investigate value.py")
    (tmp_path / "past.py").write_text("old_observation = 42\n")
    read = _function("Read", file="value.py", scratchpad="verified public checkpoint")
    requests, events, stderr = mock_attempt([
        _function("Read", file="past.py"), read, read, _reasoning_limit(), *([read] * 7), _edit(), _suite(), _done(),
    ])
    assert "old_observation = 42" in _user(requests[3])
    for body in requests[5:12]:
        text = _user(body)
        assert "old_observation = 42" not in text
        assert "verified public checkpoint" in text and "Fix value.py" in text
        assert "Reasoning limit." in text and "Repeated reasoning limits" not in text
    assert "Reasoning limit." not in _user(requests[-1])
    assert "private-reasoning-marker" not in str(requests) + str(events) + stderr
    assert all(estimate_prompt(req) + req["max_tokens"] <= 200_000 for req in requests)
    assert [r["max_tokens"] for r in requests].count(32_768) == 1
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["focus_after"] == 1 and stats["focused_turns"] == 8 and stats["reasoning_relapses"] == 0
    assert stats["resumed_after_cutoff"] == 1 and (tmp_path / "value.py").read_text() == "value = 2\n"


def test_early_focus_sends_less_history_in_controlled_replay(mock_attempt, monkeypatch, tmp_path):
    _lock_window(monkeypatch, 200_000, opencode="scout")
    monkeypatch.setattr(eval_bundle, "extract_opencode", lambda state: state / "opencode")
    monkeypatch.setattr(eval_opencode.OpenCodeRun, "run", lambda *a, **kw: "Investigate value.py")
    (tmp_path / "past.py").write_text("".join(f"original_{i} = {i}\n" for i in range(200)))
    read = _function("Read", file="value.py", scratchpad="public checkpoint")
    replies = [_function("Read", file="past.py"), read, read, _reasoning_limit(), read, read,
               _reasoning_limit(), read, _edit(), _suite(), _done()]
    record = orchestrator.EditRecovery.record

    def prior(self, action):
        self.focus_on_first = False
        return record(self, action)

    current, after, _ = mock_attempt(replies)
    result = (tmp_path / "value.py").read_bytes()
    (tmp_path / "value.py").write_text("value = 1\n")
    monkeypatch.setattr(orchestrator.EditRecovery, "record", prior)
    control, before, _ = mock_attempt(replies)
    assert result == (tmp_path / "value.py").read_bytes() == b"value = 2\n"
    assert [r["max_tokens"] for r in current] == [r["max_tokens"] for r in control]
    assert after[-1]["ases"]["reasoning_relapses"] == before[-1]["ases"]["reasoning_relapses"] == 1
    assert sum(map(estimate_prompt, current)) < sum(map(estimate_prompt, control))


def test_after_focus_reuses_addresses_preserving_tests_edits_and_new_reads(mock_attempt, monkeypatch, tmp_path):
    _standard_scout(monkeypatch, 200)
    old = "".join(f"old_evidence_{i} = 'a long line for the source history replay of the main loop'\n"
                  for i in range(80))
    (tmp_path / "past.py").write_text(old)
    first = _function("Read", file="past.py")
    read = _function("Read", file="value.py", scratchpad="keep the checkpoint")
    monkeypatch.setattr(eval_agent, "run_bash", lambda root, args, *a, **kw: _PY_PASS if args["command"] == _SUITE
                        else BashResult("Bash exit code 1.\nfailure_marker", returncode=1))
    replies = [first, _function("Bash", command="pytest"), read, read, _reasoning_limit(), *([read] * 8),
               first, _edit(file="past.py", old="old_evidence_0", new="new_evidence_0"), first, _suite(), _done()]
    requests, events, _ = mock_attempt(replies)
    assert "old_evidence_20" in _user(requests[4])
    restored = _user(requests[13])
    assert "old_evidence_20" not in restored
    assert all(s in restored for s in ('file="past.py" start_line=1 end_line=80', "failure_marker",
                                        "keep the checkpoint", "Fix value.py"))
    assert "old_evidence_20" in _user(requests[14])
    assert "file changed since this read" in _user(requests[15])
    assert "new_evidence_0" in _user(requests[-1])
    assert all(estimate_prompt(req) + req["max_tokens"] <= 200_000 for req in requests)
    assert "old_evidence_20" in str(events) and "private-reasoning-marker" not in str(requests)
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["archived_reads"] == 1 and stats["archive_references"] == 5 and stats["archive_rereads"] == 1
    assert stats["after_focus_turns"] == 5 and stats["after_focus_cutoffs"] == 0
    assert stats["last_test_result"] == "passed" and stats["turns_test"] == 2 and stats["turns_no_action"] == 1
    # Replay the same actions with only restoration changed.
    final = (tmp_path / "past.py").read_text()
    (tmp_path / "past.py").write_text(old)
    monkeypatch.setattr(ReadHistory, "cutoff", lambda self: None)
    control, _, _ = mock_attempt(replies)
    assert final == (tmp_path / "past.py").read_text()
    assert "old_evidence_20" in _user(control[13])
    assert requests[:13] == control[:13]
    assert sum(map(estimate_prompt, requests)) < sum(map(estimate_prompt, control))


def test_history_preserves_recent_partial_and_changed_reads_and_absolute_indices():
    history = ReadHistory()
    raw = "evidence" * 800
    for pos, path in enumerate(("unchanged", "changed", "partial", "recent1", "recent2"), start=3):
        history.observe(pos, (Address(path, 4, 90),), raw)
    history.delivered([raw, raw, raw[:500], raw, raw], 3)
    history.delivered([raw] * 5, 3)
    history.changed({"changed"})
    history.cutoff()
    original = [raw] * 5
    refs = history.project(original, 3)
    assert "unchanged" in refs[0] and refs[1:] == original[1:]
    assert original == [raw] * 5 and history.project([raw], 7) == [raw]
    assert history.telemetry()["archive_references"] == 0
    history.delivered(refs, 3)
    assert history.telemetry()["archive_references"] == 1


def test_address_savings_do_not_resurrect_out_of_budget_history():
    history = ReadHistory()
    raw = "large_page " * 600
    obs = ["leave_out " * 430, raw, "recent1", "recent2"]
    history.observe(1, (Address("long.py", 3, 80),), raw)
    for _ in range(2):
        history.delivered(obs, 0)
    history.cutoff()
    st = orchestrator.LoopState(task_text="task", observations=obs)
    window = orchestrator.MAX_OUTPUT + 3100
    # Recomposition can shrink the available prompt while the index keeps
    # the large-window history policy.
    budgets = orchestrator.Budgets.for_window(200_000)
    control = orchestrator._compose("solve", None, st, window, budgets, tool_mode=True)
    recovery = EditRecovery(history=history, finish_by=10)
    view = orchestrator.PromptView()
    revised = orchestrator._compose("solve", None, st, window, budgets, tool_mode=True, recovery=recovery, view=view)
    assert "leave_out" not in str(control) and "large_page" in str(control)
    assert "leave_out" not in str(revised) and "large_page" not in str(revised)
    assert view.offset == 1 and "long.py" in view.observations[0] and view.observations[-2:] == obs[-2:]
    assert st.observations[1] == raw


def test_reasoning_stop_after_recovery_is_outside_the_short_relapse_window(mock_attempt, monkeypatch):
    _standard_scout(monkeypatch, 200)
    read = _function("Read", file="value.py")
    _, events, _ = mock_attempt([_reasoning_limit(), *[read] * 8, _reasoning_limit(), _edit(), _suite(), _done()])
    stats = eval_trace.parse_records(events)["summary"]["ases"]
    assert stats["reasoning_relapses"] == 0 and stats["reasoning_cutoffs"] == 2
    assert stats["after_focus_turns"] == stats["after_focus_cutoffs"] == 1
    assert [row["step"] for row in stats["reasoning_samples"]] == [1, 10]
    assert stats["archived_reads"] == stats["archive_references"] == 0


def test_sample_only_aligned_main_turns_and_ignore_unmetered_calls():
    rows = [{"run_id": "main", "status": 200, "prompt_tokens": n, "cache_hit": 3} for n in (10, 20, 30)]
    rows.insert(0, {"run_id": "main.expert", "status": 200, "prompt_tokens": 999})
    assert eval_agent._cutoff_samples([2], 3, rows, "main") == [
        {"step": 2, "before": [10, 3], "at": [20, 3], "after": [30, 3]}]
    assert eval_agent._cutoff_samples([2], 2, rows, "main") == [{"step": 2}]
    rows[2]["unmetered"] = True
    assert "at" not in eval_agent._cutoff_samples([2], 3, rows, "main")[0]
    rows[2]["status"] = 502
    assert eval_agent._cutoff_samples([2], 3, rows, "main") == [{"step": 2}]


def test_standard_scout_soft_finish_preserves_actual_edit_and_done(mock_attempt, monkeypatch, tmp_path):
    _lock_window(monkeypatch, 200_000, opencode="scout")
    monkeypatch.setattr(eval_agent, "_SOFT_FINISH_S", 90)
    monkeypatch.setattr(eval_bundle, "extract_opencode", lambda state: state / "opencode")
    monkeypatch.setattr(eval_opencode.OpenCodeRun, "run", lambda *a, **kw: "Investigate value.py")
    requests, events, _ = mock_attempt([_reasoning_limit(), _edit(), _suite(), _done("Edited and tested")])
    assert "Soft completion target" in _user(requests[0])
    assert "No edit recorded" in _user(requests[1])
    assert "full local suite" in _user(requests[2])
    assert "Close out the current patch" in _user(requests[3])
    assert all(req["max_tokens"] == 16_384 for req in requests)
    assert (tmp_path / "value.py").read_text() == "value = 2\n"
    assert events[-1]["result"] == "Edited and tested"
    assert events[-1]["ases"]["closing_turns"] == 4


def test_eight_reasoning_only_replies_keep_stop_and_do_not_replay_or_repeat_raise(mock_attempt, monkeypatch):
    _lock_window(monkeypatch, 200_000)
    requests, events, _ = mock_attempt([_reasoning_limit()] * 8, status=1)
    assert [req["max_tokens"] for req in requests] == [16_384, 32_768] + [16_384] * 6
    stats = eval_trace.parse_records(events)["summary"]
    assert stats["last_reply"] == "reasoning_limit" and stats["turns"] == 8
    assert stats["ases"]["unusable_tail"] == ["reasoning_limit"] * 8
    assert "private-reasoning-marker" not in str(events) + str(requests)
    assert events[-1]["usage"]["output_tokens"] == 131_072


@pytest.mark.parametrize("status", [400, 422])
def test_extended_output_refusal_returns_to_normal_allowance(mock_attempt, monkeypatch, status):
    _lock_window(monkeypatch, 200_000)
    reply = _reasoning_limit()
    del reply["choices"][0]["message"]["reasoning_content"]
    requests, events, _ = mock_attempt([
        reply, (status, {"error": {"message": "max_tokens is too high"}}), _edit(), _suite(), _done(),
    ])
    assert [req["max_tokens"] for req in requests] == [16_384, 32_768, 16_384, 16_384, 16_384]
    assert events[-1]["ases"]["calls"]["main"] == 5 and not events[-1]["is_error"]


def test_streamed_reasoning_limit_excludes_partial_tool_calls(monkeypatch):
    client = eval_tools.EvalToolClient(exchange=eval_tools.ToolExchange("run"), context_window=200_000, model="m",
                                       port=1, timeout_s=5)
    for partial in (True, False):
        delta = {"reasoning_content": "private-reasoning-marker"}
        if partial:
            delta["tool_calls"] = [{"index": 0, "function": {"name": "Edit", "arguments": '{"file":'}}]
        payload = ("data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": "length"}]})
                   + "\n\ndata: [DONE]\n\n").encode()
        monkeypatch.setattr(client, "request", lambda *a, **kw: payload)
        result = client.chat([], run_id="run", window=200_000)
        assert ("reasoning only" in result.text) is not partial
        assert ("Use smaller tool arguments" in result.text) is partial
        assert "private-reasoning-marker" not in result.text and not client.exchange.call


def test_length_stop_reports_only_observed_tool_calls(mock_attempt, tmp_path):
    call = _reply(_call("Write", {"file": "never.py", "content": "bad"}), finish="length")
    requests, events, stderr = mock_attempt([_reply(text="text", finish="length")] * 7 + [call], status=1)
    assert "Use smaller tool arguments" not in str(requests)
    assert "invalid invalid" not in stderr and "invalid " in stderr
    assert not (tmp_path / "never.py").exists()
    trace = eval_trace.parse_records(events)["summary"]
    assert trace["last_reply"] == "tool_limit"
    assert trace["ases"]["unusable_tail"] == ["output_limit"] * 7 + ["tool_limit"]


def _opening_checkout(tmp_path, monkeypatch, *, n=5, **settings):
    _lock_window(monkeypatch, 200_000, opencode="scout", **settings)
    monkeypatch.setattr(eval_bundle, "extract_opencode", lambda state: state / "opencode")

    def scout(self, *args, **kw):
        self.status = "succeeded"
        return "Investigate part0.py"

    monkeypatch.setattr(eval_opencode.OpenCodeRun, "run", scout)
    for i in range(n):
        (tmp_path / f"part{i}.py").write_text(f"value{i} = {i}\n")
    build = cli_solve.index_cache.load_or_build

    def partition(*args, **kw):
        idx = build(*args, **kw)
        idx.regions = [Region(f"r{i}", [f"part{i}.py"], 10) for i in range(n)]
        return idx

    monkeypatch.setattr(cli_solve.index_cache, "load_or_build", partition)


def test_opening_is_parallel_metered_ordered_and_before_main(mock_attempt, tmp_path, monkeypatch):
    _opening_checkout(tmp_path, monkeypatch)
    barrier = Barrier(5, timeout=6)

    def expert(body):
        assert not body.get("tools")
        text = _user(body)
        assert "Fix value.py" in text and "Investigate part0.py" in text
        i, = re.findall(r"### part(\d).py", text)
        barrier.wait()
        claim = {"id": "f1", "text": f"local finding {i}", "basis": "read", "confidence": "high",
                 "addresses": [f"part{i}.py:L1-1"]}
        return _reply(text=json.dumps({"kind": "finding", "claims": [claim], "requests": ["value.py"]}))

    requests, events, _ = mock_attempt([expert] * 5 + [_edit(), _suite(), _done()])
    assert len(requests) == 8 and all("tools" in r for r in requests[5:])
    assert all(estimate_prompt(r) + r["max_tokens"] <= 200_000 for r in requests)
    assert re.findall(r"local finding (\d)", _user(requests[5])) == list("01234")
    assert "value0 = 0" not in _user(requests[5])
    trace = eval_trace.parse_records(events)["summary"]
    assert trace["turns"] == 3 and trace["abilities"]["experts"] == 5
    assert trace["abilities"]["board"] == 1 and "board" not in trace["tools"]
    assert "ask_region" not in trace["tools"]
    assert trace["total_input_tokens"] == 800 and trace["output_tokens"] == 80
    stats = trace["ases"]
    assert stats["opening_regions"] == stats["opening_replies"] == stats["opening_evidence"] == 5
    assert stats["opening_peak"] == stats["opening_calls"] == stats["board_claims"] == 5
    assert stats["opening_tokens"] == 550 and stats["calls"] == {"main": 3, "expert": 5, "consult": 0}
    assert (tmp_path / "value.py").read_text() == "value = 2\n"


def test_opening_survives_compaction_and_recovery_is_separate(mock_attempt, tmp_path, monkeypatch):
    _opening_checkout(tmp_path, monkeypatch, n=2)

    def expert(body):
        i, = re.findall(r"### part(\d).py", _user(body))
        claim = {"id": "a", "text": f"lead from part{i}", "basis": "read", "confidence": "high",
                 "addresses": [f"part{i}.py:L1-1"]}
        return _reply(text=json.dumps({"kind": "finding", "claims": [claim], "requests": []}))

    requests, events, _ = mock_attempt([
        expert, expert, _function("Read", file="part0.py"), _function("Read", file="part1.py"),
        _reasoning_limit(), _reasoning_limit(32_768), _reply(text='{"kind":"finding","claims":[],"requests":[]}'),
        _function("Edit", file="part0.py", old="value0 = 0", new="value0 = 7"), _suite(), _done(),
    ])
    assert requests[5]["max_tokens"] == 32_768 and "[ASES automatic recovery]" in _user(requests[6])
    for i in (2, 5, 7):
        assert "lead from part0" in _user(requests[i]) and "lead from part1" in _user(requests[i])
    assert "Stale: 1" in _user(requests[8]) and "lead from part0" not in _user(requests[8])
    stats = events[-1]["ases"]
    assert stats["opening_calls"] == 2 and stats["opening_tokens"] == 220
    assert stats["calls"]["expert"] == 3 and stats["recovery_expert"] == 1
    assert stats["calls"]["main"] == events[-1]["num_turns"] == 7


def test_opening_failures_and_unseen_claims_are_not_evidence(mock_attempt, tmp_path, monkeypatch):
    _opening_checkout(tmp_path, monkeypatch)
    claim = {"id": "f1", "text": "unseen marker", "basis": "read", "confidence": "high",
             "addresses": ["value.py:L1-1"]}
    valid = json.dumps({"kind": "finding", "claims": [claim], "requests": []})
    requests, events, _ = mock_attempt([
        _reply(text=valid), _reply(text="bad response"), _reply(text=valid, finish="length"),
        (403, {"error": "upstream marker"}), _reasoning_limit(), _edit(), _suite(), _done(),
    ])
    stats = events[-1]["ases"]
    assert stats["opening_regions"] == 5 and stats["opening_replies"] == 1
    assert stats["opening_evidence"] == stats["board_claims"] == 0
    assert "output_cutoffs" not in stats
    assert not any(marker in _user(requests[5]) for marker in ("unseen marker", "bad response", "upstream marker"))
    assert requests[5]["max_tokens"] == 16_384


@pytest.mark.parametrize("options", [{"abilities": abilities.without("experts")}, {"time_limit_s": 300}, {"n": 1}])
def test_skip_opening_for_disabled_experts_quick_or_one_region(mock_attempt, tmp_path, monkeypatch, options):
    _opening_checkout(tmp_path, monkeypatch, **options)
    requests, events, _ = mock_attempt([_edit(), _suite(), _done()])
    assert len(requests) == 3 and "opening_regions" not in events[-1]["ases"]


def test_opening_caps_and_prioritizes_paths_without_using_last_main_calls(mock_attempt, tmp_path, monkeypatch):
    regions = [Region(f"r{i}", [f"p/file{i}.py"], 10) for i in range(8)]
    assert [r.id for r in select_regions(regions, "inspect p/file7.py:L5", 50)] == ["r7", "r0", "r1", "r2", "r3"]
    _opening_checkout(tmp_path, monkeypatch, n=8, abilities=abilities.without("board"))
    monkeypatch.setattr(eval_agent, "MAX_CALLS", 5)
    experts = [_reply(text='{"answer":"v1 expert lead","evidence":[]}')] * 2
    requests, events, _ = mock_attempt([*experts, _edit(), _suite(), _done()])
    assert "v1 expert lead" in _user(requests[2]) and "# BOARD" not in _user(requests[2])
    assert events[-1]["ases"]["opening_regions"] == 2 and events[-1]["num_turns"] == 3
    assert "opening_evidence" not in events[-1]["ases"]
