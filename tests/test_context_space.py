"""Offline context-address regression and a paired D4/D6 replay."""

import json

import pytest

from ases import cli, tokens
from ases.cli_solve import Turn, _with_history
from ases.context import Archive, ContextAddress, ContextSpace, page_text, references
from ases.core import orchestrator as orch
from ases.core.edit_history import ReadHistory
from ases.core.handoff import Address as Span
from ases.core.handoff_context import PromptView
from ases.core.protocol_run import ProtocolRun, ToolResult
from ases.core.trace import TraceRecorder
from ases.core.working_set import WorkingSet
from ases.gateway.client import FakeClient
from ases.knowledge.address import Address


def test_canonical_addresses_and_project_dependencies():
    for kind in ("user", "agent", "skill", "memory", "think", "cache", "summary"):
        a = ContextAddress(kind, "x/中文@1.2#%")
        assert ContextAddress.parse(str(a)) == a
        with pytest.raises(ValueError):
            Address.parse(str(a))
    for value in ("ctx:think#", "ctx:obs#%zz", "ctx:file#1", "file:x", "ctx:user#%61"):
        with pytest.raises(ValueError):
            ContextAddress.parse(value)
    refs = references("foo.py:L4-9 sym:a.f ctx:obs#4 api:a.yaml#run log:t.log#L1-L2")
    assert {a.kind for a in refs} == {"lines", "symbol", "api", "log"}


def test_compaction_migration_and_accounting(tmp_path, capsys):
    archive = Archive(tmp_path, lambda s: s.replace("private-marker", "[hidden]"))
    space = ContextSpace(archive, addressed=True)
    a = space.put("user", "1", "private-marker " * 100, refs=references("a.py:2")).address
    b = space.put("user", "2", "old turn " * 200, refs=references("b.py:3")).address
    space.resident.update([a, b])
    space.pinned = {a}
    with pytest.raises(ValueError):
        space.compact("old", [a, b], 20)
    space.pinned.clear()
    before = space.account()["working_tokens"]
    summary = space.compact("old", [a, b], 20)
    assert space.account()["working_tokens"] <= 20
    assert space.account()["archived_tokens"] == before
    assert summary.originals == (a, b)
    assert {r.path for r in summary.refs} == {"a.py", "b.py"}
    child = space.fork([summary.address])
    assert child.segments[a] is space.segments[a]
    assert "ctx:user#1" in child.resolve(str(summary.address))
    assert child.resolve(str(b), page=2, budget=20) == page_text(space.segments[b].content, 2, 20)
    assert child.hits["original"] == child.hits["summary"] == 1
    assert space.hits["original"] == 0
    child.put("scratchpad", "1", "local")
    assert ContextAddress("scratchpad", "1") not in space.segments
    assert Archive.read(tmp_path, archive.id, str(a))["content"].startswith("[hidden]")
    args = ["context", "--root", str(tmp_path), "--archive", archive.id, "--address", str(a)]
    assert cli.main(args) == 0 and "[hidden]" not in capsys.readouterr().out
    assert cli.main([*args, "--page", "1"]) == 0 and "[hidden]" in capsys.readouterr().out
    with pytest.raises(ValueError):
        Archive.read(tmp_path, "../bad", str(a))


def _replay(root, addressed):
    trace = TraceRecorder(root / "traces" / "case.json", "case")
    trace.space.addressed = addressed
    state = orch.LoopState("find the constant")
    state.working.space = trace.space
    view = PromptView()
    budgets = orch.Budgets.for_window(10000)
    for i, line in enumerate(("fee.py:L5-7 RATE=3", "other.py:L1-2 data", "more.py:L4 input")):
        trace.instant("step", "context", args={"step": i})
        state.observations.append(line)
        state.scratchpad = "need fee.py:6"
        orch._compose("role", None, state, 10000, budgets, view=view, trace=trace)
    state.working.finish({"evidence": ["fee.py:6"]}, trace)
    trace.finalize()
    last = json.loads(trace.spans_path.read_text())["steps"][-1]
    evidence, = [e for e in last["context"] if e["name"] == "context.evidence"]
    return view, evidence, last


def test_edit_plan_uses_original_indices_after_evicting_an_unpinned_read(tmp_path):
    context = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    for index, path in enumerate(("entry.py", "unused.py", "downstream.py")):
        context.observe(index, "read", "[read]\n", ToolResult("x", path, rows=((1, (0, 1)),)))
    view = PromptView(observations=["[read]\nx"] * 2, indices=[0, 2])
    assert context.visible_reads(view) == {"entry.py": ((0, 1),), "downstream.py": ((0, 1),)}


def test_paired_d4_d6_replay_and_absolute_evidence_indices(tmp_path):
    old, fifo, _ = _replay(tmp_path / "fifo", False)
    new, pinned, last = _replay(tmp_path / "pinned", True)
    assert old.indices == [1, 2] and new.indices == [0, 2]
    assert list(new.indexed()) == [(0, "fee.py:L5-7 RATE=3"), (2, "more.py:L4 input")]
    assert fifo["evictions"] == pinned["evictions"] == 1
    assert fifo["lost_citations"] == pinned["retained_citations"] == 1
    assert fifo["retained_citations"] == pinned["lost_citations"] == 0
    assert fifo["retrieved"] == pinned["retrieved"] == 3
    assert last["evicts"][0]["address"] == "ctx:obs#1"
    items = next(s for s in last["prompt"]["segments"] if s["kind"] == "observations")["items"]
    assert [i["global_index"] for i in items] == [0, 2] and items[0]["pinned"]
    reads = ReadHistory()
    for i in range(3):
        reads.observe(i, (Span(f"{i}.py", 1, 2),), "a" * 5000)
    reads.delivered(["a" * 5000] * 2, 0, new.indices)
    assert [r.deliveries for r in reads.reads.values()] == [1, 0, 1]


def test_recall_priority_stale_and_hard_window():
    working = WorkingSet(ContextSpace(addressed=True))
    working.sync(["fee.py:2", "b.py:3", "c.py:4"], [])
    assert working.choose(2, "", "") == [1, 2]
    assert working.recall({"address": "ctx:obs#0", "page": 1}, 120, None) == "fee.py:2"
    assert working.choose(2, "", "") == [0, 2]
    working.invalidate({"fee.py"})
    assert "Unavailable" in working.recall({"address": "ctx:obs#0"}, 80, None)
    assert working.choose(1, "", "b.py:3") == [1, 2]
    state = orch.LoopState("task", scratchpad="ctx:obs#0", observations=["X" * 20000])
    state.working.space.addressed = True
    with pytest.raises(orch.PromptOverflow):
        orch._compose("role", None, state, 3000, orch.Budgets.for_window(3000))


def test_historical_pins_compaction_and_on_demand_resources():
    turns = [Turn(f"message {n} " + "abc " * 45, "answer", "notes") for n in range(12)]
    space = ContextSpace(addressed=True)
    prompt = _with_history("see ctx:user#1", turns, 4800, space=space)
    assert "message 0" in prompt and "message 11" in prompt
    assert "message 6" not in prompt and "ctx:user#1" in prompt
    assert ContextAddress("user", "13") in space.turns
    summary = space.segments[space.history_index[0]]
    assert ContextAddress("user", "1") not in summary.originals
    assert "message 6" in space.resolve("ctx:user#7", page=1)
    skill = space.put("skill", "review", "follow local checklist", version=True)
    memory = space.put("memory", "rules", "lookup data")
    window = WorkingSet(space)
    text, _ = window.catalog([], 300)
    assert str(skill.address) in text and str(memory.address) in text and skill.content not in text
    assert window.recall({"address": str(skill.address), "page": 1}, 120, None) == skill.content
    assert window.recall({"address": str(memory.address), "page": 1}, 120, None) == memory.content


def test_qa_recall_is_actually_wired_and_does_not_verify_sources(tmp_path):
    trace = TraceRecorder(tmp_path / "traces" / "case.json", "case")
    trace.space.addressed = True
    trace.space.put("memory", "note", "fact from memory")
    client = FakeClient([json.dumps({"action": "recall", "address": "ctx:memory#note", "page": 1}),
                         json.dumps({"action": "answer", "value": "ok"})])
    task = orch.Task("case", "T2", 0, 0, "answer the question")
    index = orch.build_index(tmp_path, llm=None, run_id="case", window=10000)
    outcome = orch.solve_qa(task, tmp_path, index, llm=client, run_id="case", window=10000, trace=trace)
    assert outcome.answer == "ok"
    assert "fact from memory" not in str(client.calls[0]) and "fact from memory" in str(client.calls[1])
    assert "context.recall" in trace.jsonl_path.read_text()
    assert any(a.kind == "tool" for a in trace.space.segments)
    assert all(sum(tokens.estimate(m["content"]) for m in c["messages"]) < 8500 for c in client.calls)


def test_compacted_catalog_pins_originals_and_uses_stable_prefix(tmp_path):
    trace = TraceRecorder(tmp_path / "traces" / "test.json", "test")
    trace.space.addressed = True
    state = orch.LoopState("task", observations=[f"part{i}.py:1 " + "x " * 100 for i in range(5)])
    state.working.space = trace.space
    b = orch.Budgets.for_window(10000)
    view = PromptView()
    for i in range(2):
        trace.instant("step", "context", args={"step": i})
        orch._compose("role\nTools:\n- example {}", "map", state, 10000, b, trace=trace, view=view)
        if i == 0:
            assert view.indices == [3, 4]
            key = next(a for a in trace.space.segments if a.kind == "summary" and a.key.startswith("obs-"))
            state.scratchpad = str(key)
    assert view.indices == [0, 1, 2, 4]
    trace.finalize()
    first, second = json.loads(trace.spans_path.read_text())["steps"]
    assert not first["prompt"]["stable_prefix"]["reused"] and second["prompt"]["stable_prefix"]["reused"]
    assert len(second["prompt"]["stable_prefix"]["components"]) == 4


def test_agent_projection_and_explicit_recall(tmp_path):
    from ases.core.handoff import HandoffRecorder, read_events
    from ases.core.handoff_context import OrchestratorHandoff
    from ases.core.protocol import Action

    recorder = HandoffRecorder(tmp_path / "handoff.jsonl", "case")
    state = orch.LoopState("task")
    state.working.space.addressed = True
    b = orch.Budgets.for_window(10000)
    original = "rate.py:L2-3 " + "long " * 800 + "conclusion"
    orch._observe(state, Action("ask_region", {}), original, b, OrchestratorHandoff(recorder))
    assert "conclusion" not in state.observations[-1]
    event, = read_events(recorder.path)
    assert event.context_address == "ctx:agent#0"
    assert event.addresses == (Span("rate.py", 2, 3),)
    assert "conclusion" in state.working.recall({"address": event.context_address, "page": 2}, 800, None)
    assert state.working.space.hits["original"] == 1


def test_archive_io_failure_never_changes_result(tmp_path):
    (tmp_path / "context-segments").write_text("occupied")
    archive = Archive(tmp_path, str)
    space = ContextSpace(archive)
    item = space.put("user", "1", "ordinary input")
    assert space.account()["archive_failed"] and space.resolve(str(item.address), page=1) == "ordinary input"
    secret = space.put("think", "1", "folded", visibility="audit")
    with pytest.raises(ValueError):
        space.resolve(str(secret.address), page=1)
    with pytest.raises(ValueError):
        space.fork([secret.address])
    with pytest.raises(ValueError):
        space.compact("summary", [secret.address], 12)


def test_paired_end_to_end_evidence_use_in_a_fake_reader(tmp_path):
    """A scripted reader only cites a source when its exact line reaches the final prompt."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, value in (("fee", 327), ("other", 2), ("more", 3)):
        (repo / f"{name}.py").write_text(f"def amount():\n    return {value}\n", encoding="utf-8")
    idx = orch.build_index(repo, llm=None, run_id="qa", window=10000, profile="code")
    task = orch.Task("case", "T2", 0, 0, "Read the three amounts and report the first.")
    results = []
    for mode in ("fifo", "addressed"):
        steps = iter(("fee", "other", "more"))
        trace = TraceRecorder(tmp_path / mode / "traces" / "qa.json", "qa")
        trace.space.addressed = mode == "addressed"

        def respond(messages):
            if name := next(steps, None):
                return json.dumps({"action": "read_symbol", "symbol": f"{name}.amount",
                                   "scratchpad": "Need fee.py:2"})
            seen = "return 327" in messages[-1]["content"]
            return json.dumps({"action": "answer", "value": 327 if seen else None,
                               "evidence": ["fee.py:2"] if seen else []})

        outcome = orch.solve_qa(task, repo, idx, llm=FakeClient(responder=respond), run_id="qa",
                                window=10000, trace=trace, multi_agent=False)
        trace.finalize()
        last = json.loads(trace.spans_path.read_text())["steps"][-1]
        evidence, = [e for e in last["context"] if e["name"] == "context.evidence"]
        results.append((outcome.answer, evidence["evictions"], len(evidence["cited"]), evidence["retrieved"]))
    assert results == [(None, 1, 0, 3), (327, 1, 1, 3)]
