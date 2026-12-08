import json

import pytest

from ases import platform
from ases.agents.pi import LocalPiRunner, docker_cmd, models_json, scaled, settings_json


def test_scaled_window_defaults_and_overrides():
    small = scaled(10_000)
    assert (small.window, small.reserve_tokens, small.keep_recent_tokens) == (10_000, 2500, 2000)
    assert (small.guard_max_calls, small.guard_result_chars, small.max_output) == (1, 6000, 2000)
    big = scaled(50_000, guard_max_calls=2, timeout_s=30)
    assert (big.window, big.reserve_tokens, big.keep_recent_tokens) == (50_000, 12_500, 10_000)
    assert (big.guard_max_calls, big.guard_result_chars, big.max_output) == (2, 30_000, 4096)
    assert big.timeout_s == 30
    assert scaled(50_000, max_output=1000).max_output == 1000


def test_models_and_settings_json():
    cfg = scaled(10_000)
    base_url = "http://127.0.0.1:1234/r/small/w/10000/v1"
    models = json.loads(models_json(cfg, base_url, "test-model"))
    assert models == {
        "providers": {"sca": {
            "baseUrl": base_url,
            "api": "openai-completions",
            "apiKey": "$SCA_MODEL_KEY",
            "models": [{"id": "test-model", "contextWindow": 10_000, "maxTokens": 2000, "reasoning": False}],
        }},
    }
    assert "reasoning" not in json.loads(models_json(cfg, base_url, "deepseek-flash"))["providers"]["sca"]["models"][0]
    assert json.loads(settings_json(cfg)) == {
        "compaction": {"enabled": True, "reserveTokens": 2500, "keepRecentTokens": 2000},
    }


@pytest.mark.skipif(platform.WINDOWS, reason="The Pi Docker launcher maps POSIX uid/gid into a Linux container")
def test_docker_command(tmp_path):
    system_prompt = "Use 'only' these tools.\nKeep $variables literal."
    cfg = scaled(10_000, tools="read,grep,find,ls", system_append=system_prompt)
    base_url = "http://127.0.0.1:1234/r/small/w/10000/v1"
    command = docker_cmd(
        cfg, workdir=tmp_path / "work", home=tmp_path / "home", run_id="small",
        prompt_env_name="TEST_PROMPT", base_url=base_url, model="test-model", image="test-image",
    )

    assert command[:5] == ["docker", "run", "-d", "--network", "host"]
    assert "ases.run_id=small" in command
    assert f"ases.base_url={base_url}" in command
    assert f"{tmp_path / 'work'}:/work" in command
    assert f"{tmp_path / 'home'}:/agent" in command
    assert command[command.index("--entrypoint"):command.index("-c")] == [
        "--entrypoint", "sh", "test-image",
    ]
    shell = command.index("-c")
    assert command[shell + 1] == 'printf "%s" "${TEST_PROMPT}" | pi "$@"'
    assert command[shell + 2:] == [
        "sh", "--print", "--mode", "json", "--offline", "--no-approve", "--no-skills",
        "--no-prompt-templates", "--no-themes", "--no-mcp", "--no-context-files",
        "--no-extensions", "-e", "/agent/window-guard.ts",
        "--provider", "sca", "--model", "test-model", "--tools", cfg.tools,
        "--append-system-prompt", system_prompt,
    ]
    env = {command[index + 1] for index, arg in enumerate(command[:shell]) if arg == "-e"}
    assert env == {
        "TEST_PROMPT", "HOME=/agent", "PI_CODING_AGENT_DIR=/agent/pi", "PI_OFFLINE=1",
        "PI_TELEMETRY=0", "SCA_MODEL_KEY=dummy", "PI_GUARD_MAX_CALLS=1",
        "PI_GUARD_RESULT_CHARS=6000",
    }


def test_local_pi_uses_shared_home_args_and_environment(tmp_path, monkeypatch, fake_pi):
    key = "pi-test-placeholder"
    monkeypatch.setenv("ASES_TEST_KEY", key)
    monkeypatch.setenv("SCA_MODEL_KEY", key)
    node = fake_pi("print('custom node')\n", name="custom-node")
    fake_pi('''
        import json
        import os
        import subprocess
        import sys
        from pathlib import Path

        assert "ASES_TEST_KEY" not in os.environ
        assert os.environ["SCA_MODEL_KEY"] == "dummy"
        assert os.environ["PI_OFFLINE"] == "1"
        assert os.environ["PI_TELEMETRY"] == "0"
        assert os.environ["PI_GUARD_MAX_CALLS"] == "4"
        assert os.environ["PI_GUARD_RESULT_CHARS"] == "12000"
        home = Path(os.environ["HOME"])
        assert Path(os.environ["PI_CODING_AGENT_DIR"]) == home / "pi"
        assert sys.argv[1:] == [
            "--print", "--mode", "json", "--offline", "--no-approve", "--no-skills",
            "--no-prompt-templates", "--no-themes", "--no-mcp", "--no-context-files",
            "--no-extensions", "-e", str(home / "window-guard.ts"), "--provider", "sca",
            "--model", "fixture-model", "--tools", "read", "--append-system-prompt", "Literal $text",
        ]
        if sys.platform == "win32":
            assert Path(os.environ["USERPROFILE"]) == home
            assert (Path(os.environ["PATH"].split(os.pathsep)[0]) / "custom-node.exe").is_file()
        else:
            assert subprocess.check_output(["node"], encoding="utf-8").strip() == "custom node"
        Path("received.txt").write_text(sys.stdin.read(), encoding="utf-8", newline="\\n")
        print(json.dumps({"type": "agent_end", "messages": [
            {"role": "assistant", "content": [{"type": "text", "text": "ok pi-test-placeholder"}]}
        ]}))
        print("pi-test-placeholder", file=sys.stderr)
    ''')
    cfg = scaled(20_000, tools="read", system_append="Literal $text")
    runner = LocalPiRunner("pi", str(node), port=4123, runs_dir=tmp_path / "runs",
                           model="fixture-model", api_key=key)
    prompt = "Fix $values verbatim.\n第二行"
    result = runner.run(tmp_path, prompt, cfg, run_id="turn.w1")
    assert (tmp_path / "received.txt").read_text(encoding="utf-8") == prompt
    assert (result.exit_code, result.timed_out, result.final_text) == (0, False, "ok [REDACTED]")
    home = result.log_path.parent / "home"
    assert (home / "pi" / "models.json").read_text(encoding="utf-8") == models_json(
        cfg, "http://127.0.0.1:4123/r/turn.w1/w/20000/v1", "fixture-model")
    expected_settings = json.loads(settings_json(cfg))
    if platform.WINDOWS:
        expected_settings["shellPath"] = str(node.with_name("bash.exe"))
    assert json.loads((home / "pi" / "settings.json").read_text(encoding="utf-8")) == expected_settings
    assert "PI_GUARD_MAX_CALLS" in (home / "window-guard.ts").read_text(encoding="utf-8")
    assert key not in result.log_path.read_text(encoding="utf-8")
    assert result.log_path.with_name("agent.stderr.log").read_text(encoding="utf-8") == "[REDACTED]\n"


def test_local_pi_timeout_kills_process_group(tmp_path, fake_pi):
    fake_pi('''
        import json
        import subprocess
        import sys
        import time

        sys.stdin.read()
        # This process inherits the captured pipes and keeps them open until killed.
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], stdout=sys.stdout)
        print(json.dumps({"type": "message_end", "message": {
            "role": "assistant", "content": "started pi-test-placeholder"
        }}), flush=True)
        time.sleep(10)
    ''')
    cfg = scaled(10_000, timeout_s=1)
    runner = LocalPiRunner("pi", port=4123, runs_dir=tmp_path / "runs", api_key="pi-test-placeholder")
    result = runner.run(tmp_path, "work", cfg, run_id="stalled")
    assert (result.exit_code, result.timed_out) == (platform.KILLED_EXIT_CODE, True)
    assert result.final_text == "started [REDACTED]"
    assert result.secs < 5
