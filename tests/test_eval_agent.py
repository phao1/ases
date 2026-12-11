import io
import json
import signal
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from ases import cli, cli_solve, eval_agent, eval_tools, eval_transport
from ases.gateway.client import FakeClient


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch):
    for name in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENAI_BASE_URL", "OPENAI_API_KEY",
                 "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL", "ASES_MODEL", "ASES_UPSTREAM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def test_opencode_run_applies_edits_without_external_workers(tmp_path, monkeypatch, capsys):
    source = tmp_path / "value.js"
    source.write_text("export const value = 1;\n", encoding="utf-8")
    settings = tmp_path / "provider.json"
    settings.write_text(json.dumps({"provider": {"myai": {"options": {"baseURL": "http://fixture.invalid/v1",
                        "apiKey": "test-credential"}, "models": {"selected": {"id": "upstream-model",
                        "limit": {"context": 12_000}}}}}}), encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", str(settings))
    monkeypatch.setattr("sys.stdin", io.StringIO("Update the value to 2."))
    monkeypatch.chdir(tmp_path)

    actions = [("read_file", {"file": settings.name}), ("replace", {"file": source.name, "old": "= 1", "new": "= 2"}),
               ("done", {"summary": "Updated value.js"})]
    fake = FakeClient([json.dumps({"action": action, "args": args}) for action, args in actions])
    gateway = Mock(return_value=nullcontext(Mock(server_port=1)))
    monkeypatch.setattr(cli_solve, "make_server", gateway)
    client = Mock(return_value=fake)
    monkeypatch.setattr(cli_solve, "ProxyClient", client)

    assert eval_agent.main(["run", "--pure", "--format", "json", "-m", "myai/selected"]) == 0
    stdout, stderr = capsys.readouterr()
    events = [json.loads(line) for line in stdout.splitlines()]
    assert [e["type"] for e in events] == ["step_start", "text", "step_finish"]
    assert events[1]["part"]["text"] == "Updated value.js" and events[-1]["part"]["reason"] == "stop"
    assert len({e["part"]["messageID"] for e in events}) == 1
    assert source.read_text() == "export const value = 2;\n"
    assert set(tmp_path.iterdir()) == {source, settings}
    assert "replace" in stderr and "test-credential" not in stdout + stderr + json.dumps(fake.calls)
    assert all(c["window"] == 12_000 for c in fake.calls)
    assert "Update the value to 2." in json.dumps(fake.calls[0]["messages"])
    assert "ask_region" in fake.calls[0]["messages"][0]["content"]
    assert "- delegate" not in fake.calls[0]["messages"][0]["content"]
    assert client.call_args.kwargs["model"] == "upstream-model"
    assert gateway.call_args.kwargs["profile"].base_url == "http://fixture.invalid/v1"
    assert gateway.call_args.args[1] == "test-credential"


def test_inline_provider_and_env_only_routes(monkeypatch):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"model": "myai/team/model", "provider": {
        "myai": {"options": {"baseURL": "http://proxy.invalid/prefix/v1", "apiKey": "{env:RUNNER_TEST_KEY}"}}}}))
    monkeypatch.setenv("RUNNER_TEST_KEY", "test-only")
    profile, key, anthropic = eval_agent._model(None)
    assert (profile.base_url, profile.model, key, anthropic) == ("http://proxy.invalid/prefix/v1", "myai/team/model", "test-only", False)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://attempt.invalid/route/v1")
    profile, key, anthropic = eval_agent._model(None)
    assert (profile.base_url, profile.model, key, anthropic) == ("http://attempt.invalid/route/v1", "myai/team/model", None, False)
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "not valid JSON")
    monkeypatch.setenv("ANTHROPIC_MODEL", "myai/default")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://messages.invalid/prefix")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "messages-test")
    assert eval_agent._model("myai/cli")[0].model == "myai/cli"
    monkeypatch.delenv("OPENAI_BASE_URL")
    profile, key, anthropic = eval_agent._model(None)
    assert (profile.base_url, profile.model, key, anthropic) == ("http://messages.invalid/prefix", "myai/default", "messages-test", True)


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
        else:
            message = {"role": "assistant", "content": '{"action":"done","args":{"summary":"Updated value.py"}}'}
        return json.dumps({"choices": [{"message": message}]}).encode()

    monkeypatch.setattr(cli_solve, "make_server", server)
    monkeypatch.setattr(eval_tools.EvalToolClient, "request", request)
    assert eval_agent.main(["run", "--model", "myai/team/model", prompt]) == int(failure)
    stdout, stderr = capsys.readouterr()
    events = [json.loads(line) for line in stdout.splitlines()]
    assert prompt in requests[0]["messages"][1]["content"]
    assert all(r["model"] == "myai/team/model" and "tools" in r for r in requests)
    assert set(t["function"]["name"] for t in requests[0]["tools"]) == {"Read", "Edit", "Write", "LS", "Grep"}
    assert source.read_text() == "value = 2\n" and set(tmp_path.iterdir()) == {source}
    assert all(e["session_id"] == events[0]["session_id"] for e in events)
    assert [e["type"] for e in events] == (["system", "assistant", "user"] + ([] if failure else ["assistant"]) + ["result"])
    assert events[0]["cwd"] == str(tmp_path)
    use = events[1]["message"]["content"][0]
    observed = events[2]["message"]["content"][0]
    assert use["name"] == "Edit" and use["input"]["file"] == "value.py"
    assert use["id"] == observed["tool_use_id"] == requests[1]["messages"][-1]["tool_call_id"] == "call-1"
    assert observed["content"].startswith("replace applied") and requests[1]["messages"][-1]["content"] == observed["content"]
    last = events[-1]
    turns = 1 if failure else 2
    assert last["num_turns"] == turns and last["is_error"] is failure
    assert last["usage"] == {"input_tokens": 10 * turns, "output_tokens": 4 * turns,
                             "cache_read_input_tokens": 3 * turns, "cache_creation_input_tokens": 0}
    assert last["duration_api_ms"] == 250 * turns and "fixture-only" not in stdout + stderr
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


def test_sigterm_finishes_the_stream_and_restores_the_handler(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://example.invalid/v1")
    monkeypatch.setattr(eval_agent, "solve_workspace", lambda *args, **kwargs: signal.raise_signal(signal.SIGTERM))
    previous = signal.getsignal(signal.SIGTERM)
    assert eval_agent.main(["run", "--dir", str(tmp_path), "-m", "myai/test", "Task"]) == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) == previous
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["type"] == "result" and events[-1]["is_error"] and "SIGTERM" in events[-1]["result"]
