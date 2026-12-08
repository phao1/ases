import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ases import cli
from ases.agents.kernels import KERNELS, KernelSelection
from ases.bench import cli_run
from ases.bench.schema import read_results, write_jsonl
from ases.bench.synthdocs import make_tasks
from ases.gateway.client import FakeClient


def test_ablate_runs_paired_arms_and_writes_chinese_verdicts(tmp_path, monkeypatch, local_workspace):
    [audit, *_] = make_tasks(42, 8_000)
    tasks = [replace(audit, id=f"{audit.id}-{number}") for number in range(7)]
    task_path, exp = tmp_path / "tasks.jsonl", tmp_path / "exp"
    write_jsonl(task_path, tasks)
    models = tmp_path / "models.json"
    models.write_text(json.dumps({"profiles": {"paid": {
        "base_url": "https://model.example.invalid/v1", "model": "default-model",
        "context_window": 200_000, "price_input": 1,
    }}}), encoding="utf-8", newline="\n")
    gateways, clients = {}, []

    def gateway(port, key, ledger, budget, *, profile, cancelled):
        assert budget == 2 and profile.model == "experiment-model"
        port = 32000 + len(gateways)
        gateways[port] = ledger
        return nullcontext(SimpleNamespace(server_port=port, serve_forever=lambda **_: None, shutdown=lambda: None))

    def client(*, port, model, timeout_s):
        assert model == "experiment-model"
        ledger = gateways[port]
        arm = ledger.path.parent.name

        def respond(messages):
            system = messages[0]["content"]
            assert ("- consult {" in system) == (arm == "full")
            user = messages[1]["content"]
            assert ("# BOARD" in user) == (arm != "no-protocol")
            names = audit.meta["violations"]
            if arm == "no-consult":
                names = [names[0], "shop.module.unrelated"]
            return json.dumps({"action": "answer", "value": names})

        class MeteredClient(FakeClient):
            def chat(self, messages, *, run_id, **kwargs):
                ledger.record({"run_id": run_id, "prompt_tokens": 70, "completion_tokens": 30, "cost_usd": 0.01})
                return super().chat(messages, run_id=run_id, **kwargs)

        llm = MeteredClient(responder=respond)
        clients.append(llm)
        return llm

    monkeypatch.setitem(KERNELS, "pi", lambda: KernelSelection("pi", "1.5.2"))
    monkeypatch.setattr(cli_run, "make_server", gateway)
    monkeypatch.setattr(cli_run, "ProxyClient", client)
    args = ["ablate", "--tasks", str(task_path), "--exp", str(exp), "--switches", "consult,protocol",
            "--reps", "2", "--limit", "6", "--concurrency", "1", "--budget", "6", "--group", "C",
            "--models-file", str(models), "--model-profile", "paid", "--model", "experiment-model",
            "--kernel", "local", "--isolation", "none"]
    assert cli.main(args) == 0
    report = json.loads((exp / "ablation.json").read_text(encoding="utf-8"))
    arms = {name: read_results(exp / name / "results.jsonl") for name in report["arms"]}
    assert set(arms) == {"full", "no-consult", "no-protocol"}
    assert all(len(rows) == 12 for rows in arms.values())
    assert all(row.meta["techniques"]["sweep"] == "on" for row in arms["full"])
    assert all(row.meta["protocol"] == "v1" for row in arms["no-protocol"])
    consult = report["comparisons"]["consult"]
    assert (consult["paired_tasks"], consult["paired_runs"], consult["discordant_pairs"]) == (6, 12, 6)
    assert consult["success_delta"] == 1.0 and consult["mcnemar_p"] == 0.03125
    assert consult["t7"]["full"]["precision"] == consult["t7"]["full"]["recall"] == 1
    assert consult["t7"]["ablated"]["precision"] == consult["t7"]["ablated"]["recall"] == 0.5
    assert consult["resources"]["full"]["calls"] == 1
    assert consult["resources"]["full"]["tokens"] == 100 and consult["resources"]["full"]["seconds"] > 0
    protocol = report["comparisons"]["protocol"]
    assert protocol["also_disabled"] == ["consult"]
    assert protocol["verdict"] == "样本不足，不下结论"
    assert "样本不足，不下结论" in (exp / "ablation.md").read_text(encoding="utf-8")
    assert cli.main(args) == 0 and sum(len(client.calls) for client in clients) == 36


def test_ablation_refuses_turning_off_a_missing_helper(tmp_path, capsys):
    task_path = tmp_path / "tasks.jsonl"
    write_jsonl(task_path, make_tasks(42, 8_000)[:1])
    with pytest.raises(SystemExit, match="2"):
        cli.main(["ablate", "--tasks", str(task_path), "--exp", str(tmp_path / "exp"),
                  "--group", "C1", "--switches", "consult"])
    assert "requires helper agents" in capsys.readouterr().err
