import json
from pathlib import Path

import pytest

from ases import cli
from ases.bench import cli_run
from ases.bench.schema import read_results, read_tasks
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
    monkeypatch.setattr(cli_run, "_image_id", lambda image: "fake-image")
    exp = tmp_path / "exp"
    args = ["run", "--tasks", str(tasks_path), "--groups", "B0", "--exp", str(exp),
            "--proxy-port", "12345", "--only-types", kind, "--only-ids", qa.id, "--limit", "1",
            "--budget", "1", "--concurrency", "1", "--reps", "1", "--keep-workdirs"]
    assert cli.main(args) == 0
    assert read_results(exp / "results.jsonl")[0].success
    assert cli.main(args) == 0
    assert len(llm.calls) == 1
    settings = json.loads((exp / "exp.json").read_text())
    assert Path(settings["tasks"]) == tasks_path
    assert len(settings["git_commit"]) == 40
    assert cli.main(["report", "--exp", str(exp)]) == 0
    assert f"| B0 | {kind} | 1 | 100.0%" in (exp / "report.md").read_text()
