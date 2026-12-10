import io
import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from ases import cli, cli_solve, eval_agent
from ases.gateway.client import FakeClient


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch):
    for name in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENAI_BASE_URL", "OPENAI_API_KEY",
                 "ASES_MODEL", "ASES_UPSTREAM_BASE_URL"):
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
    monkeypatch.setenv("OPENAI_BASE_URL", "http://fallback.invalid/v1")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"model": "myai/team/model", "provider": {
        "myai": {"options": {"baseURL": "http://proxy.invalid/prefix/v1", "apiKey": "{env:RUNNER_TEST_KEY}"}}}}))
    monkeypatch.setenv("RUNNER_TEST_KEY", "test-only")
    profile, key = eval_agent._model(None)
    assert (profile.base_url, profile.model, key) == ("http://proxy.invalid/prefix/v1", "team/model", "test-only")
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT")
    profile, key = eval_agent._model("myai/example")
    assert (profile.base_url, profile.model, key) == ("http://fallback.invalid/v1", "example", None)


def test_missing_proxy_fails_before_solving(tmp_path, capsys):
    assert cli.main(["agent", "--dir", str(tmp_path), "--format", "json", "-m", "myai/m", "Fix it"]) == 1
    event = json.loads(capsys.readouterr().out)
    assert event["type"] == "error" and "OPENAI_BASE_URL" in event["error"]["data"]["message"]
    assert not list(tmp_path.iterdir())
