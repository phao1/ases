import json
import threading
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from ases import cli, portal, portal_options
from ases.agents.isolation import Isolation
from ases.agents.kernels import KERNELS, KernelSelection
from ases.agents.pi import LocalPiRunner, PiRunner, scaled
from ases.bench import cli_run
from ases.bench.schema import Task, read_results, write_jsonl
from ases.compare import CompareRuntime
from ases.gateway.chat import estimate_prompt
from ases.gateway.client import ReplyTruncated
from ases.ledger import Ledger
from ases.models import ModelProfile, select_profile

from test_compare import repo
from test_portal_live import portal_config_root, serve_portal

_MODEL = "org/fixture-chat:1m"
_KEY = "fixture-endpoint-auth-private"
_HEADER = "fixture-endpoint-header-private"
_USAGE = {"prompt_tokens": 70, "completion_tokens": 8}


def _config(path, url, **overrides):
    data = {"base_url": url, "model": _MODEL, "context_window": 30_000, "free": True, "max_retries": 0, **overrides}
    path.write_text(json.dumps({"default": "work", "profiles": {"work": data, "other": data}}), encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def http_upstream(loopback_http):
    @contextmanager
    def start(respond):
        calls = []

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers, request))
                status, mime, response = respond(request)
                data = response if isinstance(response, bytes) else json.dumps(response).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with loopback_http(Endpoint) as port:
            yield f"http://127.0.0.1:{port}/internal/v1", calls

    return start


def _reply(content="OK", *, usage=_USAGE, finish_reason="stop", **fields):
    data = {"choices": [{"message": {"content": content, **fields}, "finish_reason": finish_reason}]}
    if usage is not None:
        data["usage"] = usage
    return 200, "application/json", data


@pytest.mark.parametrize("tool_works", [True, False])
def test_models_probes_streaming_tools_json_and_long_context(tmp_path, http_upstream, monkeypatch, capsys, tool_works):
    from ases.cli_models import _NEEDLE

    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("models test must run without prompts"))

    def respond(request):
        if request.get("stream"):
            assert request["stream_options"]["include_usage"] is True
            data = [{"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]}, {"usage": _USAGE}]
            return 200, "text/event-stream", b"".join(b"data: " + json.dumps(item).encode() + b"\n\n" for item in data)
        if request.get("tools"):
            assert len(request["tools"]) == 1
            if not tool_works:
                return 200, "application/json", {"choices": [], "usage": _USAGE}
            return _reply(None, finish_reason="tool_calls",
                          tool_calls=[{"function": {"name": "ases_probe", "arguments": "{}"}}])
        if "response_format" in request:
            if not tool_works:
                return 400, "application/json", {"error": "response_format unsupported"}
            return _reply("{}")
        if _NEEDLE in request["messages"][0]["content"]:
            return _reply(_NEEDLE, usage={"prompt_tokens": estimate_prompt(request), "completion_tokens": 5})
        return _reply(usage=None if not tool_works else _USAGE)

    with http_upstream(respond) as (url, calls):
        models = _config(tmp_path / "models.json", url, context_window=6000)
        status = cli.main(["models", "test", "work", "--models-file", str(models), "--full", "--json"])
        assert status == (0 if tool_works else 1)
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] is tool_works and report["name"] == "work"
        checks = {item["name"]: item for item in report["checks"]}
        assert checks["completion"]["status"] == checks["streaming"]["status"] == "pass"
        assert checks["tool_calling"]["status"] == ("pass" if tool_works else "fail")
        assert checks["usage"]["status"] == checks["json_mode"]["status"] == ("pass" if tool_works else "warning")
        for percent, target in ((50, 3000), (90, 5400)):
            check = checks[f"long_context_{percent}"]
            assert check["status"] == "pass" and check["tokens_sent"] == check["reported_prompt_tokens"] == target
        assert all(path == "/internal/v1/chat/completions" for path, _, _ in calls)
        assert all("Authorization" not in headers for _, headers, _ in calls)
        assert [estimate_prompt(item[2]) for item in calls[-2:]] == [3000, 5400]
        assert cli.main(["models", "test", "work", "--models-file", str(models)]) == status
        lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 5 and all(line[:1] in "✓✗!" for line in lines)
    assert "短回复" in lines[0] and "工具调用" in lines[3]
    assert not any(url in line for line in lines)


def test_models_test_fails_when_short_completion_has_no_answer(tmp_path, http_upstream, capsys):
    with http_upstream(lambda _: _reply(None, finish_reason="length")) as (url, _):
        models = _config(tmp_path / "models.json", url)
        assert cli.main(["models", "test", "work", "--models-file", str(models), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["checks"][0]["required"] and report["checks"][0]["status"] == "fail"


def test_portal_local_model_auth_can_be_configured_and_removed(tmp_path, http_upstream, serve_portal,
                                                       portal_config_root, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    startup = tmp_path / "startup.json"
    startup.write_text('{"profiles": {}}')

    def respond(request):
        if request.get("tools"):
            return _reply(None, finish_reason="tool_calls",
                          tool_calls=[{"function": {"name": "ases_probe", "arguments": "{}"}}])
        if request.get("stream"):
            chunk = {"choices": [{"delta": {"content": "OK"}}], "usage": _USAGE}
            return 200, "text/event-stream", b"data: " + json.dumps(chunk).encode() + b"\n\n"
        return _reply("{}" if request.get("response_format") else "OK")

    def models_list(address, profile):
        def get(method, path, body, headers):
            assert address == url and headers == {"Authorization": f"Bearer {_KEY}"}
            return 200, [], json.dumps({"data": [{"id": _MODEL}, {"id": _KEY}]}).encode()
        return get

    monkeypatch.setattr(portal_options, "_url_upstream", models_list)
    with http_upstream(respond) as (url, calls), serve_portal(models_file=startup) as request:
        status, missing = request("POST", "/api/models/test", {"name": "deepseek-flash"}, authorized=True)
        assert status == 200 and not missing["ok"] and not calls
        assert "DEEPSEEK_API_KEY" in missing["lines"][0]
        fields = {"name": "proxy", "base_url": url, "model": _MODEL, "context_window": 30_000}
        status, discovered = request("POST", "/api/models/discover", {"base_url": url, "api_key": _KEY}, authorized=True)
        assert status == 200 and discovered == {"models": [{"id": _MODEL, "context_window": None}]}
        status, selected = request("POST", "/api/models/configure", {**fields, "api_key": _KEY}, authorized=True)
        assert status == 200 and selected == {"model_profile": "proxy", "model_config": "local"}
        local_file = portal_config_root / "models.local.json"
        saved = local_file.read_text()
        assert _KEY not in saved and "api_key_file" in saved
        key_file = select_profile(local_file).api_key_file
        assert key_file is not None and key_file.is_file()
        status, loaded = request("GET", "/api/models/edit?" + urlencode(selected))
        assert status == 200 and loaded["has_key_file"] and _KEY not in json.dumps(loaded)

        test_data = {"name": "proxy", "model_config": "local"}
        status, check = request("POST", "/api/models/test", test_data, authorized=True)
        assert status == 200 and check["ok"] and _KEY not in json.dumps(check)
        assert len(calls) == 4 and all(headers["Authorization"] == f"Bearer {_KEY}" for _, headers, _ in calls)

        status, _ = request("POST", "/api/models/configure", {**fields, "api_key_env": ""}, authorized=True)
        assert status == 200 and not key_file.exists()
        assert not select_profile(local_file).needs_key
        status, check = request("POST", "/api/models/test", test_data, authorized=True)
        assert status == 200 and check["ok"] and len(calls) == 8
        assert all("Authorization" not in headers for _, headers, _ in calls[4:])


def test_run_free_profile_windows_index_manifest_resume_and_redaction(tmp_path, monkeypatch, http_upstream, capsys):
    task = Task("sample", "T2", 91, 8000, "What is the requested answer?", answer=7)
    tasks, exp = tmp_path / "tasks.jsonl", tmp_path / "exp"
    write_jsonl(tasks, [task])
    monkeypatch.setenv("ASES_TEST_ENDPOINT_KEY", _KEY)
    monkeypatch.setenv("ASES_TEST_ENDPOINT_HEADER", _HEADER)

    def respond(request):
        assert request["model"] == _MODEL and request["thinking"] == {"type": "disabled"}
        answer = {"action": "answer", "value": 7, "scratchpad": f"{url} {_KEY} {_HEADER}"}
        return _reply(json.dumps(answer), usage=None)

    with http_upstream(respond) as (url, calls):
        models = _config(tmp_path / "models.json", url, api_key_env="ASES_TEST_ENDPOINT_KEY",
                         extra_headers={"X-Fallback": "env:ASES_TEST_ENDPOINT_HEADER"})
        args = ["run", "--tasks", str(tasks), "--exp", str(exp), "--models-file", str(models),
                "--groups", "C1", "--small-window", "9000", "--big-window", "24000", "--budget", "0",
                "--index-profile", "knowledge", "--keep-workdirs"]
        assert cli.main(args) == 0
        assert cli.main(args) == 0
        assert len(calls) == 1 and calls[0][1]["Authorization"] == f"Bearer {_KEY}"
        assert calls[0][1]["X-Fallback"] == _HEADER
        [row] = read_results(exp / "results.jsonl")
        assert row.success and row.cost_usd == 0 and row.n_calls == 1 and row.meta["window"] == 9000
        assert row.meta["index_profile"] == "knowledge" and row.meta["estimated_usage_calls"] == 1
        manifest = json.loads((exp / "exp.json").read_text(encoding="utf-8"))
        assert (manifest["model"], manifest["model_profile"], manifest["context_window"]) == (_MODEL, "work", 30_000)
        assert (manifest["small_window"], manifest["big_window"], manifest["index_profile"]) == (9000, 24000, "knowledge")
        assert "calls used token estimates" in (exp / "report.md").read_text(encoding="utf-8")
        with pytest.raises(SystemExit, match="2"):
            cli.main([*args, "--model-profile", "other"])
        output = capsys.readouterr()
        assert "different model_profile" in output.err

        data = json.loads(models.read_text(encoding="utf-8"))
        data["profiles"]["work"]["model"] = "different/model"
        models.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        with pytest.raises(SystemExit, match="2"):
            cli.main(args)
        assert "different model" in capsys.readouterr().err
        assert len(calls) == 1

    contents = output.out + output.err
    for name in ("exp.json", "results.jsonl", "ledger.jsonl", "report.md", f"handoffs/{row.run_id}.jsonl"):
        contents += (exp / name).read_text(encoding="utf-8")
    assert all(secret not in contents for secret in (_KEY, _HEADER))


@pytest.mark.parametrize("budget", [0, 6])
def test_ablate_free_profile_keeps_budget_and_checks_resume(tmp_path, monkeypatch, http_upstream, local_workspace,
                                                           capsys, budget):
    tasks, exp = tmp_path / "tasks.jsonl", tmp_path / "exp"
    write_jsonl(tasks, [Task("sample", "T2", 91, 8000, "Read the answer.", answer=7)])
    monkeypatch.setitem(KERNELS, "pi", lambda: KernelSelection("pi", "1.5.2"))
    monkeypatch.setattr(cli_run, "resolve_isolation",
                        lambda mode: Isolation(bwrap="/test/bwrap") if mode == "bwrap" else Isolation())

    def respond(request):
        assert request["model"] == _MODEL
        return _reply('{"action":"answer","value":7}')

    with http_upstream(respond) as (url, calls):
        models = _config(tmp_path / "models.json", url)
        args = ["ablate", "--tasks", str(tasks), "--exp", str(exp), "--switches", "verify",
                "--models-file", str(models), "--model-profile", "work", "--budget", str(budget),
                "--small-window", "9000", "--big-window", "24000", "--kernel", "pi", "--isolation", "none"]
        assert cli.main(args) == 0
        for arm in ("full", "no-verify"):
            directory = exp / arm
            manifest = json.loads((directory / "exp.json").read_text(encoding="utf-8"))
            assert manifest["model"] == _MODEL and manifest["model_profile"] == "work"
            assert manifest["context_window"] == 30_000 and manifest["budget"] == budget
            assert (manifest["small_window"], manifest["big_window"]) == (9000, 24000)
            assert (manifest["kernel"], manifest["kernel_version"], manifest["isolation"]) == ("pi", "1.5.2", "none")
            [row] = read_results(directory / "results.jsonl")
            assert row.success and row.cost_usd == 0 and row.n_calls == 1 and row.meta["window"] == 9000
            assert row.meta["techniques"]["verify"] == ("on" if arm == "full" else "off")
        report = json.loads((exp / "ablation.json").read_text(encoding="utf-8"))
        assert report["budget_per_arm_usd"] is None
        assert cli.main(args) == 0
        for option, value, error in [
            ("--model-profile", "other", "model_profile"), ("--model", "other-model", "model"),
            ("--kernel", "opencode", "kernel"), ("--isolation", "bwrap", "isolation"),
            ("--small-window", "10000", "small_window"), ("--big-window", "22000", "big_window"),
        ]:
            with pytest.raises(SystemExit, match="2"):
                cli.main([*args, option, value])
            assert error in capsys.readouterr().err
        assert len(calls) == 2


def test_compare_job_snapshot_and_portal_responses_exclude_profile_secrets(
    tmp_path, http_upstream, serve_portal, monkeypatch, capsys
):
    source, job = tmp_path / "repo", tmp_path / "job"
    source.mkdir()
    (source / "rules.py").write_text("VALUE = 7\n", encoding="utf-8", newline="\n")
    (source / "models.local.json").write_text("fixture local configuration", encoding="utf-8", newline="\n")
    (source / "fixture.key").write_text(_KEY + "\n", encoding="utf-8", newline="\n")
    (source / "fixture-ca.pem").write_text("fixture local certificate", encoding="utf-8", newline="\n")
    monkeypatch.setenv("ASES_TEST_ENDPOINT_HEADER", _HEADER)

    def respond(request):
        return _reply(json.dumps({"action": "answer", "value": f"7 {url} {_KEY} {_HEADER}"}))

    seen = []
    with http_upstream(respond) as (url, calls):
        models = _config(source / "alternate-models.json", url, api_key_file="fixture.key",
                         ca_file="fixture-ca.pem", extra_headers={"X-Extra": "env:ASES_TEST_ENDPOINT_HEADER"})
        flags = ["--models-file", str(models), "--model-profile", "work", "--budget", "0",
                 "--groups", "C", "--small-window", "8000", "--mode", "qa", "--repo", str(source),
                 "--prompt", f"Read the value {url} {_KEY} {_HEADER}"]
        assert cli.main(["compare", *flags]) == 0
        estimate = json.loads(capsys.readouterr().out)
        assert estimate["estimated_usd"] == 0 and estimate["model_profile"] == "work" and not calls
        assert cli.main(["compare", *flags, "--job-dir", str(job), "--confirm-cost"]) == 0

        runtime = CompareRuntime.from_env(select_profile(models))
        with serve_portal(runtime) as request:
            fields = {"repo": str(source), "groups": "C", "small_window": 8000, "mode": "qa", "budget_usd": 0}
            status, estimate = request("GET", "/api/estimate?" + urlencode(fields))
            assert status == 200 and estimate["estimated_usd"] == 0
            status, queued = request("POST", "/api/jobs", {
                **fields, "prompt": f"Read the value {url} {_KEY} {_HEADER}", "confirm_cost": True,
            }, authorized=True)
            assert status == 202
            root = f"/api/jobs/{queued['id']}"
            done = threading.Event()
            for _ in range(100):
                status, lane = request("GET", root)
                if lane["status"] == "completed":
                    break
                done.wait(.02)
            assert status == 200 and lane["status"] == "completed"
            for path in (root, root + "/report", root + "/report.md", "/api/jobs"):
                status, response = request("GET", path)
                assert status == 200
                seen.append(response)
        assert len(calls) == 2 and all(headers["Authorization"] == f"Bearer {_KEY}" for _, headers, _ in calls)
        assert all(headers["X-Extra"] == _HEADER for _, headers, _ in calls)

    for directory in (job, tmp_path / "jobs" / queued["id"]):
        assert {path.name for path in (directory / "pristine").iterdir()} == {"rules.py"}
        state = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        spec = state["spec"]
        assert (spec["model"], spec["model_profile"], spec["context_window"]) == (_MODEL, "work", 30_000)
        assert state["status"] == "completed" and state["error"] == ""
        for name in ("job.json", "results.jsonl", "report.json", "report.md", "events.jsonl", "ledger.jsonl"):
            seen.append((directory / name).read_text(encoding="utf-8"))
    output = capsys.readouterr()
    assert all(secret not in json.dumps(seen) + output.out + output.err
               for secret in (_KEY, _HEADER))


def test_portal_compare_selects_config_profile_and_harness(
    tmp_path, repo, http_upstream, serve_portal, portal_config_root, fake_pi, local_workspace, monkeypatch,
):
    opencode = fake_pi('''
        import json
        import sys

        if sys.argv[1:] == ["--version"]:
            print("1.19.6")
        else:
            print(json.dumps({"type": "text", "part": {"text": "1"}}))
    ''', "opencode")
    monkeypatch.setenv("ASES_OPENCODE_BIN", str(opencode))

    def respond(request):
        if request.get("tools"):
            return _reply(None, finish_reason="tool_calls",
                          tool_calls=[{"function": {"name": "ases_probe", "arguments": "{}"}}])
        if request.get("stream"):
            chunk = {"choices": [{"delta": {"content": "1"}, "finish_reason": "stop"}], "usage": _USAGE}
            return 200, "text/event-stream", b"data: " + json.dumps(chunk).encode() + b"\n\n"
        return _reply(json.dumps({"action": "answer", "args": {"value": "1"}}))

    with http_upstream(respond) as (url, calls):
        startup = _config(tmp_path / "startup-models.json", url, model="startup")
        _config(portal_config_root / "models.local.json", url, model="local-model", context_window=24_000)
        _config(portal_config_root / "models.example.json", url, model="example-model")
        runtime = CompareRuntime.from_env(select_profile(startup))
        with serve_portal(runtime, models_file=startup) as request:
            status, options = request("GET", "/api/options")
            assert status == 200 and str(tmp_path) not in json.dumps(options)
            assert {item["id"]: item["label"] for item in options["model_configs"]} == {
                "default": startup.name, "local": "models.local.json", "example": "models.example.json",
            }
            fields = {"repo": str(repo), "mode": "qa", "groups": "C,B", "kernel": "opencode",
                      "small_window": 8000, "big_window": 12_000, "model_profile": "work", "model_config": "local"}
            status, estimate = request("GET", "/api/estimate?" + urlencode(fields))
            assert status == 200 and estimate["model"] == "local-model"
            defaults = {key: value for key, value in fields.items() if key != "model_config"}
            assert request("GET", "/api/estimate?" + urlencode(defaults))[1]["model"] == "startup"
            assert not calls
            status, check = request("POST", "/api/models/test", {"name": "work", "model_config": "local"}, authorized=True)
            assert status == 200 and check["ok"]
            assert request("POST", "/api/models/test", {"name": "work", "model_config": str(startup)}, authorized=True)[0] == 400
            status, queued = request("POST", "/api/jobs", {**fields, "prompt": "What is VALUE?"}, authorized=True)
            assert status == 202, queued
            for _ in range(100):
                _, job = request("GET", f"/api/jobs/{queued['id']}")
                if job["status"] == "completed":
                    break
                threading.Event().wait(.02)
            assert job["status"] == "completed", job
            spec = job["spec"]
            assert (spec["kernel"], spec["kernel_version"]) == ("opencode", "1.19.6")
            assert (spec["model_config"], spec["model_profile"], spec["model"]) == ("local", "work", "local-model")
            assert len(calls) == 5 and all(payload["model"] == "local-model" for _, _, payload in calls)


@pytest.mark.parametrize("truncated", [False, True])
def test_solve_free_keyless_profile_and_reply_cutoff(tmp_path, http_upstream, capsys, truncated):
    (tmp_path / "rules.py").write_text("VALUE = 7\n", encoding="utf-8", newline="\n")
    response = (_reply("<think>Notes", finish_reason="length", reasoning_content="Thinking") if truncated
                else _reply('<think>Consider the repo</think>{"action":"answer","value":7}'))
    with http_upstream(lambda _: response) as (url, calls):
        models = _config(tmp_path / "models.json", url)
        args = ["solve", "--workdir", str(tmp_path), "--window", "8000", "--budget", "0", "--mode", "qa",
                "--models-file", str(models), "--model-profile", "work", "--prompt", "Read the value."]
        assert cli.main(args) == (1 if truncated else 0)
        assert len(calls) == 1 and calls[0][2]["model"] == _MODEL
        assert "Authorization" not in calls[0][1]
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    if truncated:
        assert events[-1]["type"] == "error" and "raise max_output or disable thinking" in events[-1]["message"]
    else:
        assert events[-1]["type"] == "turn_completed" and events[-1]["answer"] == 7 and events[-1]["cost_usd"] == 0
    assert Ledger(tmp_path / ".ases" / "ledger.jsonl").entries()[0]["model"] == _MODEL


def test_bench_reports_output_limit_instead_of_grading_empty_answer(tmp_path, http_upstream, monkeypatch):
    tasks, exp = tmp_path / "tasks.jsonl", tmp_path / "exp"
    write_jsonl(tasks, [Task("sample", "T2", 91, 8000, "Read the answer.", answer=7)])
    with http_upstream(lambda _: _reply(None, reasoning_content="Thinking", finish_reason="length")) as (url, _):
        models = _config(tmp_path / "models.json", url)
        assert cli.main(["run", "--tasks", str(tasks), "--exp", str(exp), "--models-file", str(models),
                         "--groups", "B0", "--big-window", "24000", "--budget", "0", "--keep-workdirs"]) == 0
    row, = read_results(exp / "results.jsonl")
    assert row.success is False and "raise max_output or disable thinking" in row.error
    assert "grade_detail" not in row.meta
    report = (exp / "report.md").read_text(encoding="utf-8")
    assert "Truncated replies" in report and row.run_id in report and "disable thinking" in report


def test_cli_rejects_oversized_group_windows_up_front(tmp_path, capsys):
    models = _config(tmp_path / "models.json", "https://no-network.fixture.internal/v1", context_window=20_000)
    common = ["--models-file", str(models)]
    with pytest.raises(SystemExit, match="2"):
        cli.main(["run", *common, "--exp", str(tmp_path / "unused"), "--groups", "B0", "--big-window", "30000"])
    assert "B0 window 30000" in (error := capsys.readouterr().err) and "20000" in error
    assert not (tmp_path / "unused").exists()
    with pytest.raises(SystemExit, match="2"):
        cli.main(["compare", *common, "--groups", "C,B", "--small-window", "8000", "--big-window", "30000",
                  "--mode", "qa", "--repo", str(tmp_path), "--prompt", "Read.", "--budget", "0"])
    assert "B window 30000" in (error := capsys.readouterr().err) and "20000" in error
    assert cli.main(["solve", *common, "--workdir", str(tmp_path), "--prompt", "Read.", "--window", "30000"]) == 4
    assert "C window 30000" in (output := capsys.readouterr().out) and "20000" in output


def test_proxy_and_portal_cli_receive_selected_profile(tmp_path, monkeypatch):
    models = _config(tmp_path / "models.json", "http://127.0.0.1:1/v1")
    options = ["--models-file", str(models), "--model-profile", "other"]
    seen = []

    def serve_proxy(port, key, ledger, budget, *, profile, **_):
        seen.append((profile.name, profile.model, key, budget))

    def serve_portal(*args, runtime, **kw):
        seen.append((runtime.profile.name, runtime.profile.model, runtime.api_key, kw["max_usd"]))
        return nullcontext(SimpleNamespace(server_port=1234, serve_forever=lambda: None))

    monkeypatch.setattr(cli, "serve", serve_proxy)
    monkeypatch.setattr(portal, "make_server", serve_portal)
    assert cli.main(["proxy", *options, "--budget", "0"]) == 0
    assert cli.main(["portal", "serve", *options, "--max-usd", "0"]) == 0
    assert seen == [("other", _MODEL, None, 0.0)] * 2


def test_pi_profile_model_window_output_and_privacy(tmp_path, monkeypatch, fake_pi):
    model = "https://pi-endpoint.fixture.internal/v1"
    monkeypatch.setenv("ASES_TEST_ENDPOINT_KEY", _KEY)
    profile = ModelProfile("work", model, _MODEL, 10_000, max_output=3500, api_key_env="ASES_TEST_ENDPOINT_KEY",
                           token_param="max_completion_tokens",
                           extra_headers={"X-Extra": _HEADER})
    pi = fake_pi('''
        import json
        import os
        import sys
        from pathlib import Path
        known = json.loads((Path(os.environ["PI_CODING_AGENT_DIR"]) / "models.json").read_text())
        assert "ASES_TEST_ENDPOINT_KEY" not in os.environ and os.environ["SCA_MODEL_KEY"] == "dummy"
        resolved = known["providers"]["sca"]
        assert resolved["models"] == [{"id": "org/fixture-chat:1m", "contextWindow": 8000, "maxTokens": 3500,
                                       "reasoning": False, "compat": {"maxTokensField": "max_completion_tokens"}}]
        assert resolved["baseUrl"].startswith("http://127.0.0.1:")
        assert "org/fixture-chat:1m" in sys.argv
        sys.stdin.read()
        print("https://pi-endpoint.fixture.internal/v1 fixture-endpoint-auth-private fixture-endpoint-header-private",
              file=sys.stderr)
        print(json.dumps({"type": "message_end", "message": {"role": "assistant",
                          "content": [{"type": "thinking", "thinking": "notes"}], "stopReason": "length"}}))
    ''')
    runner = LocalPiRunner(str(pi), runs_dir=tmp_path / "state", port=1234, profile=profile)
    with pytest.raises(ReplyTruncated, match="raise max_output or disable thinking"):
        runner.run(tmp_path, "Read code.", scaled(8000), run_id="A-test-r0")
    stderr, = (tmp_path / "state").glob("pi-*/agent.stderr.log")
    assert stderr.read_text(encoding="utf-8") == "[REDACTED] [REDACTED] [REDACTED]\n"
    for pi_runner in (runner, PiRunner(runs_dir=tmp_path / "unused-docker", profile=profile)):
        with pytest.raises(ValueError, match="A window 11000.*10000"):
            pi_runner.run(tmp_path, "Read code.", scaled(11_000), run_id="A-test-r0")
