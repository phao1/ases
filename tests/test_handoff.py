import json
import shutil
from pathlib import Path

import pytest

from ases.agents.pi import AgentResult
from ases.bench import runners
from ases.bench.fidelity import logged_stages
from ases.bench.fidelity_code import CodeItems
from ases.bench.runners import RunContext, run_one
from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.experts import SWEEP_SYSTEM
from ases.core.handoff import Address, Claim, HandoffRecorder, read_events
from ases.core.handoff_context import FINAL_CONTEXT
from ases.core.sweep import LEAD_SYSTEM, sweep
from ases.gateway.client import FakeClient
from ases.index import codegraph
from ases.index.partition import Region
from ases.ledger import Ledger


def action(name: str, pad: str = "", **args) -> str:
    return json.dumps({"action": name, "scratchpad": pad, "args": args})


def test_scripted_sweep_records_visibility_claims_and_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "1")
    shop = tmp_path / "shop"
    shop.mkdir()
    confirmed, dropped, unverified, false = [f"shop.audit.{name}" for name in
                                             ("confirmed", "dropped", "unverified", "normal")]
    audit = "\n\n\n".join(f"def {name}():\n    return {i}" for i, name in
                        enumerate(("confirmed", "dropped", "unverified", "normal"), 1))
    (shop / "audit.py").write_text(audit + "\n", encoding="utf-8", newline="\n")
    (shop / "big.py").write_text("# " + "oversized " * 3500, encoding="utf-8", newline="\n")
    regions = [Region("r0", ["shop/audit.py", "shop/big.py"], 100)]
    for i in range(1, 13):
        (shop / f"other{i}.py").write_text(f"VALUE = {i}\n", encoding="utf-8", newline="\n")
        regions.append(Region(f"r{i}", [f"shop/other{i}.py"], 5))
    graph = codegraph.build(tmp_path)
    idx = orchestrator.Index(graph, "map", regions, orchestrator.Budgets(2, 220, 700, 3000, 5000))
    patches = [{"file": "shop/audit.py", "old": f"def {name}():\n    return 0\n",
                "new": f"def {name}():\n    return {number}\n"}
               for number, name in enumerate(("confirmed", "dropped", "unverified"), 1)]
    task = Task("audit", "T6", 1, 0, "Find the violations.",
                meta={"violations": [confirmed, dropped, unverified], "patch": patches})

    def respond(messages):
        system, user = (message["content"] for message in messages)
        if system == SWEEP_SYSTEM:
            if user.startswith("### shop/audit.py\n"):
                return json.dumps({"candidates": [
                    {"candidate": confirmed, "evidence": ["shop/audit.py:2"]},
                    {"candidate": dropped, "evidence": ["shop/audit.py:6 " + "long evidence " * 120]},
                    {"candidate": unverified, "evidence": ["shop/audit.py:10"]},
                    {"candidate": false, "evidence": ["shop/audit.py:14"]},
                ]})
            return '{"answer": "no findings", "evidence": []}'
        if system == LEAD_SYSTEM:
            return json.dumps({"keep": [confirmed, unverified, false], "drop": [{"candidate": dropped}]})
        if "# Step 1." in user:
            return action("sweep", question="Check the code")
        if "# Step 2." in user:
            return action("read_symbol", symbol=confirmed)
        return action("answer", value=[confirmed, unverified, false])

    path = tmp_path / "handoffs" / "C-audit-r0.jsonl"
    clients = [FakeClient(responder=respond), FakeClient(responder=respond)]
    without = orchestrator.solve_qa(task, tmp_path, idx, llm=clients[0], run_id=path.stem, window=10000)
    assert not path.exists()
    with_log = orchestrator.solve_qa(task, tmp_path, idx, llm=clients[1], run_id=path.stem, window=10000,
                                     recorder=HandoffRecorder(path, path.stem))
    assert without == with_log and clients[0].calls == clients[1].calls

    events = read_events(path)
    load = next(event for event in events if event.dst == "expert:r0" and event.kind == "load")
    assert load.call_run_id == path.stem + ".expert"
    assert list(map(str, load.addresses)) == ["shop/audit.py:1-14"]
    assert load.unseen == (Address("shop/big.py"),)
    assert any(event.src == "index:map" and event.addresses == (Address("map"),) for event in events)
    expert = next(event for event in events if event.src == "expert:r0" and event.kind == "claim")
    lead = next(event for event in events if event.src == "lead")
    union = next(event for event in events if event.src == "sweep")
    verification = next(event for event in events if event.src == "tool:read_symbol")
    assert {claim.item for claim in expert.claims} == {confirmed, dropped, unverified, false}
    assert lead.claims == (Claim(dropped, (Address("shop/audit.py", 6, 6),), "dropped"),)
    assert {claim.item for claim in union.claims if claim.verdict == "retained"} == {confirmed, unverified, false}
    assert verification.ts > expert.ts and verification.addresses == (
        Address.symbol(confirmed), Address("shop/audit.py", 1, 2),
    )
    assert "long evidence" not in path.read_text(encoding="utf-8")
    assert events[-1].kind == "answer" and events[-2].dst == FINAL_CONTEXT
    stages = logged_stages(CodeItems(task, graph), events)
    assert stages.visible == stages.surfaced == {confirmed, dropped, unverified}
    assert stages.retained == stages.final == {confirmed, unverified}
    assert stages.extras == stages.false_claims == {"normal"}
    assert stages.unverified == {unverified, "normal"}


def test_normal_expert_claim_can_fall_out_of_final_context(tmp_path):
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "audit.py").write_text("def invalid():\n    return 42\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T6", 1, 0, "Find the violation.", meta={"violations": ["audit.invalid"]})
    client = FakeClient([
        action("ask_region", region="r0", question="Find the violation"),
        '{"answer":"audit.invalid","evidence":["shop/audit.py:2"]}',
        action("calc", expr="1+1"), action("calc", expr="2+2"), action("answer", value=[]),
    ])
    recorder = HandoffRecorder(tmp_path / "run.jsonl", "run")
    orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="run", window=10000, recorder=recorder)
    stages = logged_stages(CodeItems(task, codegraph.build(tmp_path)), read_events(recorder.path))
    assert stages.surfaced == {"shop.audit.invalid"}
    assert stages.retained == stages.final == set()


def test_sweep_records_candidate_omitted_by_observation_budget(tmp_path):
    (tmp_path / "m.py").write_text("def finding():\n    return 1\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000)
    candidate = {"candidate": "m.finding", "evidence": ["m.py:2"]}
    client = FakeClient(responder=lambda messages: (
        json.dumps({"candidates": [candidate]}) if messages[0]["content"] == SWEEP_SYSTEM
        else '{"keep":["m.finding"],"drop":[]}'
    ))
    recorder = HandoffRecorder(tmp_path / "run.jsonl", "run")
    result = sweep(idx, tmp_path, "Find candidates", llm=client, run_id="run",
                   window=10000, observation_budget=13, recorder=recorder)
    assert "m.finding" not in result.text
    assert read_events(recorder.path)[-1].claims == (Claim("m.finding", (Address("m.py", 2, 2),), "omitted"),)


def test_worker_and_file_tools_record_addresses(tmp_path):
    source = tmp_path / "rules.py"
    source.write_text("def value():\n    return 1\n", encoding="utf-8", newline="\n")

    class Worker:
        def run(self, workdir, prompt, cfg, *, run_id):
            source.write_text("def value():\n    return 2\n", encoding="utf-8", newline="\n")
            return AgentResult("Changed rules.value.", 0, 0, tmp_path / "worker.log", False)

    client = FakeClient([
        action("read_file", file="rules.py", start_line=2, end_line=2), action("grep", pattern="return"),
        action("delegate", file="rules.py", instruction="Return 2"), action("done", summary="Changed rules.value."),
    ])
    task = Task("edit", "U1", 1, 0, "Update rules.value.")
    recorder = HandoffRecorder(tmp_path / "run.jsonl", "run")
    outcome = orchestrator.solve(task, tmp_path, llm=client, pi=Worker(), run_id="run", window=10000,
                                 standalone=True, recorder=recorder)
    assert outcome.answer_text == "Changed rules.value."
    events = read_events(recorder.path)
    tools = {event.src: event.addresses for event in events if event.src.startswith("tool:")}
    assert tools == {"tool:read_file": (Address("rules.py", 2, 2),), "tool:grep": (Address("rules.py", 2, 2),)}
    worker_events = [event for event in events if event.call_run_id == "run.w1"]
    assert [event.kind for event in worker_events] == ["query", "claim"]
    assert worker_events[0].dst == worker_events[1].src == "worker:1"
    assert worker_events[1].claims[0].evidence == (Address("rules.py", 1, 2),)


@pytest.mark.parametrize("group", ["C", "C1"])
def test_runner_truncates_handoffs_on_retry(tmp_path, monkeypatch, group):
    def prepare(task: Task, workdir: Path) -> None:
        workdir.mkdir(parents=True)
        (workdir / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")

    monkeypatch.setattr(runners, "prepare_workdir", prepare)
    monkeypatch.setattr(runners, "cleanup", shutil.rmtree)
    task = Task("example", "T2", 1, 0, "What does f return?", answer=1)
    client = FakeClient([action("answer", value=1), action("answer", value=2)])
    ctx = RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), client, None, record_handoffs=True)
    first = run_one(group, task, ctx)
    latest = run_one(group, task, ctx)
    events = read_events(tmp_path / "handoffs" / f"{latest.run_id}.jsonl")
    assert first.success and not latest.success
    assert latest.meta["attempt_start"] == ctx.ledger.attempt_start(latest.run_id)
    assert all(event.ts >= latest.meta["attempt_start"] for event in events)
    assert [claim.item for event in events if event.kind == "answer" for claim in event.claims] == ["2"]


def test_recorder_caps_claims_and_serializes_addresses(tmp_path):
    recorder = HandoffRecorder(tmp_path / "events.jsonl", "run")
    cite = Address.parse("doc.txt:6-7")
    recorder.record("claim", step=1, src="reader", dst="writer",
                    claims=[Claim("a" * 500, (cite, cite))])
    data = json.loads(recorder.path.read_text(encoding="utf-8"))
    assert data["claims"] == [{"item": "a" * 300, "evidence": ["doc.txt:6-7"]}]
