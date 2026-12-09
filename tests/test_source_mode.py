import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from ases import cli, config, platform
from ases.agents.kernels import KERNELS, KernelSelection, KernelUnavailable, find_node, resolve_kernel
from ases.bench import cli_run
from ases.bench.schema import Task, read_results, write_jsonl
from ases.gateway.client import FakeClient
from ases.repository import tree_sha256


def test_local_experiment_never_calls_docker(tmp_path, monkeypatch, fake_pi, local_workspace, capsys):
    marker = tmp_path / "docker-called"
    fake_pi(f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise SystemExit(99)", name="docker")
    fake_pi("print('v22.19.0')", name="node")
    fake_pi("raise SystemExit(1)", name="bwrap")
    exp = tmp_path / "exp"
    attempted = [str(config.REPO_ROOT / "bench/data"), str(exp / "outside-tree")]
    agent = fake_pi(f'''
        import json
        import os
        import sys
        from pathlib import Path

        if sys.argv[1:] == ["--version"]:
            print("1.5.2")
            raise SystemExit(0)
        assert Path.cwd().is_relative_to({str(local_workspace)!r})
        assert "ASES_SOURCE_TEST_PLACEHOLDER" not in os.environ
        assert Path(os.environ["HOME"]).is_dir()
        if "--tools" in sys.argv:
            assert sys.argv[sys.argv.index("--tools") + 1] == "read,grep,find,ls"
            for path in {attempted!r}:
                print(json.dumps({{"type": "tool_execution_start", "args": {{"path": path}}}}))
        prompt = sys.stdin.read()
        edit = "Update VALUE" in prompt
        if edit:
            Path("shop/value.py").write_text("VALUE = 8\\n")
        print(json.dumps({{"type": "message_end", "message": {{"role": "assistant",
                           "content": "Edited." if edit else "ANSWER=7"}}}}))
    ''')
    monkeypatch.setenv("ASES_PI_BIN", str(agent))
    monkeypatch.setenv("ASES_KERNEL", "pi")
    monkeypatch.setenv("ASES_SOURCE_TEST_PLACEHOLDER", "fixture-placeholder")
    monkeypatch.delenv("ASES_NODE_BIN", raising=False)
    root = tmp_path / "repo"
    (root / "shop").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "shop/value.py").write_text("VALUE = 7\n", encoding="utf-8", newline="\n")
    (root / "tests/test_value.py").write_text("from shop.value import VALUE\ndef test_value(): assert VALUE == 8\n", encoding="utf-8", newline="\n")
    repo = {"kind": "path", "path": str(root), "tree_sha256": tree_sha256(root)}
    tasks = tmp_path / "tasks.jsonl"
    write_jsonl(tasks, [Task("qa", "T2", 0, 0, "Read VALUE.", tools_mode="readonly", answer=7, repo=repo),
                         Task("edit", "T1", 0, 0, "Update VALUE to 8.", repo=repo)])
    models = tmp_path / "models.json"
    models.write_text(json.dumps({"default": "fake", "profiles": {
        "fake": {"base_url": "http://127.0.0.1:1/v1", "model": "test", "context_window": 20_000, "free": True}}}), encoding="utf-8", newline="\n")

    def respond(messages):
        if messages[0]["role"] != "system":
            return "ANSWER=7"
        system = messages[0]["content"]
        content = messages[-1]["content"]
        if "persistent Python REPL" in system:
            if "VALUE = 7" in content:
                return "FINAL(7)"
            return "```repl\nprint(context['shop/value.py'])\n```"
        if "changing a Python repository" not in system:
            return '{"action":"answer","value":7}'
        if "worker finished" in content or "replace applied" in content:
            return '{"action":"done","summary":"Updated VALUE."}'
        if "delegate {" in system:
            return '{"action":"delegate","file":"shop/value.py","instruction":"Update VALUE to 8."}'
        return '{"action":"replace","file":"shop/value.py","old":"VALUE = 7","new":"VALUE = 8"}'

    monkeypatch.setattr(cli_run, "ProxyClient", lambda **_: FakeClient(responder=respond))
    args = ["run", "--exp", str(exp), "--tasks", str(tasks), "--proxy-port", "12345", "--models-file", str(models),
            "--small-window", "10000", "--big-window", "20000", "--groups", "A,B,B0,C,C1,R", "--isolation", "auto"]
    assert cli.main(args) == 0
    assert capsys.readouterr().err.count("isolation=none") == 1
    assert not marker.exists()
    rows = read_results(exp / "results.jsonl")
    assert len(rows) == 10 and all(row.success for row in rows), [(r.run_id, r.error, r.meta) for r in rows]
    assert {row.group for row in rows} == {"A", "B", "B0", "C", "C1", "R"}
    assert all(row.meta["kernel"] == "pi" and row.meta["isolation"] == "none" for row in rows)
    assert all(row.meta["outside_access"] == attempted for row in rows if row.task_id == "qa" and row.group in "AB")
    assert "outside access attempts: 2 / 4" in (exp / "report.md").read_text(encoding="utf-8")
    manifest = json.loads((exp / "exp.json").read_text(encoding="utf-8"))
    assert (manifest["kernel"], manifest["kernel_version"], manifest["isolation"]) == ("pi", "1.5.2", "none")
    assert "pi_image" not in manifest and "rlm_image" not in manifest
    assert not list(local_workspace.glob("*/*"))
    with pytest.raises(SystemExit, match="2"):
        cli.main([*args, "--kernel", "opencode"])
    assert "different kernel" in capsys.readouterr().err
    assert not marker.exists()


def test_auto_and_implicit_kernel_order(monkeypatch):
    monkeypatch.delenv("ASES_KERNEL", raising=False)
    monkeypatch.setitem(KERNELS, "pi", lambda: KernelSelection("pi", "1.5.2"))
    monkeypatch.setitem(KERNELS, "pi-docker", lambda: KernelSelection("pi-docker", "1.5.2", image_id="image"))
    assert resolve_kernel("auto").name == "pi"
    assert resolve_kernel().name == ("pi" if platform.WINDOWS else "pi-docker")
    monkeypatch.setenv("ASES_KERNEL", "pi")
    assert resolve_kernel().name == "pi"


def test_node_uses_override_before_bundled_and_enforces_minimum(tmp_path, fake_pi, monkeypatch):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    directory = tmp_path / (".tools/node" if platform.WINDOWS else ".tools/node/bin")
    directory.mkdir(parents=True)
    fake_pi("print('v22.19.0')", "node", directory=directory)
    fake_pi("print('v24.0.0')", "node")
    monkeypatch.delenv("ASES_NODE_BIN", raising=False)
    assert find_node().version == "v22.19.0"
    old = fake_pi("print('v22.18.0')", "node-old")
    monkeypatch.setenv("ASES_NODE_BIN", str(old))
    with pytest.raises(KernelUnavailable, match="too old"):
        find_node()


def test_windows_dsh_probe_launches_node_with_the_npm_entry(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace

    from ases.agents import kernels

    modules = tmp_path / "node_modules"
    shim = modules / ".bin" / "dsh.cmd"
    shim.parent.mkdir(parents=True)
    shim.touch()
    package = modules / "@deepseek-ai" / "dsh"
    package.mkdir(parents=True)
    entry = package / "cli.js"
    entry.touch()
    (package / "package.json").write_text('{"bin":{"dsh":"cli.js"}}')
    node = tmp_path / "node.exe"
    node.write_bytes(b"fixture executable")
    monkeypatch.setattr(platform, "WINDOWS", True)

    def run(command, *, cwd, env, **_):
        assert env["PATH"].split(os.pathsep)[0] == str(node.parent)
        assert not (cwd / "node.exe").exists()
        assert command == [str(node), str(entry), "--version"]
        return SimpleNamespace(stdout="0.2.2-rc.5\n", returncode=0)

    monkeypatch.setattr(platform, "run_process", run)
    assert kernels._version(shim, node=node, package=kernels.DSH_PACKAGE) == "0.2.2-rc.5"

    def denied(*_):
        raise PermissionError("fixture filesystem denied")

    monkeypatch.setattr(kernels, "node_package_command", denied)
    assert kernels._version(shim, node=node, package=kernels.DSH_PACKAGE) is None


def test_compare_selects_opencode_and_records_version(tmp_path, fake_pi, monkeypatch, local_workspace):
    from ases import cli_compare
    from ases.compare import CompareRuntime, engine
    from ases.models import ModelProfile

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "amount.py").write_text("VALUE = 7\n", encoding="utf-8", newline="\n")
    docker = tmp_path / "docker-called"
    fake_pi(f"from pathlib import Path\nPath({str(docker)!r}).touch()\nraise SystemExit(99)", name="docker")
    exe = fake_pi(f'''
        import json
        import os
        import sys
        from pathlib import Path

        if sys.argv[1:] == ["--version"]:
            print("1.19.6")
            raise SystemExit(0)
        assert Path.cwd().is_relative_to({str(local_workspace)!r})
        assert os.environ["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
        assert all(Path(os.environ[name]).is_dir() for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"))
        assert sys.argv[1:] == ["run", "--pure", "--format", "json", "--model", "ases/fake-model"]
        config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
        provider = config["provider"]["ases"]
        assert provider["npm"] == "@ai-sdk/openai-compatible"
        assert provider["options"]["baseURL"].startswith("http://127.0.0.1:12345/r/B-")
        assert provider["models"]["fake-model"]["limit"] == {{"context": 12000, "output": 1400}}
        assert not config["autoupdate"] and not config["mcp"] and config["share"] == "disabled"
        assert all(config["permission"][tool] == "deny" for tool in
                   ("webfetch", "websearch", "bash", "task", "edit", "write", "external_directory"))
        assert "Read VALUE" in sys.stdin.read()
        print("unknown output")
        for ident, text in [("old", "previous"), ("new", "ANSWER="), ("new", "7")]:
            print(json.dumps({{"type": "text", "part": {{"messageID": ident, "text": text}}}}))
    ''', "opencode")
    monkeypatch.setenv("ASES_OPENCODE_BIN", str(exe))
    profile = ModelProfile("work", "http://127.0.0.1:1/v1", "fake-model", 12_000, max_output=1400, free=True)
    monkeypatch.setattr(cli_compare, "_runtime", lambda *_: CompareRuntime(profile=profile, kernel="opencode"))
    server = SimpleNamespace(server_port=12345, serve_forever=lambda **_: None, shutdown=lambda: None)
    monkeypatch.setattr(engine, "make_server", lambda *a, **k: nullcontext(server))
    monkeypatch.setattr(engine, "ProxyClient", lambda **_: FakeClient(['{"action":"answer","value":"7"}']))
    out = tmp_path / "job"
    assert cli.main(["compare", "--repo", str(repo), "--prompt", "Read VALUE", "--mode", "qa", "--kernel", "opencode",
                     "--small-window", "10000", "--big-window", "12000", "--budget", "0", "--confirm-cost",
                     "--isolation", "none", "--job-dir", str(out)]) == 0
    assert not docker.exists()
    state = json.loads((out / "job.json").read_text(encoding="utf-8"))
    assert (state["spec"]["kernel"], state["spec"]["kernel_version"], state["spec"]["isolation"]) == (
        "opencode", "1.19.6", "none")
    b = next(row for row in read_results(out / "results.jsonl") if row.group == "B")
    assert b.answer_text == "ANSWER=7" and b.meta["outside_access"] == []


def test_doctor_json_with_fake_smoke_uses_only_scripted_replies(tmp_path, fake_pi, monkeypatch, capsys):
    from ases import cli_doctor
    from ases.cli_models import Check
    from ases.doctor_smoke import _response
    from ases.gateway.chat import sse_objects
    from ases.models import ModelProfile

    fake_pi("print('1.5.2')", "pi")
    fake_pi("print('v22.19.0')", "node")
    monkeypatch.delenv("ASES_PI_BIN", raising=False)
    monkeypatch.delenv("ASES_NODE_BIN", raising=False)
    monkeypatch.delenv("ASES_MODEL_PROFILE", raising=False)
    path = tmp_path / "models.json"
    path.write_text('{"profiles":{}}', encoding="utf-8", newline="\n")
    profile = ModelProfile("smoke-fake", "http://127.0.0.1:1/v1", "ases-smoke", 32_000, free=True)
    monkeypatch.setattr(cli_doctor, "_ports", lambda: [Check("gateway_port", "pass", "端口可用。")])
    monkeypatch.setattr(cli_doctor, "scripted_model", lambda: nullcontext(profile))
    monkeypatch.setattr(cli_doctor, "_diagnose", lambda *a, **k: pytest.fail("No model profile was selected"))

    def smoke(kernel, isolation, selected, key, **options):
        assert kernel.version == "1.5.2" and isolation.mode == "none" and selected is profile and key is None
        request = {"model": profile.model, "stream": True, "messages": [{"role": "user", "content": "Read VALUE"}],
                   "tools": [{"type": "function", "function": {"name": "read"}}]}
        mime, data = _response(request)
        assert mime == "text/event-stream"
        events = list(sse_objects(data))
        tool = events[1]["choices"][0]["delta"]["tool_calls"][0]
        assert tool["function"]["name"] == "read"
        request["messages"].append({"role": "tool", "content": "VALUE = 7"})
        _, data = _response(request)
        assert list(sse_objects(data))[1]["choices"][0]["delta"]["content"] == "ANSWER=7"
        return [("smoke-qa_C", "pass", "冒烟 问答 C 通过。")]

    monkeypatch.setattr(cli_doctor, "smoke", smoke)
    assert cli.main(["doctor", "--models-file", str(path), "--smoke", "--fake-model", "--kernel", "pi",
                     "--isolation", "none", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["kernel"] == "pi"
    assert any(check["name"] == "smoke-qa_C" and check["status"] == "pass" for check in report["checks"])
