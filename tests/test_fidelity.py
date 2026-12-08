import io
import json
import tarfile

import pytest

from ases.bench.fidelity import _Attempt, _items_report, _whole_prompt, classify_loss
from ases.bench.fidelity_code import CodeItems, trace_addresses
from ases.bench.fidelity_pi import archive_transcripts
from ases.bench.schema import RunResult, Task, write_jsonl
from ases.bench.synth.tasks import make_tasks
from ases.cli import main
from ases.core import orchestrator
from ases.core.handoff import Address, Claim, HandoffRecorder
from ases.core.messages import Claim as MessageClaim
from ases.core.messages import ContextMessage
from ases.gateway.client import FakeClient
from ases.index import codegraph
from ases.ledger import Ledger


@pytest.mark.parametrize(("stages", "loss"), [
    ((False, False, False, False), "never_visible"),
    ((True, False, False, False), "visible_not_surfaced"),
    ((True, True, False, False), "handoff_loss"),
    ((True, True, True, False), "retained_not_final"),
    ((True, None, None, False), "unknown"),
    ((False, False, False, True), None),
])
def test_loss_classification(stages, loss):
    assert classify_loss(*stages) == loss


def test_b0_classifies_audit_items_and_uses_mutated_lines(tmp_path):
    (tmp_path / "audit.py").write_text(
        "def one():\n    return 1\n\ndef two():\n    return 2\n\ndef three():\n    return 3\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T6", 1, 0, "Find the violations.", meta={
        "violations": ["audit.one", "audit.two", "audit.three"],
        "patch": [{"file": "audit.py", "old": "def two():\n    return 20\n",
                   "new": "def two():\n    return 2\n"}],
    })
    items = CodeItems(task, codegraph.build(tmp_path))
    item = items.by_name["audit.two"]
    assert item.primary == Address("audit.py", 5, 5)
    assert not items.loaded(item, [Address.symbol("audit.two"), Address("audit.py", 4, 4)])
    assert items.loaded(item, [Address("audit.py", 5, 5)])

    row = RunResult(task.id, "B0", "B0-audit-r0", False,
                    answer_text="I found audit.one and audit.two.\nANSWER=audit.one")
    report = _items_report(items, _whole_prompt(items, row))
    assert [part["loss"] for part in report] == [None, "retained_not_final", "visible_not_surfaced"]


def test_audit_distinguishes_a_class_violation_from_examples_under_review(tmp_path):
    (tmp_path / "audit.py").write_text(
        "class BadLimit:\n    def allows(self):\n        return False\n"
        "def example():\n    return 1\ndef wrong():\n    return 2\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T6", 1, 0, "Find the violations.", meta={"violations": ["audit.BadLimit"]})
    items = CodeItems(task, codegraph.build(tmp_path))
    text = ("I'll scan for anomalies. Let me check audit.example. audit.BadLimit.allows returns False. "
            "Deviation. Candidate: audit.wrong.")
    assert items.prose(text) == ({"audit.BadLimit"}, {"wrong"})
    assert items.final("ANSWER=audit.BadLimit.allows") == (set(), {"allows"})


def test_real_mutation_truth_uses_span_and_unique_dotted_suffix(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("class C:\n    def run(self):\n        return False\n", encoding="utf-8", newline="\n")
    task = Task("real", "R6", 1, 0, "Locate the mutated function.", meta={
        "mutations": [{"function": "pkg.a.C.run", "file": "pkg/a.py", "line": 3}],
        "patch": [{"file": "pkg/a.py", "old": "        return True\n", "new": "        return False\n"}],
    })
    items = CodeItems(task, codegraph.build(tmp_path))
    item = items.by_name["pkg.a.C.run"]
    assert item.addresses == (Address("pkg/a.py", 2, 3), Address.symbol("pkg.a.C.run"))
    assert item.primary == Address("pkg/a.py", 3, 3)
    assert items.final("ANSWER=C.run, other.fake") == ({"pkg.a.C.run"}, {"other.fake"})
    assert items.final("ANSWER=run") == (set(), {"run"})


def test_t2_false_hops_exclude_constants_and_arithmetic(tmp_path):
    (tmp_path / "rules.py").write_text(
        "RATE = 2\ndef entry():\n    return step()\n"
        "def step():\n    return RATE\ndef other():\n    return 0\n", encoding="utf-8", newline="\n")
    task = Task("chain", "T2", 1, 0, "Follow the chain.", meta={
        "chain": {"entry": "rules.entry", "steps": ["rules.step"], "files": ["rules.py"]},
    })
    items = CodeItems(task, codegraph.build(tmp_path))
    assert items.final("rules.entry → rules.other → rules.step.\n"
                       "rules.RATE = 2 → amount = 4.\nANSWER=4") == (
        {"rules.entry", "rules.step"}, {"rules.other"},
    )


def test_trace_reads_only_regions_and_source_hits(tmp_path):
    for name in ("entry", "first", "second", "last"):
        (tmp_path / f"{name}.py").write_text(f"def {name}():\n    return '{name}'\n# " + "x" * 14000, encoding="utf-8", newline="\n")
    graph = codegraph.build(tmp_path)
    trace = [
        {"action": "ask_region", "args": {"region": "r1"}},
        {"action": "read_symbol", "args": {"symbol": "entry.entry"}},
        {"action": "grep", "args": {"pattern": "return 'second'"}},
    ]
    addresses = trace_addresses(trace, graph, 10000)
    assert {str(address) for address in addresses} == {
        "entry.py:1-2", "first.py:1-3", "symbol:entry.entry", "second.py:2-2",
    }
    sweep = trace_addresses([{"action": "sweep"}], graph, 10000)
    assert {address.location for address in sweep} == set(graph.files)


def test_fidelity_cli_rebuilds_repo_and_uses_latest_non_infra_attempt(tmp_path):
    [task, *_] = make_tasks(1001, 8000, tmp_path / "generated")
    exp, out = tmp_path / "exp", tmp_path / "out"
    write_jsonl(exp / "tasks.jsonl", [task])
    (exp / "exp.json").write_text(json.dumps({"tasks": "tasks.jsonl", "small_window": 10000}), encoding="utf-8", newline="\n")
    run_id = f"C-{task.id}-r0"
    entry = "shop." + task.meta["chain"]["entry"]
    write_jsonl(exp / "results.jsonl", [
        RunResult(task.id, "C", run_id, False, "no response",
                  meta={"trace": [{"action": "sweep"}]}),
        RunResult(task.id, "C", run_id, True, f"{entry}\nANSWER={task.answer}",
                  meta={"trace": [{"action": "read_symbol", "args": {"symbol": entry}}]}),
        RunResult(task.id, "C", run_id, False, error="infra: upstream 402"),
        RunResult(task.id, "B0", f"B0-{task.id}-r0", False, error="infra: upstream 402"),
    ])
    assert main(["fidelity", "--exp", str(exp), "--out", str(out)]) == 0
    report = json.loads((out / "fidelity.json").read_text(encoding="utf-8"))
    assert set(report["runs"]) == {run_id}
    assert report["infra_attempts"] == 2
    assert report["infra_excluded"] == [f"B0-{task.id}-r0"]
    run = report["runs"][run_id]
    assert run["mode"] == "trace"
    # The graded-correct T2 answer delivers every hop, even though only the entry is named.
    assert run["funnel"] == {"s1": 1, "s2": None, "s3": None, "s4": 3}
    assert run["items"][0]["item"] == entry
    assert run["items"][0]["addresses"][1] == f"symbol:{entry}"
    assert "ASES（C）" in (out / "fidelity.md").read_text(encoding="utf-8")
    assert not (exp / "work").exists()


def test_attempt_rejects_handoff_file_written_by_a_later_retry(tmp_path):
    run_id = "C-audit-r0"
    row = RunResult("audit", "C", run_id, True, meta={"attempt_start": 5.0})
    ledger = Ledger(tmp_path / "ledger.jsonl")
    ledger.set_attempt_start(run_id, 10.0)
    recorder = HandoffRecorder(tmp_path / "handoffs" / f"{run_id}.jsonl", run_id)
    recorder.record("answer", ts=11.0, step=1, src="orchestrator", dst="user",
                    claims=[Claim("audit.new")])
    assert not _Attempt(tmp_path, run_id, row, False, 2).handoffs()
    row.meta["attempt_start"] = 10.0
    assert _Attempt(tmp_path, run_id, row, True, 2).handoffs()[0].claims == (Claim("audit.new"),)


def test_fidelity_reports_v1_and_v2_losses_and_uses_the_v2_answer_gate(tmp_path):
    task = Task("audit", "T6", 0, 0, "Find both candidates.", meta={"violations": ["audit.one", "audit.two"]})
    write_jsonl(tmp_path / "tasks.jsonl", [task])
    (tmp_path / "exp.json").write_text(json.dumps({"tasks": "tasks.jsonl", "small_window": 10_000}), encoding="utf-8", newline="\n")
    rows = []
    run_id = "C-audit-r0"
    for rep, protocol in enumerate(("v1", "v2")):
        origin = tmp_path / protocol
        checkout = origin / "work" / run_id
        checkout.mkdir(parents=True)
        (checkout / "audit.py").write_text("def one():\n    return 1\n\ndef two():\n    return 2\n", encoding="utf-8", newline="\n")
        idx = orchestrator.build_index(checkout, llm=None, run_id=run_id, window=10_000)
        claims = [MessageClaim(item, "Candidate", [f"sym:{item}"], "high", "read", item, "positive")
                  for item in task.meta["violations"]]
        expert = (ContextMessage("expert", "orchestrator", "finding", claims).to_json() if rep else
                  json.dumps({"answer": "audit.one, audit.two", "evidence": ["audit.py:1-5"],
                              "outside_dependencies": []}))
        llm = FakeClient(replies=[
            json.dumps({"action": "ask_region", "region": idx.regions[0].id, "question": "What stands out?"}),
            expert, '{"action":"calc","expr":"1"}', '{"action":"calc","expr":"2"}',
            *(['{"action":"read_symbol","symbol":"audit.one"}'] if rep else []),
            json.dumps({"action": "answer", "value": ["audit.one"] if rep else []}),
        ])
        recorder = HandoffRecorder(origin / "handoffs" / f"{run_id}.jsonl", run_id)
        result = orchestrator.solve_qa(task, checkout, idx, llm=llm, run_id=run_id, window=10_000,
                                       protocol=protocol, state_dir=origin, recorder=recorder)
        if protocol == "v2":
            result.meta.update(conflicts={"found": 1, "resolved": 0, "undecided": 1},
                               verification={"checked": 0, "kept": 1, "dropped": 1, "unverified": 1})
        rows.append(RunResult(task.id, "C", run_id, False, result.answer_text,
                              meta={**result.meta, "source_exp": str(origin)}))
    write_jsonl(tmp_path / "results.jsonl", rows)

    assert main(["fidelity", "--exp", str(tmp_path)]) == 0
    report = json.loads((tmp_path / "fidelity.json").read_text(encoding="utf-8"))
    one, two = (report["runs"][f"{protocol}:{run_id}"] for protocol in ("v1", "v2"))
    assert one["protocol"] == "v1" and one["funnel"] == {"s1": 2, "s2": 2, "s3": 0, "s4": 0}
    assert two["protocol"] == "v2" and two["funnel"] == {"s1": 2, "s2": 2, "s3": 2, "s4": 1}
    assert two["unverified_items"] == ["audit.one"]
    assert "conflicts" not in one and "verification" not in one
    assert two["conflicts"] == {"found": 1, "resolved": 0, "undecided": 1}
    assert report["groups"]["C"]["verification"] == {"checked": 0, "kept": 1, "dropped": 1, "unverified": 1}
    assert report["by_protocol"]["v1"]["losses"]["handoff_loss"] == 2
    assert report["by_protocol"]["v2"]["groups"]["C"]["losses"]["retained_not_final"] == 1
    assert "| v2 | C | T6 |" in (tmp_path / "fidelity.md").read_text(encoding="utf-8")
    assert "| C | 1 / 0 / 1 | 0 / 1 / 1 / 1 |" in (tmp_path / "fidelity.md").read_text(encoding="utf-8")


def _assistant(text):
    return {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def _tool(tool, call_id, args, returned, *, error=False):
    return [
        {"type": "tool_execution_start", "toolName": tool, "toolCallId": call_id, "args": args},
        {"type": "tool_execution_end", "toolName": tool, "toolCallId": call_id, "isError": error,
         "result": {"content": [{"type": "text", "text": returned}]}},
    ]


def test_stream_pi_archive_with_scoped_grep_paged_reads_and_retries(tmp_path):
    run_id = "A-fixture-r0"
    members = {"early": [
        _assistant("Candidate: shop.a.one"),
        *_tool("read", "read-1", {"path": "/work/shop/a.py", "offset": 10, "limit": 5},
               "one\ntwo\n\n[2 more lines in file. Use offset=12 to continue.]"),
        *_tool("grep", "grep-1", {"path": "/work/shop"}, "a.py:7: hit\na.py-8- context\n(a summary)"),
        *_tool("read", "read-2", {"path": "shop/skipped.py"}, "Could not read", error=True),
        _assistant("ANSWER=shop.a.one"),
    ], "later": [_assistant("ANSWER=shop.b.two")]}
    archive_path = tmp_path / "pi-logs.tgz"
    with tarfile.open(archive_path, "w:gz") as archive:
        for index, (name, events) in enumerate(members.items(), 1):
            files = {
                f"pi/pi-{name}/agent.log": "\n".join(json.dumps(event) for event in events),
                f"pi/pi-{name}/home/pi/models.json": json.dumps({"providers": {"sca": {
                    "baseUrl": f"http://127.0.0.1:18080/r/{run_id}/w/10000/v1",
                }}}),
            }
            for filename, content in files.items():
                data = content.encode()
                info = tarfile.TarInfo(filename)
                info.size, info.mtime = len(data), index
                archive.addfile(info, io.BytesIO(data))

    transcripts = list(archive_transcripts(archive_path))
    assert [log.run_id for log in transcripts] == [run_id, run_id]
    row = RunResult("fixture", "A", run_id, True, "ANSWER=shop.a.one")
    attempt = _Attempt(tmp_path, run_id, row, False, 2)
    log = attempt.transcript(transcripts)
    assert log.directory == "pi-early"
    assert log.assistant == ("Candidate: shop.a.one", "ANSWER=shop.a.one")
    assert log.addresses == {Address("shop/a.py", 10, 11), Address("shop/a.py", 7, 7),
                             Address("shop/a.py", 8, 8)}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["pi-logs.tgz"]
