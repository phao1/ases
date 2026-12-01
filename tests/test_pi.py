import json

from ases.agents.pi import docker_cmd, models_json, scaled, settings_json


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
            "models": [{"id": "test-model", "contextWindow": 10_000, "maxTokens": 2000}],
        }},
    }
    assert json.loads(settings_json(cfg)) == {
        "compaction": {"enabled": True, "reserveTokens": 2500, "keepRecentTokens": 2000},
    }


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
