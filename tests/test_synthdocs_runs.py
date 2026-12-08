import json

import pytest

from ases import tokens
from ases.agents.pi import AgentResult
from ases.agents.rlm import LocalRepl, RLMRunner
from ases.bench import fidelity
from ases.bench.report import build_report
from ases.bench.runners import RunContext, run_many, run_one
from ases.bench.schema import write_jsonl
from ases.bench.synthdocs import make_tasks
from ases.core.handoff import read_events
from ases.core.messages import Claim, ContextMessage
from ases.gateway.client import FakeClient
from ases.knowledge.address import Address
from ases.ledger import Ledger


def _messages(claims):
    return ContextMessage("test", "test", "finding", claims).to_json()


def _action(action, **args):
    return json.dumps({"action": action, "args": args})


def _file_for(addr):
    address = Address.parse(addr)
    return address.symbol.rpartition(".")[0].replace(".", "/") + ".py" if address.kind == "symbol" else address.path


def _t7_response(task, system, prompt):
    truth = task.meta["truth_items"]
    if system.startswith("Reduce audit candidates"):
        rows = json.loads(prompt)
        assert {entry["candidate"] for entry in rows} == set(task.meta["violations"])
        for row in rows:
            index = next(i for i, item in enumerate(truth) if item["item"] == row["candidate"])
            assert row["rule_ids"] == [f"RULE-{index}"]
            assert truth[index]["addresses"][1] in row["evidence"]
        return json.dumps({"keep": [row["candidate"] for row in rows], "drop": []})
    if "# Source\n" in prompt and system.startswith("You are a read-only region expert"):
        prior, _, source = prompt.partition("# Source\n")
        claims = []
        for i, item in enumerate(truth):
            primary, rule, *_ = item["addresses"]
            rule_id = f"RULE-{i}"
            if "# Round 1 ask" in prior and f"### {rule}\n" in source:
                claims.append(Claim(rule_id, f"The active rule {rule_id} governs the implemented checkout.",
                                    [rule], "high", "read", rule_ids=(rule_id,)))
            if "# Round 2 ask" in prior and f"### {_file_for(primary)}\n" in source:
                assert rule in prior and rule_id in prior
                claims.append(Claim(rule_id, f"The deployed behaviour breaks {rule_id}.", [primary],
                                    "high", "read", item["item"], "positive", (rule_id,)))
        return _messages(claims)
    assert "- consult {" in system
    if "# Step 1." in prompt:
        return _action("consult", question=task.prompt)
    assert all(item in prompt for item in task.meta["violations"])
    assert "Consult completed 2/2 expert rounds" in prompt
    return _action("answer", value=task.meta["violations"])


def _t8_response(task, system, prompt):
    truth = task.meta["truth_items"]
    profile = task.meta["input"]["profile"]
    route = truth[0]["item"]
    if "# Source\n" in prompt and system.startswith("You are a read-only region expert"):
        prior, _, source = prompt.partition("# Source\n")
        if "# Round 1 ask" in prior and f"### {route}\n" in source:
            assert profile in source
            return _messages([Claim("route", f"The contract maps portal profile {profile} to its market and tier.",
                                    [route], "high", "read")])
        settings = [item["item"] for item in truth if item["item"].startswith("key:")]
        if "# Round 2 ask" in prior and f"### {_file_for(settings[0])}\n" in source:
            assert route in prior and "# Premises from round 1" in prior
            return _messages([Claim("deploy", "These are the active checkout settings for the identified profile.",
                                    [route, *settings], "high", "read")])
        code = [item["addresses"][0] for item in truth if item["addresses"][0].startswith("sym:")]
        if "# Round 3 ask" in prior and f"### {_file_for(code[0])}\n" in source:
            assert all(address in prior for address in [route, *settings])
            return _messages([Claim("quote", f"The effective quote is {task.answer} cents.",
                                    [route, *settings, *code], "high", "inferred")])
        return _messages([])
    assert "- consult {" in system
    if "# Step 1." in prompt:
        return _action("consult", question=task.prompt, rounds=[
            {"scope": "docs", "ask": "Which market, tier and offer does this profile use?"},
            {"scope": "config", "ask": "Which rates and settings apply to the profile?"},
            {"scope": "code", "ask": "Trace the pricing implementation with these settings."},
        ])
    assert f"effective quote is {task.answer} cents" in prompt
    return _action("answer", value=task.answer, derivation="I followed the addressed checkout derivation.")


def test_synthdocs_group_c_end_to_end_and_fidelity(tmp_path):
    tasks = make_tasks(23, 8_000)
    audit = next(task for task in tasks if task.type == "T7")
    quote = next(task for task in tasks if task.type == "T8" and task.k == 8)
    exp = tmp_path / "exp"
    rows = []
    for task, handler in [(audit, _t7_response), (quote, _t8_response)]:
        fake = FakeClient(responder=lambda messages: handler(task, messages[0]["content"], messages[-1]["content"]))
        ctx = RunContext(exp, Ledger(exp / "ledger.jsonl"), fake, None, small_window=12_000,
                         record_handoffs=True, keep_workdirs=True)
        row = run_one("C", task, ctx)
        assert row.success, (row.error, row.answer_text, row.meta)
        assert row.meta["index_profile"] == "knowledge" and row.meta["protocol"] == "v2"
        assert [step["action"] for step in row.meta["trace"]] == ["consult", "answer"]
        assert (exp / "board" / f"{row.run_id}.json").is_file()
        events = read_events(exp / "handoffs" / f"{row.run_id}.jsonl")
        assert any(event.kind == "load" and event.call_run_id == row.run_id + ".consult" for event in events)
        assert len(fake.calls) > 3
        for call in fake.calls:
            assert sum(tokens.estimate(m["content"]) for m in call["messages"]) + call["max_tokens"] <= 12_000
        rows.append(row)
    task_path = exp / "tasks.jsonl"
    write_jsonl(task_path, [audit, quote])
    write_jsonl(exp / "results.jsonl", rows)
    (exp / "exp.json").write_text(json.dumps({"tasks": task_path.name}), encoding="utf-8", newline="\n")
    report = fidelity.analyze(exp)
    for task, row in zip((audit, quote), rows, strict=True):
        run = report["runs"][row.run_id]
        assert {item["item"] for item in run["items"]} == {item["item"] for item in task.meta["truth_items"]}
        assert all(item["addresses"] and item["s1"] and item["s2"] and item["s4"] for item in run["items"])
        assert run["funnel"]["s3"] > 0
        assert run["mode"] == "handoff"
    markdown = build_report([audit, quote], rows, n_boot=10)
    assert all(f"| C | {kind} | 1 | 100.0%" in markdown for kind in ("T7", "T8"))


@pytest.mark.parametrize("kind", ("T7", "T8"))
def test_synthdocs_baseline_groups_receive_all_source_kinds(tmp_path, kind):
    task = next(task for task in make_tasks(95, 7_000) if task.type == kind)
    value = json.dumps(task.meta["violations"] if kind == "T7" else task.answer)
    final = f"ANSWER={value}"

    class Pi:
        def run(self, workdir, prompt, cfg, *, run_id):
            assert cfg.tools == "read,grep,find,ls"
            assert all(any((workdir / folder).iterdir()) for folder in ("shop", "docs", "config"))
            return AgentResult(final, 0, 0, workdir / "pi.log", False)

    def respond(messages):
        user = messages[-1]["content"]
        if user.startswith("### "):
            assert all(f"### {folder}/" in user for folder in ("shop", "docs", "config"))
            return final
        if messages[0]["content"].startswith("You are the orchestrator"):
            assert "- consult {" not in messages[0]["content"]
            assert "# BOARD" in user and "Knowledge map" in user
            return _action("answer", value=json.loads(value))
        if "all three source kinds" in user:
            return f"FINAL({value})"
        return ('```repl\nif all(any(path.startswith(folder) for path in context) '
                'for folder in ("docs/", "config/", "shop/")):\n    print("all three source kinds")\n```')

    fake = FakeClient(responder=respond)
    ctx = RunContext(tmp_path / "exp", Ledger(tmp_path / "ledger.jsonl"), fake, Pi(), small_window=8_000,
                     big_window=24_000, keep_workdirs=True, rlm=RLMRunner(repl=LocalRepl()))
    groups = ["A", "B", "B0", "C1", "R"]
    path = ctx.exp_dir / "results.jsonl"
    rows = run_many(groups, [task], ctx, concurrency=1, results_path=path)
    assert [row.group for row in rows] == groups
    for row in rows:
        assert row.success, (row.group, row.error, row.answer_text)
    calls = len(fake.calls)
    assert run_many(groups, [task], ctx, concurrency=1, results_path=path) == []
    assert len(fake.calls) == calls
