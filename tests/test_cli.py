import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from ases import cli, cli_compare, cli_solve
from ases.agents.kernels import KERNELS, KernelSelection
from ases.bench import cli_run
from ases.bench.schema import read_results, read_tasks
from ases.compare import CompareRuntime, engine
from ases.gateway.client import FakeClient


@pytest.mark.parametrize("kind", ("T2", "T6"))
def test_run_and_report_cli(tmp_path, monkeypatch, kind):
    tasks_path = tmp_path / "tasks.jsonl"
    assert cli.main(["gen-tasks", "--seed", "10", "--tokens", "8000", "--out", str(tasks_path),
                     "--work", str(tmp_path / "cache")]) == 0
    qa = next(task for task in read_tasks(tasks_path) if task.type == kind)
    answer = ", ".join(qa.meta["violations"]) if kind == "T6" else qa.answer
    llm = FakeClient(replies=[f"ANSWER={answer}"])
    monkeypatch.setattr(cli_run, "ProxyClient", lambda **kw: llm)
    monkeypatch.setitem(KERNELS, "pi-docker", lambda: KernelSelection("pi-docker", "1.5.2", image_id="fake-image"))
    revision = "9876543210" * 4

    def git(*args, **_):
        if args == ("rev-parse", "HEAD"):
            return SimpleNamespace(stdout=revision + "\n")
        assert args == ("status", "--porcelain", "--untracked-files=no", "--", "src")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(cli_run, "run_git", git)
    exp = tmp_path / "exp"
    args = ["run", "--tasks", str(tasks_path), "--groups", "B0", "--exp", str(exp),
            "--proxy-port", "12345", "--only-types", kind, "--only-ids", qa.id, "--limit", "1",
            "--budget", "1", "--concurrency", "1", "--reps", "1", "--keep-workdirs", "--kernel", "pi-docker"]
    assert cli.main(args) == 0
    [row] = read_results(exp / "results.jsonl")
    assert row.success and row.meta["protocol"] == "v1"
    assert cli.main(args) == 0
    assert len(llm.calls) == 1
    settings = json.loads((exp / "exp.json").read_text(encoding="utf-8"))
    assert Path(settings["tasks"]) == tasks_path
    assert settings["git_commit"] == revision
    assert (settings["kernel"], settings["kernel_version"], settings["pi_image"]) == ("pi-docker", "1.5.2", "fake-image")
    assert cli.main(["report", "--exp", str(exp)]) == 0
    assert f"| B0 | {kind} | 1 | 100.0%" in (exp / "report.md").read_text(encoding="utf-8")


def test_run_v2_records_protocol_and_writes_board(tmp_path, monkeypatch):
    tasks_path, exp = tmp_path / "tasks.jsonl", tmp_path / "exp"
    assert cli.main(["gen-tasks", "--seed", "10", "--tokens", "8000", "--out", str(tasks_path),
                     "--work", str(tmp_path / "cache")]) == 0
    qa = next(task for task in read_tasks(tasks_path) if task.type == "T6")
    llm = FakeClient(replies=[json.dumps({"action": "answer", "value": qa.meta["violations"]})])
    monkeypatch.setattr(cli_run, "ProxyClient", lambda **kw: llm)
    args = ["run", "--tasks", str(tasks_path), "--groups", "C1", "--exp", str(exp), "--proxy-port", "12345",
            "--only-ids", qa.id, "--keep-workdirs"]
    assert cli.main([*args, "--protocol", "v2"]) == 0
    [row] = read_results(exp / "results.jsonl")
    assert row.success and row.group == "C1" and row.meta["protocol"] == "v2"
    assert row.meta["unverified_items"] == qa.meta["violations"]
    assert (exp / "board" / f"{row.run_id}.json").is_file()
    with pytest.raises(SystemExit, match="2"):
        cli.main(args)


def _fake_gateway(monkeypatch, module, llm):
    server = SimpleNamespace(server_port=12345, serve_forever=lambda **kw: None, shutdown=lambda: None)
    monkeypatch.setattr(module, "make_server", lambda *args, **kw: nullcontext(server))
    monkeypatch.setattr(module, "ProxyClient", lambda **kw: llm)


def test_solve_v2_completes_with_board_and_gate_metadata(tmp_path, monkeypatch, capsys):
    (tmp_path / "rules.py").write_text("def one():\n    return 1\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("ASES_PROTOCOL_TEST_KEY", "test-placeholder")
    llm = FakeClient(replies=['{"action":"answer","value":["rules.one"]}'])
    _fake_gateway(monkeypatch, cli_solve, llm)
    assert cli.main(["solve", "--workdir", str(tmp_path), "--mode", "qa", "--prompt", "List the rules.",
                     "--api-key-env", "ASES_PROTOCOL_TEST_KEY", "--upstream-base-url", "http://127.0.0.1:1/v1",
                     "--protocol", "v2"]) == 0
    event = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert event["type"] == "turn_completed"
    assert event["meta"] == {"protocol": "v2", "unverified_items": ["rules.one"]}
    assert "# BOARD" in llm.calls[0]["messages"][1]["content"]
    assert (tmp_path / ".ases" / "board" / f"{event['run_id']}.json").is_file()


def test_compare_v2_passes_protocol_to_the_job_and_results(tmp_path, monkeypatch):
    root, job = tmp_path / "repo", tmp_path / "job"
    root.mkdir()
    (root / "rules.py").write_text("def one():\n    return 1\n", encoding="utf-8", newline="\n")
    llm = FakeClient(replies=['{"action":"answer","value":"- rules.one"}'])
    _fake_gateway(monkeypatch, engine, llm)
    monkeypatch.setattr(cli_compare, "_runtime", lambda *_: CompareRuntime(api_key="test-placeholder"))
    assert cli.main(["compare", "--repo", str(root), "--prompt", "List the rules.", "--mode", "qa",
                     "--groups", "C", "--budget-usd", "1", "--confirm-cost", "--protocol", "v2",
                     "--job-dir", str(job)]) == 0
    [row] = read_results(job / "results.jsonl")
    assert row.group == "C" and row.meta["protocol"] == "v2"
    assert row.meta["unverified_items"] == ["rules.one"]
    assert (job / "board" / f"{row.run_id}.json").is_file()
