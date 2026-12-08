import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from ases import cli, config, platform
from ases.models import ModelProfile, builtin_profile, load_profiles, select_profile

_BASE_URL = "https://models.fixture.internal/gateway/v1"


def _file(path, name, *, overrides=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    values = {"base_url": _BASE_URL, "model": "team/chat:v1", "context_window": 1_000_000, **(overrides or {})}
    path.write_text(json.dumps({"default": name, "profiles": {name: values}}), encoding="utf-8", newline="\n")
    return path


def test_model_profile_selection_precedence(tmp_path, monkeypatch):
    repo, home = tmp_path / "repo", tmp_path / "home"
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in ("ASES_MODELS_FILE", "ASES_MODEL_PROFILE", "ASES_MODEL", "ASES_UPSTREAM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)

    assert select_profile().builtin
    user = _file(home / ".config/ases/models.json", "user-model")
    assert select_profile().name == "user-model"
    local = _file(repo / "models.local.json", "local-model")
    assert select_profile().name == "local-model"
    monkeypatch.setenv("ASES_MODELS_FILE", str(user))
    assert select_profile().name == "user-model"
    assert select_profile(local).name == "local-model"
    monkeypatch.setenv("ASES_MODEL_PROFILE", "deepseek-flash")
    assert select_profile(local).builtin
    assert select_profile(local, "local-model").name == "local-model"
    with pytest.raises(ValueError, match="Unknown model profile"):
        select_profile(local, "unconfigured")


def test_models_validate_and_read_private_references(tmp_path, monkeypatch):
    path = _file(tmp_path / "endpoints.json", "internal", overrides={
        "api_key_file": "probe.key", "ca_file": "fixture.pem",
        "extra_headers": {"X-Test": "env:ASES_MODEL_TEST_HEADER"},
    })
    key = "fixture-model-credential"
    (tmp_path / "probe.key").write_text(key + "\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("ASES_MODEL_TEST_HEADER", "fixture-header")
    profile = select_profile(path)
    assert profile.read_key() == key
    assert profile.headers() == {"X-Test": "fixture-header"}
    assert set(profile.private_paths()) == {path, tmp_path / "probe.key", tmp_path / "fixture.pem"}
    assert profile.model == "team/chat:v1"
    assert not profile.has_price and not profile.peak_pricing
    assert profile.max_retries == 4 and profile.max_concurrency == profile.min_output == 0
    assert profile.timeout_s == 600 and profile.verify_tls
    assert key not in repr(profile) and _BASE_URL not in repr(profile)
    with pytest.raises(FrozenInstanceError):
        profile.model = "other"


@pytest.mark.parametrize(("field", "value"), [
    ("api_key", "fixture-private-value"),
    ("base_url", "https://user:fixture-private-value@models.fixture.internal/v1"),
    ("base_url", "ftp://fixture-private-value/v1"),
    ("base_url", "https://models.fixture.internal:fixture-private-value/v1"),
    ("base_url", "https://models.fixture.internal/v1?fixture-private-value"),
    ("context_window", True),
    ("max_output", -1),
    ("min_output", -1),
    ("price_input", float("inf")),
    ("api_key_env", "fixture-private-value"),
    ("extra_body", ["fixture-private-value"]),
    ("extra_headers", {"X-Test": "env:fixture-private-value"}),
    ("drop_params", "fixture-private-value"),
    ("token_param", "fixture-private-value"),
    ("verify_tls", 1),
    ("timeout_s", 0),
    ("max_retries", -1),
    ("max_concurrency", -1),
])
def test_bad_profile_errors_include_field_and_omit_value(tmp_path, field, value):
    path = _file(tmp_path / "profiles.json", "test-profile", overrides={field: value})
    with pytest.raises(ValueError) as exc:
        load_profiles(path)
    assert "test-profile" in str(exc.value) and field in str(exc.value)
    assert "fixture-private-value" not in str(exc.value)


def test_legacy_environment_and_prices(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("ASES_MODELS_FILE", raising=False)
    monkeypatch.delenv("ASES_MODEL_PROFILE", raising=False)
    monkeypatch.delenv("ASES_UPSTREAM_BASE_URL", raising=False)
    monkeypatch.setenv("ASES_UPSTREAM_HOST", "legacy.fixture.internal")
    monkeypatch.setenv("ASES_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-builtin-key")
    built = select_profile()
    assert built.model == "deepseek-v4-pro" and built.base_url == "https://legacy.fixture.internal/v1"
    assert built.max_retries == 0 and built.peak_pricing and built.read_key() == "fixture-builtin-key"
    assert built.cost_usd(1_000_000, 1_000_000, 1_000_000, peak=True) == config.cost_usd(
        "deepseek-v4-pro", 1_000_000, 1_000_000, 1_000_000, peak=True)
    monkeypatch.setenv("ASES_UPSTREAM_BASE_URL", _BASE_URL)
    assert builtin_profile().base_url == _BASE_URL
    monkeypatch.setenv("ASES_ALT_FIXTURE_KEY", "alternate-fixture-key")
    override = select_profile(base_url="http://127.0.0.1:1/v1", api_key_env="ASES_ALT_FIXTURE_KEY")
    assert override.read_key() == "alternate-fixture-key" and override.base_url == "http://127.0.0.1:1/v1"
    custom = ModelProfile("internal", _BASE_URL, "deepseek-v4-pro", 8000, price_input=1)
    assert custom.cost_usd(0, 1_000_000, 0, peak=True) == 1
    assert config.cost_usd("other/v1:model", 1_000_000, 1_000_000, 1_000_000, peak=True) == 0
    monkeypatch.setenv("ASES_MODEL", "unpriced-model")
    assert not select_profile().has_price and not select_profile().peak_pricing


def test_models_init_list_and_force(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setenv("ASES_FIXTURE_KEY", "fixture-list-unused-key")
    init = ["models", "init", "--name", "tested", "--base-url", _BASE_URL, "--model", "org/model:latest",
            "--window", "500000", "--api-key-env", "ASES_FIXTURE_KEY"]
    assert cli.main(init) == 0
    path = tmp_path / "models.local.json"
    if not platform.WINDOWS:
        assert path.stat().st_mode & 0o777 == 0o600
    assert select_profile(path).model == "org/model:latest"
    original = path.read_bytes()
    with pytest.raises(SystemExit, match="2"):
        cli.main(init)
    assert path.read_bytes() == original
    assert "force" in capsys.readouterr().err
    assert cli.main([*init, "--force", "--window", "1000000"]) == 0
    assert cli.main(["models", "--models-file", str(path), "list"]) == 0
    output = capsys.readouterr().out
    assert "tested\ttested\torg/model:latest\t1000000\tfree\tkey=yes" in output
    assert "deepseek-flash" in output
    assert _BASE_URL not in output and "fixture-list-unused-key" not in output


def test_models_init_prompts_for_keyless_profile(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    answers = iter(("keyless", _BASE_URL, "qa-only", "1000000", ""))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert cli.main(["models", "init"]) == 0
    path = tmp_path / "models.local.json"
    assert not select_profile(path).needs_key
    assert cli.main(["models", "list", "--models-file", str(path)]) == 0
    assert "keyless\tkeyless\tqa-only\t1000000\tfree\tkey=no" in capsys.readouterr().out


def test_files_saved_with_a_byte_order_mark_by_windows_editors(tmp_path):
    key = tmp_path / "key.txt"
    key.write_text("placeholder\n", encoding="utf-8-sig")
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"profiles": {"work": {
        "base_url": "http://127.0.0.1:1/v1", "model": "test", "context_window": 20_000, "free": True,
        "api_key_file": str(key)}}}), encoding="utf-8-sig")
    assert load_profiles(path)["work"].read_key() == "placeholder"
