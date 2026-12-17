import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from ases import cli_solve, eval_opencode, tokens
from ases.agents.local import AgentResult
from ases.agents.opencode import config_json
from ases.bench.schema import Task
from ases.core.techniques import Techniques
from ases.eval_stream import EvalStream
from ases.eval_tools import ToolExchange
from ases.gateway.chat import completion_from_sse, response_usage
from ases.ledger import Ledger
from ases.models import ModelProfile
from ases.privacy import SecretRedactor


@pytest.mark.parametrize("mode,cap", [("scout", 200_000), ("native", 200_000), ("native", 1_000_000)])
def test_opencode_uses_the_arm_window_and_only_scout_hands_off(tmp_path, monkeypatch, capsys, mode, cap):
    source = tmp_path / "src"
    source.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    agent = state / "opencode"
    agent.touch()
    log = state / "agent.log"
    log.write_text("\n".join(json.dumps(event) for event in [
        {"type": "tool_use", "part": {"tool": "read", "callID": "call-1", "state":
            {"status": "completed", "input": {"filePath": "value.py"}, "output": "value = 1"}}},
        {"type": "step_finish", "part": {"reason": "tool-calls"}},
        {"type": "step_finish", "part": {"reason": "stop"}}]))
    answer = "Check value.py " + "f" * 8_000
    runner = Mock()
    runner.return_value.run.return_value = AgentResult(answer, 0, 1.0, log, False)
    monkeypatch.setattr(eval_opencode, "LocalOpenCodeRunner", runner)
    gateway = Mock(return_value=nullcontext(Mock(server_port=8008)))
    monkeypatch.setattr(cli_solve, "make_server", gateway)
    read_index = Mock()
    monkeypatch.setattr(cli_solve.index_cache, "load_or_build", read_index)
    orchestrate = Mock(return_value=cli_solve.orchestrator.SolveOutcome("ASES finished"))
    monkeypatch.setattr(cli_solve.orchestrator, "solve", orchestrate)
    task = Task("fixture", "U1", 0, 0, "Fix value.py")
    stream = EvalStream(ToolExchange("C-case-r0"))
    kernel = eval_opencode.OpenCodeRun(agent, mode, stream)
    profile = ModelProfile("eval", "http://fixture.invalid/v1", "test", cap, max_output=8_192)
    result = cli_solve.solve_workspace(task, source, state, window=cap - 20_000, techniques=Techniques(),
                                       max_calls=10, profile=profile, key=None, redact=SecretRedactor(None),
                                       ledger=Ledger(state / "ledger.jsonl"), run_id="C-case-r0", emit=Mock(),
                                       opencode=kernel)
    assert (kernel.steps, kernel.status) == (2, "succeeded")
    assert runner.call_args.args == (str(agent),)
    assert runner.call_args.kwargs["runs_dir"] != agent and runner.call_args.kwargs["port"] == 8008
    path, prompt, cfg = runner.return_value.run.call_args.args
    assert runner.return_value.run.call_args.kwargs["run_id"] == "C-case-r0.opencode"
    assert path == source and prompt == task.prompt == "Fix value.py" and cfg.window == cap
    assert cfg.max_output == 8_192
    permissions = json.loads(config_json(cfg, "http://fixture.invalid", "test"))["permission"]
    events = [json.loads(row) for row in capsys.readouterr().out.splitlines()]
    assert events[0]["message"]["content"][0]["name"] == "opencode_read"
    assert events[0]["message"]["content"][0]["id"] == events[1]["message"]["content"][0]["tool_use_id"] == "call-1"
    if mode == "scout":
        assert stream.turns == 0 and len(events) == 3
        assert permissions["*"] == permissions["edit"] == permissions["write"] == permissions["bash"] == "deny"
        assert permissions["read"] == "allow"
        assert cfg.timeout_s == 300 and cfg.system_append
        assert result.answer_text == "ASES finished"
        forwarded = orchestrate.call_args.args[0].prompt
        assert forwarded.startswith(task.prompt) and "Check value.py" in forwarded
        assert tokens.estimate(forwarded.split("verify before use)\n")[1]) <= 2_000
    else:
        assert stream.turns == 2 and len(events) == 2
        assert permissions["*"] == "allow" and cfg.system_append is None
        assert result.answer_text == answer
        read_index.assert_not_called()
        orchestrate.assert_not_called()


@pytest.mark.parametrize("exit_code,timeout", [(0, True), (1, False), (0, False)])
def test_opencode_errors_do_not_fall_back_to_another_kernel(tmp_path, monkeypatch, exit_code, timeout):
    log = tmp_path / "empty.log"
    log.touch()
    runner = Mock()
    runner.return_value.run.return_value = AgentResult("no steps", exit_code, 1, log, timeout)
    monkeypatch.setattr(eval_opencode, "LocalOpenCodeRunner", runner)
    kernel = eval_opencode.OpenCodeRun(Path("opencode"), "scout", None)
    with pytest.raises(RuntimeError, match="OpenCode scout"):
        kernel.run("Fix value.py", tmp_path, tmp_path, port=80, profile=ModelProfile("test", "http://fixture.invalid",
                   "model", 200_000), run_id="C-test-r0", redact=SecretRedactor(None))
    assert kernel.status == "failed"


def test_json_completion_is_streamed_only_when_asked_and_retains_metering():
    usage = {"prompt_tokens": 10, "completion_tokens": 7}
    fn = {"name": "read", "arguments": '{"filePath":"f.py"}'}
    message = {"role": "assistant", "content": None, "tool_calls": [{"id": "call-1", "type": "function", "function": fn}]}
    body = json.dumps({"choices": [{"message": message, "finish_reason": "tool_calls"}], "usage": usage}).encode()
    response = (200, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))], body)
    transport = Mock(return_value=response)
    forward = eval_opencode.streaming_adapter(transport)
    assert forward("POST", "/", b"{}", {}) == response
    status, fields, content = forward("POST", "/", b'{"stream":true}', {})
    assert status == 200 and dict(fields) == {"Content-Type": "text/event-stream"}
    assert content.endswith(b"data: [DONE]\n\n") and response_usage(content) == usage
    choice = completion_from_sse(content, usage)["choices"][0]
    assert choice["message"] == message and choice["finish_reason"] == "tool_calls"
    transport.return_value = status, fields, content
    assert forward("POST", "/", b'{"stream":true}', {}) == transport.return_value


@pytest.mark.parametrize("mode,phase,rounds,elapsed,reason", [
    ("scout", "running", 4, 149, None), ("scout", "running", 5, 80, "rounds"),
    ("scout", "running", 1, 150, "time"), ("scout", "succeeded", 8, 360, None),
    ("native", "running", 20, 900, None),
])
def test_only_active_scout_stops_searching(monkeypatch, mode, phase, rounds, elapsed, reason):
    kernel = eval_opencode.OpenCodeRun(Path("opencode"), mode, None)
    kernel.status, kernel.started = phase, 10
    monkeypatch.setattr(eval_opencode.time, "monotonic", lambda: 10 + elapsed)
    upstream = Mock(return_value=(200, [], b""))
    forward = eval_opencode.streaming_adapter(upstream, opencode=kernel)
    messages = [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]} for _ in range(rounds)]
    data = {"messages": messages, "tools": [{"type": "function"}], "tool_choice": "auto",
            "parallel_tool_calls": True, "model": "fixture", "stream": True}
    body = json.dumps(data).encode()
    forward("POST", "/", b'{"messages":[]}', {})
    assert kernel.handoff is None  # Title generation doesn't count.
    forward("POST", "/", body, {"content-length": str(len(body))})
    _, _, sent, headers = upstream.call_args.args
    assert kernel.handoff == reason
    if reason:
        request = json.loads(sent)
        assert request.keys() == {"messages", "stream", "model"}
        assert request["messages"][:-1] == messages
        assert request["messages"][-1]["role"] == "user"
        assert headers == {"Content-Length": str(len(sent))}
        kernel.status = "succeeded"
        forward("POST", "/", body, {})
        assert upstream.call_args.args[2] == body  # The main agent still has all its tools.
    else:
        assert sent == body
