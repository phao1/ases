import json
from pathlib import Path

from ases import cli
from ases.bench import cli_run
from ases.bench.schema import read_results, read_tasks
from ases.gateway.client import FakeClient


def test_run_and_report_cli(tmp_path, monkeypatch):
    tasks_path = tmp_path / "tasks.jsonl"
    assert cli.main(["gen-tasks", "--seed", "10", "--tokens", "8000", "--out", str(tasks_path),
                     "--work", str(tmp_path / "cache")]) == 0
    qa = read_tasks(tasks_path)[0]
    llm = FakeClient(replies=[f"ANSWER={qa.answer}"])
    monkeypatch.setattr(cli_run, "ProxyClient", lambda **kw: llm)
    exp = tmp_path / "exp"
    args = ["run", "--tasks", str(tasks_path), "--groups", "B0", "--exp", str(exp),
            "--proxy-port", "12345", "--only-types", "T2", "--only-ids", qa.id, "--limit", "1",
            "--budget", "1", "--concurrency", "1", "--reps", "1", "--keep-workdirs"]
    assert cli.main(args) == 0
    assert read_results(exp / "results.jsonl")[0].success
    assert cli.main(args) == 0
    assert len(llm.calls) == 1
    settings = json.loads((exp / "exp.json").read_text())
    assert Path(settings["tasks"]) == tasks_path
    assert len(settings["git_commit"]) == 40
    assert cli.main(["report", "--exp", str(exp)]) == 0
    assert "| B0 | T2 | 1 | 100.0%" in (exp / "report.md").read_text()
