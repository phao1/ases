"""Offline archive checks for comparing two local diagnostic arms."""

import hashlib
import json
from dataclasses import replace

import pytest

from ases import config
from ases.bench.loop_audit import Hold, SUITES, audit, main
from ases.bench.schema import Embedding, RunResult, read_tasks, write_jsonl


def arms(root, *, n=3, reps=2, suite="shop"):
    source = config.REPO_ROOT / "bench/data" / SUITES[suite]
    tasks = read_tasks(source)
    if suite == "nav2m":
        tasks = [replace(t, repo_tokens=2_000_000, embedding=Embedding(t.repo_tokens, 7)) for t in tasks]
        source = root / "embedded.jsonl"
        write_jsonl(source, tasks)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    for arm, view in enumerate(("on", "query")):
        path = root / view
        path.mkdir()
        tech = {"global_view": view, "index": "knowledge", "protocol": "v2"}
        if suite == "nav2m":
            tech["split"] = "static"
        settings = {"small_window": 200000, "big_window": 1000000, "context_window": 1000000,
                    "tasks_sha256": digest, "limit": n, "groups": "C", "reps": reps, "concurrency": 1,
                    "model": "private-name", "model_profile": "private-profile", "git_commit": "a" * 40,
                    "techniques": tech, "budget": 1, "tasks": "untrusted", "exp": str(path)}
        (path / "exp.json").write_text(json.dumps(settings))
        rows, ledger = [], []
        for i, task in enumerate(tasks[:n]):
            for rep in range(reps):
                key = f"C-{task.id}-r{rep}"
                meta = dict(techniques=tech, query_navigation={"map_changed": True} if arm else {},
                            window=200000, git_commit="a" * 40,
                            attempt_start=10, max_delivered_tokens=12+arm, unmetered_calls=0,
                            prompt_tokens_total=20+2*arm, completion_tokens_total=4)
                rows.append(RunResult(task.id, "C", key, i % 3 == arm, "private-answer", n_calls=2, meta=meta))
                for name in (key, key + ".expert"):
                    ledger.append(dict(run_id=name, ts=11, model="private-name", window=200000, status=200, cost_usd=0,
                                       prompt_tokens=10+arm, completion_tokens=2))
        write_jsonl(path / "results.jsonl", rows[::-1] if arm else rows)
        write_jsonl(path / "ledger.jsonl", ledger)
    return root / "on", root / "query", suite, "global_view"


def change(path, name, field, value):
    file = path / name
    rows = [json.loads(line) for line in file.read_text().splitlines()]
    rows[-1][field] = value
    write_jsonl(file, rows)


def test_pair_by_identity_aggregate_repetitions_and_minimize_output(tmp_path):
    pair = arms(tmp_path)
    result = audit(*pair)
    assert result["cells"] == {"both": 0, "neither": 1, "gain": 1, "loss": 1}
    assert result["pairs"] == 6 and result["tasks"] == 3
    assert result["ci95"] is None and result["per_pair_delta"]["tokens"] == 2
    assert "private" not in json.dumps(result)
    assert all(r["primary_cause"] is None for r in result["review"])


def test_registered_embedding_and_seeded_replay(tmp_path):
    pair = arms(tmp_path, n=12, suite="nav2m")
    sample = audit(*pair)
    assert sample["status"] == "diagnostic" and sample["ci95"] is not None
    assert sample == audit(*pair)


@pytest.mark.parametrize("name,field,value", [
    ("exp.json", "model", "secret"), ("exp.json", "budget", 2), ("exp.json", "git_commit", "b" * 40),
    ("exp.json", "techniques", {"global_view": "query", "index": "code"}),
    ("ledger.jsonl", "window", 8), ("ledger.jsonl", "prompt_tokens", 12),
    ("ledger.jsonl", "ts", 4), ("ledger.jsonl", "unmetered", True),
    ("ledger.jsonl", "usage_estimated", True), ("ledger.jsonl", "rejected", True),
    ("ledger.jsonl", "model", "other"), ("results.jsonl", "success", None),
    ("results.jsonl", "success", 1), ("results.jsonl", "error", "infra: secret"),
    ("results.jsonl", "error", "budget exhausted"),
    ("results.jsonl", "n_calls", True), ("results.jsonl", "run_id", "new"),
])
def test_no_drift_or_unaccounted_child_calls(tmp_path, name, field, value):
    pair = arms(tmp_path)
    change(pair[1], name, field, value)
    with pytest.raises(Hold):
        audit(*pair)


def test_hold_on_symmetric_omission_and_no_data_disclosure(tmp_path, capsys):
    pair = arms(tmp_path)
    for folder in pair[:2]:
        p = folder / "results.jsonl"
        p.write_bytes(b"")
    assert main([str(pair[0]), str(pair[1]), "--suite", "shop", "--variable", "global_view"]) == 2
    assert capsys.readouterr().err == "HOLD: incomplete\n"


def test_retries_must_replace_only_an_infra_failure(tmp_path):
    pair = arms(tmp_path)
    path = pair[0] / "results.jsonl"
    raw = path.read_bytes()
    retry = json.loads(raw.splitlines()[0])
    path.write_bytes(raw + raw)
    with pytest.raises(Hold, match="duplicate"):
        audit(*pair)
    retry.update(success=False, error="infra: interrupted")
    retry["meta"]["attempt_start"] = 5
    path.write_bytes(json.dumps(retry).encode() + b"\n" + raw)
    assert audit(*pair)["pairs"] == 6


def test_wrong_or_silently_ignored_arm(tmp_path):
    pair = arms(tmp_path)
    with pytest.raises(Hold, match="suite_mismatch"):
        audit(*pair[:2], "cross", pair[3])
    p = pair[1] / "results.jsonl"
    rows = [json.loads(line) for line in p.read_text().splitlines()]
    rows[-1]["meta"]["techniques"]["global_view"] = "on"
    write_jsonl(p, rows)
    with pytest.raises(Hold, match="effective_switch"):
        audit(*pair)


def test_end_to_end_fake_reports(tmp_path, monkeypatch, capsys, local_workspace):
    """Exercise the real CLI, runner, recording, resume metadata and grader."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from ases import cli
    from ases.agents.kernels import KernelSelection
    from ases.bench import cli_run
    from ases.gateway.client import FakeClient

    models = tmp_path / "models.json"
    models.write_text(json.dumps({"profiles": {"example": {"model": "testing", "free": True,
                      "context_window": 1_000_000, "base_url": "https://model.invalid/v1"}}}))
    ledgers = {}

    def server(port, key, ledger, budget, **kwargs):
        ledgers[42000] = ledger
        return nullcontext(SimpleNamespace(server_port=42000, serve_forever=lambda **kw: None, shutdown=lambda: None))

    class Script(FakeClient):
        def chat(self, messages, *, run_id, window, **kwargs):
            import time
            ledgers[42000].record({"ts": time.time(), "run_id": run_id, "status": 200, "model": "testing", "cost_usd": 0,
                                   "window": window, "prompt_tokens": 44, "completion_tokens": 9})
            return super().chat(messages, run_id=run_id, window=window, **kwargs)

    monkeypatch.setattr(cli_run, "read_key", lambda *_: None)
    monkeypatch.setattr(cli_run, "run_git", lambda *args, **kw: SimpleNamespace(
        stdout="a" * 40 if args[0] == "rev-parse" else ""))
    monkeypatch.setattr(cli_run, "make_server", server)
    monkeypatch.setattr(cli_run, "resolve_kernel", lambda _: KernelSelection("pi", "fixture"))
    monkeypatch.setattr(cli_run, "ProxyClient", lambda **kw: Script(['{"action":"answer","value":111}']))
    suite = config.REPO_ROOT / "bench/data" / SUITES["docs"]
    for view in ("on", "off"):
        assert cli.main(["run", "--model-profile", "example", "--models-file", str(models), "--groups", "C",
                         "--tasks", str(suite), "--exp", str(tmp_path / view), "--only-types", "T8", "--limit", "1",
                         "--tech", f"index=knowledge,protocol=v2,global_view={view}",
                         "--concurrency", "1", "--isolation", "none"]) == 0
    capsys.readouterr()
    assert main([str(tmp_path / "off"), str(tmp_path / "on"), "--suite", "docs", "--variable", "global_view"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "no_signal" and result["pairs"] == 1


def test_absent_signal_invalid_round_and_no_consult_remain_distinct():
    from ases.bench.loop_exposure import exposure

    plan = {"requested": 3, "planned": 2, "completed": 2, "failures": 0, "expert_calls": 3, "expert_replies": 3}
    rows = {str(i): RunResult("t", "C", str(i), True, meta={"consult_plans": plans}) for i, plans in
            enumerate((None, [], [{"invalid": 1}], [{"blocked": 1}], [plan], [plan | {"requested": 2}],
                       [plan | {"expert_replies": 2}]))}
    assert exposure("consult_rounds", rows, rows) == {
        "unknown": 1, "unused": 1, "failed": 3, "active": 1, "inactive": 1,
    }


@pytest.mark.parametrize("variable,record", [
    ("consistency", {"consistency": {"obsolete_source_views": 1, "obsolete_grep_views": 0, "obsolete_board_views": 0}}),
    ("merge", {"item_proof": {"pending": 1, "no_target": 0, "not_called": 0}}), ("handoff", {"handoff_metrics": {"handoff_limited": 1}}),
    ("recall", {"recall": {"recalled_turns": 1}}), ("split", {"partition": {"placement": "new"}}),
])
def test_fixed_activation_counters(variable, record):
    from ases.bench.loop_exposure import exposure

    row = RunResult("t", "C", "id", True, meta=record)
    counts = exposure(variable, {"id": row}, {"id": replace(row, meta={"partition": {"placement": "old"}})})
    assert counts["active"] == 1


def test_audit_whole_cycle_detects_swapped_labels_and_wrong_plan(tmp_path, capsys):
    from scripts.competition_loop import main as run

    left, right, *_ = arms(tmp_path, n=3, reps=1, suite="nav2m")
    manifest = {"direction": "03-navigation", "suite": "nav2m", "variable": "global_view",
                "choices": ["protocol=v2,index=knowledge,split=static,global_view=" + a for a in ("on", "query")],
                "profile": hashlib.sha256(b"private-profile").hexdigest(),
                "tasks": hashlib.sha256((config.REPO_ROOT / "bench/data" / SUITES["nav2m"]).read_bytes()).hexdigest(),
                "arms": ["on", "query"], "budget": 1, "commit": "a" * 40, "ids": [
                    t.id for t in read_tasks(tmp_path / "embedded.jsonl")[:3]]}
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(manifest))
    assert run(["audit", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["comparisons"]["query"]["pairs"] == 3
    for key in ("profile", "choices", "tasks"):
        plan.write_text(json.dumps(manifest | {key: "changed"}))
        assert run(["audit", str(tmp_path)]) == 2
        assert "unregistered_cycle" in capsys.readouterr().err
    plan.write_text(json.dumps(manifest))
    change(right, "exp.json", "techniques", {"global_view": "query"})
    assert run(["audit", str(tmp_path)]) == 2
    assert "fixed_switch_drift" in capsys.readouterr().err
    change(right, "exp.json", "techniques", {"global_view": "on"})
    assert run(["audit", str(tmp_path)]) == 2
    assert "mislabelled_arm" in capsys.readouterr().err
    plan.write_text(json.dumps(manifest | {"ids": []}))
    assert run(["audit", str(tmp_path)]) == 2
    assert "cycle_drift" in capsys.readouterr().err


def test_placement_change_without_a_regional_read_is_unused():
    from ases.bench.loop_exposure import exposure

    row = RunResult("t", "C", "id", True, meta={"partition": {"placement": "new"}})
    paired = {"id": replace(row, meta={"partition": {"placement": "old"}})}
    for calls, label in [(0, "unused"), (1, "active")]:
        assert exposure("split", {"id": row}, paired, {"id": {"expert_calls": calls}})[label] == 1


def test_cross_worktree_report_keeps_missing_broken_and_duplicate_cycles_separate(tmp_path, monkeypatch, capsys):
    from scripts import competition_loop as loop

    root = tmp_path / "example/runs/competition"
    (root / "01-address/a/round-2").mkdir(parents=True)
    (root / "02-partition/a/round-2").mkdir(parents=True)
    (root / "03-navigation/a/round-2").mkdir(parents=True)
    (root / "03-navigation/b/round-2").mkdir(parents=True)
    (root / "04-protocol/a/round-1").mkdir(parents=True)

    def inspect(path):
        if path.parents[1].name == "01-address":
            return {"direction": "01-address", "comparisons": {}}
        raise Hold("incomplete")

    monkeypatch.setattr(loop, "inspect_cycle", inspect)
    assert loop.main(["audit-all", str(tmp_path), "--cycle", "2"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["01-address"]["comparisons"] == {}
    assert result["02-partition"]["reason"] == "incomplete"
    assert result["03-navigation"]["reason"] == "multiple_commits_or_worktrees"
    assert result["04-protocol"]["status"] == "not_run"
    assert len(result) == 7
