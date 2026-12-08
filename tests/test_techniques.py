import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from ases import cli, cli_solve
from ases.bench import cli_run
from ases.bench.runners import RunContext, _completed, run_agent, run_many
from ases.bench.schema import RunResult, Task, read_results, write_jsonl
from ases.bench.synthdocs import make_tasks
from ases.compare import CompareSpec, ComparisonJob, CompareRuntime, engine
from ases.core import orchestrator
from ases.core.messages import Claim, ContextMessage
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index.partition import Region
from ases.ledger import Ledger


def _action(action, **args):
    return json.dumps({"action": action, "args": args})


def test_techniques_reject_invalid_or_incompatible_choices():
    with pytest.raises(ValueError, match="consult=on requires protocol=v2"):
        Techniques(protocol="v1", consult="on")
    with pytest.raises(ValueError, match="global_view=on requires index=knowledge"):
        Techniques(global_view="on").for_run(multi_agent=True, qa=True)
    with pytest.raises(ValueError, match="consult=on requires helper agents"):
        Techniques(protocol="v2", consult="on").for_run(multi_agent=False, qa=True)
    with pytest.raises(ValueError, match="sweep=on requires a QA task"):
        Techniques(sweep="on").for_run(multi_agent=True, qa=False)
    with pytest.raises(ValueError, match="Unknown technique"):
        Techniques.from_flags(["unknown=off"])
    with pytest.raises(ValueError, match="Conflicting --tech values"):
        Techniques.from_flags(["sweep=on", "index=knowledge,sweep=off"])
    with pytest.raises(ValueError, match="Conflicting values for index"):
        Techniques(index="code").with_aliases(index_profile="knowledge")
    with pytest.raises(ValueError, match="recursive must be one of"):
        Techniques.from_flags(["recursive=invalid"])
    assert Techniques.from_flags(["recursive=on,resolve=off"]).to_dict() == {
        **Techniques().to_dict(), "recursive": "on", "resolve": "off",
    }


def test_solve_accepts_the_new_technique_flags(tmp_path, monkeypatch):
    selected = []
    monkeypatch.setattr(cli_solve, "_turn", lambda args, *_: selected.append(args.techniques) or 0)
    assert cli.main(["solve", "--workdir", str(tmp_path), "--mode", "qa", "--prompt", "Read.",
                     "--protocol", "v2", "--tech", "index=knowledge,recursive=on,resolve=on",
                     "--api-key-env", "ASES_TEST_UNUSED", "--upstream-base-url", "http://127.0.0.1:1/v1"]) == 0
    assert selected == [Techniques(index="knowledge", protocol="v2", recursive="on", resolve="on")]


def test_solve_split_alias_combines_with_recursive_and_resolve(tmp_path, monkeypatch):
    selected = []
    monkeypatch.setattr(cli_solve, "_turn", lambda args, *_: selected.append(args.techniques) or 0)
    common = ["solve", "--workdir", str(tmp_path), "--mode", "qa", "--prompt", "Read.", "--split", "question",
              "--protocol", "v2", "--api-key-env", "ASES_TEST_UNUSED", "--upstream-base-url", "http://127.0.0.1:1/v1"]
    assert cli.main([*common, "--tech", "index=knowledge,recursive=on,resolve=on"]) == 0
    assert selected == [Techniques(index="knowledge", protocol="v2", recursive="on", resolve="on", split="question")]
    assert Techniques.parse(selected[0].to_dict()) == selected[0]
    with pytest.raises(SystemExit, match="2"):
        cli.main([*common, "--tech", "split=static"])


def test_all_auto_result_rows_keep_legacy_bytes_and_resume(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pricing.py").write_text("def amount():\n    return 5\n", encoding="utf-8", newline="\n")
    task = Task("amount", "T2", 0, 0, "What is the amount?")
    ctx = RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), FakeClient([_action("answer", value=5)]), None)
    row = RunResult(task.id, "C", "C-amount-r0", True)
    run_agent(ctx, task, root, row)
    results = tmp_path / "results.jsonl"
    write_jsonl(results, [row])
    encoded = results.read_bytes()

    legacy = json.loads(encoded)
    legacy["meta"]["techniques"] = {"index": "code", "protocol": "v1", "consult": "off", "sweep": "off",
                                    "verify": "on", "global_view": "off"}
    write_jsonl(results, [legacy])
    assert results.read_bytes() == encoded
    for split in ("auto", "static"):
        selection = Techniques(split=split)
        for saved in ({}, {"techniques": {}}, {"techniques": {"split": "auto"}}):
            assert cli_run._same_techniques(saved, selection, [row.group], [task])
        with results.open("rb+") as stream:
            assert _completed(stream, selection, {task.id: task}, [row.group]) == {row.run_id}
    for selection in (Techniques(split="question"), Techniques(recursive="on"), Techniques(resolve="off")):
        with results.open("rb+") as stream, pytest.raises(ValueError, match="different techniques"):
            _completed(stream, selection, {task.id: task}, [row.group])
    assert results.read_bytes() == encoded and len(ctx.llm.calls) == 1


def test_small_sweep_runs_without_consult_tree_or_verification(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "checkout.py").write_text("def quote():\n    return 5\n", encoding="utf-8", newline="\n")
    (root / "rules.md").write_text("# Pricing\n## Rule\nReturn six.\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(root, llm=None, run_id="test", window=10_000, profile="knowledge")
    task = Task("audit", "T7", 0, 0, "Find the violations.")
    llm = FakeClient([
        _action("expand", node=idx.knowledge.tree.root),
        _action("consult", question=task.prompt),
        _action("sweep", question=task.prompt),
        ContextMessage("expert", "sweep", "finding", [Claim("c", "Returns five", ["sym:checkout.quote"],
                                                            "high", "read", "checkout.quote", "positive")]).to_json(),
        _action("read", address="sym:checkout.quote"),
        _action("board", op="verify", id="c000001", reason="Read the source"),
        _action("answer", value=["checkout.quote"]),
    ])
    selected = Techniques(protocol="v2", sweep="on", consult="off", verify="off", global_view="off")
    outcome = orchestrator.solve(task, root, llm=llm, pi=None, run_id="run", window=10_000,
                                 index=idx, techniques=selected, state_dir=tmp_path)
    assert outcome.answer == ["checkout.quote"]
    assert outcome.meta["techniques"] == {**selected.to_dict(), "index": "knowledge"}
    assert outcome.meta["unverified_items"] == ["checkout.quote"]
    board = json.loads((tmp_path / "board/run.json").read_text(encoding="utf-8"))
    assert (board["entries"][0]["status"], board["entries"][0]["item"]) == ("proposed", "checkout.quote")
    sys, user = [msg["content"] for msg in llm.calls[0]["messages"]]
    assert len(idx.regions) == 1 and "- sweep {" in sys and "- list_regions {" in sys
    assert all(tool not in sys for tool in ('- consult {', '- expand {', '"op": "verify"'))
    assert all(region.id in user for region in idx.regions)
    assert "rules.md" in user and "Knowledge map" not in user and "# BOARD" in user
    assert "unknown action 'expand'" in llm.calls[1]["messages"][1]["content"]
    assert "unknown action 'consult'" in llm.calls[2]["messages"][1]["content"]
    assert [call["run_id"] for call in llm.calls].count("run.expert") == 1
    assert "Verification is disabled" in llm.calls[-1]["messages"][1]["content"]


def test_disabled_sweep_stays_unavailable_above_automatic_threshold(tmp_path):
    graph = orchestrator.codegraph.build(tmp_path)
    idx = orchestrator.Index(graph, "Map", [Region(f"r{i}", [], 0) for i in range(13)],
                             orchestrator.Budgets.for_window(10_000))
    llm = FakeClient([_action("sweep", question="Scan"), _action("answer", value=1)])
    task = Task("number", "T2", 0, 0, "Trace the amount.")
    out = orchestrator.solve_qa(task, tmp_path, idx, llm=llm, run_id="run", window=10_000,
                                techniques=Techniques(sweep="off"))
    assert out.meta["techniques"]["sweep"] == "off"
    assert "- sweep {" not in llm.calls[0]["messages"][0]["content"]
    assert "unknown action 'sweep'" in llm.calls[-1]["messages"][1]["content"]


def test_code_index_for_synthdocs_keeps_direct_source_access(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "policy.md").write_text("# Policy\nContract says three.\n", encoding="utf-8", newline="\n")
    task = Task("mixed", "T8", 0, 0, "Get the contract rate.")
    llm = FakeClient([_action("list_files"), _action("read", address="policy.md#policy"), _action("answer", value=3)])
    ctx = RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), llm, None,
                     techniques=Techniques(index="code", protocol="v1"))
    row = RunResult(task.id, "C1", "C1-mixed-r0", None)
    run_agent(ctx, task, root, row)
    assert not row.error and row.answer_text.endswith("ANSWER=3")
    assert row.meta["techniques"] == Techniques("code", "v1", "off", "off", "off", "off").to_dict()
    assert "- read_file {" in llm.calls[0]["messages"][0]["content"]
    assert "Contract says three." in llm.calls[-1]["messages"][1]["content"]


def test_run_flags_aliases_and_resume_use_canonical_settings(tmp_path, monkeypatch, capsys):
    [task, *_] = make_tasks(42, 8_000)
    tasks, exp = tmp_path / "tasks.jsonl", tmp_path / "exp"
    write_jsonl(tasks, [task])
    llm = FakeClient([_action("answer", value=task.meta["violations"])])
    monkeypatch.setattr(cli_run, "ProxyClient", lambda **_: llm)
    common = ["run", "--tasks", str(tasks), "--exp", str(exp), "--groups", "C", "--proxy-port", "12345",
              "--tech", "consult=off,verify=off", "--tech", "global_view=off"]
    assert cli.main([*common, "--protocol", "v1", "--index-profile", "knowledge"]) == 0
    saved = json.loads((exp / "exp.json").read_text(encoding="utf-8"))["techniques"]
    assert saved == Techniques("knowledge", "v1", "off", "auto", "off", "off").to_dict()
    [row] = read_results(exp / "results.jsonl")
    assert row.success and row.meta["techniques"] == {**saved, "sweep": "off"}
    assert cli.main([*common, "--tech", "protocol=v1,index=knowledge"]) == 0
    with pytest.raises(SystemExit, match="2"):
        cli.main([*common, "--tech", "protocol=v2,index=knowledge"])
    assert "different techniques" in capsys.readouterr().err and len(llm.calls) == 1
    context = RunContext(exp, Ledger(exp / "ledger.jsonl"), llm, None)
    with pytest.raises(ValueError, match="different techniques"):
        run_many(["C"], [task], context, results_path=exp / "results.jsonl")


@pytest.mark.parametrize("protocol", ["v1", "v2"])
def test_compare_uses_techniques_object_with_java_knowledge_index(tmp_path, monkeypatch, protocol):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "notes.md").write_text("# Rules\nFive.\n", encoding="utf-8", newline="\n")
    (repo / "Calc.java").write_bytes(
        b"package demo;\r\nclass Calc {\r\n    int value() { return 5; }\r\n}\r\n"
    )
    spec = CompareSpec.parse({"repo": str(repo), "mode": "qa", "prompt": "What do the notes say?", "groups": "C",
                              "techniques": {"index": "knowledge", "protocol": protocol, "global_view": "off",
                                             "consult": "off", "verify": "off"}})
    gateway = SimpleNamespace(server_port=12345, serve_forever=lambda **kw: None, shutdown=lambda: None)
    monkeypatch.setattr(engine, "make_server", lambda *args, **kwargs: nullcontext(gateway))
    llm = FakeClient([_action("read", address="sym:demo.Calc.value"), _action("read", address="notes.md#rules"),
                      _action("answer", value="Five.")])
    monkeypatch.setattr(engine, "ProxyClient", lambda **_: llm)
    job = ComparisonJob(spec, tmp_path / "job", runtime=CompareRuntime(api_key="test-placeholder"))
    assert job.run()["status"] == "completed"
    [row] = read_results(job.path / "results.jsonl")
    assert row.answer_text == "Five."
    assert row.meta["techniques"] == Techniques("knowledge", protocol, "off", "off", "off", "off").to_dict()
    system, user = [msg["content"] for msg in llm.calls[0]["messages"]]
    assert "Java source" in system and "- expand {" not in system and "- consult {" not in system
    assert "notes.md" in user and "Knowledge map" not in user
    assert ("# BOARD" in user) == (protocol == "v2")
    assert "3|     int value() { return 5; }" in llm.calls[1]["messages"][1]["content"]
    assert "Five." in llm.calls[2]["messages"][1]["content"]
    assert "Calc.java:3-3" in (job.path / "handoffs" / f"{row.run_id}.jsonl").read_text(encoding="utf-8")
