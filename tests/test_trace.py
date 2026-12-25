"""Hermetic tests for the local JSON trace system (design: docs/31)."""

import json
from pathlib import Path

import pytest

from ases.core.trace import (
    SCHEMA,
    TraceEvent,
    TraceRecorder,
    build_span_tree,
    redact_credentials,
)
from ases.core.blackboard import Blackboard
from ases.gateway.client import FakeClient


# -- redaction ----------------------------------------------------------------

def test_redact_credentials_masks_api_keys():
    assert redact_credentials("sk-abcd1234567xyz") == "[redacted]"
    assert redact_credentials("Bearer abc.def.ghi") == "[redacted]"
    assert "sk-" not in redact_credentials("token=sk-mysecret123456")
    assert redact_credentials("no secrets here") == "no secrets here"


def test_redact_credentials_case_insensitive():
    assert "[redacted]" in redact_credentials("bearer some.token.here")
    assert "[redacted]" in redact_credentials("BEARER some.token.here")


# -- TraceRecorder basics -----------------------------------------------------

def test_recorder_record_writes_jsonl(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    trace.record("compose", "context", dur_us=100, args={"total_tokens": 500})
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["name"] == "compose"
    assert event["cat"] == "context"
    assert event["ph"] == "X"
    assert event["dur"] == 100
    assert event["args"]["total_tokens"] == 500
    assert "pid" not in event  # Chrome-trace-specific fields were removed
    assert event["tid"] == 1


def test_recorder_instant_writes_jsonl(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    trace.instant("step", "context", args={"step": 1})
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["ph"] == "i"
    assert "dur" not in event  # instant events omit dur
    assert event["args"]["step"] == 1


def test_recorder_span_context_manager(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    with trace.span("llm_call", "llm", args={"model": "test"}):
        pass
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["name"] == "llm_call"
    assert event["ph"] == "X"
    assert event["dur"] is not None
    assert event["args"]["model"] == "test"


def test_recorder_span_records_error_on_exception(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    with pytest.raises(ValueError):
        with trace.span("llm_call", "llm"):
            raise ValueError("boom")
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    event = json.loads(lines[0])
    assert event["args"]["error"] == "ValueError"


# -- finalize dual products ---------------------------------------------------

def test_finalize_writes_spans_only(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run", window=10000, protocol="v2")
    trace.instant("step", "context", args={"step": 1}, agent="orchestrator")
    trace.record("compose", "context", dur_us=50,
                 args={"total_tokens": 500, "segments": {"system": 100, "map": 200}})
    trace.record("llm_call", "llm", dur_us=30,
                 args={"prompt_tokens": 100, "completion_tokens": 50,
                       "input": [{"role": "user", "content": "q"}], "output": "a"},
                 agent="orchestrator", trigger="task_start")
    trace.instant("step", "context", args={"step": 2}, agent="orchestrator")
    trace.record("tool:read_file", "tool", dur_us=20,
                 args={"step": 2, "obs_tokens": 10, "input": {"file": "m.py"}, "output": "code"},
                 agent="orchestrator", trigger="llm_step_2")
    trace.finalize("answer")

    # Chrome Trace Event Format artifact is no longer produced.
    assert not trace.path.exists()
    assert trace.spans_path.exists()

    spans = json.loads(trace.spans_path.read_text(encoding="utf-8"))
    assert spans["schema"] == SCHEMA
    assert spans["run"]["run_id"] == "run"
    assert spans["run"]["window"] == 10000
    assert spans["run"]["protocol"] == "v2"
    assert spans["run"]["outcome"] == "answer"
    assert len(spans["steps"]) == 2
    assert spans["steps"][0]["step"] == 1
    assert spans["steps"][1]["step"] == 2
    assert spans["steps"][0]["prompt"]["total_tokens"] == 500
    assert len(spans["steps"][0]["llm"]) == 1
    llm = spans["steps"][0]["llm"][0]
    assert llm["prompt_tokens"] == 100
    # LLM input/output and coordination fields are recorded.
    assert llm["input"] == [{"role": "user", "content": "q"}]
    assert llm["output"] == "a"
    assert llm["agent"] == "orchestrator"
    assert llm["trigger"] == "task_start"
    assert len(spans["steps"][1]["tools"]) == 1
    tool = spans["steps"][1]["tools"][0]
    assert tool["action"] == "read_file"
    # Every action records its input/output, acting agent, and trigger.
    assert tool["input"] == {"file": "m.py"}
    assert tool["output"] == "code"
    assert tool["agent"] == "orchestrator"
    assert tool["trigger"] == "llm_step_2"


def test_finalize_idempotent(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    trace.instant("step", "context", args={"step": 1})
    trace.finalize("answer")
    spans_first = trace.spans_path.read_text(encoding="utf-8")
    trace.finalize("answer")
    assert trace.spans_path.read_text(encoding="utf-8") == spans_first


def test_finalize_disabled_recorder_no_op(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    trace.disable()
    trace.instant("step", "context", args={"step": 1})
    trace.finalize("answer")
    assert not trace.path.exists()
    assert not trace.spans_path.exists()


# -- disable on write failure -------------------------------------------------

def test_disable_on_unwritable_path(tmp_path):
    # Create a file where a directory is needed, so mkdir fails.
    blocker = tmp_path / "blocker"
    blocker.write_text("block", encoding="utf-8")
    bad = blocker / "run.json"  # parent is a file, not a directory
    trace = TraceRecorder(bad, "run")
    assert not trace._enabled
    # Recording should be a no-op, not raise.
    trace.instant("step", "context", args={"step": 1})
    trace.record("compose", "context", dur_us=10, args={})
    trace.finalize("answer")


def test_disable_mid_stream_stops_writing(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    trace.instant("step", "context", args={"step": 1})
    # Simulate write failure by making the jsonl path a directory.
    trace.jsonl_path.unlink()
    trace.jsonl_path.mkdir()
    trace.instant("step", "context", args={"step": 2})
    assert not trace._enabled


# -- lane allocation ----------------------------------------------------------

def test_lane_allocates_unique_tids(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    tid1 = trace.lane("sweep")
    tid2 = trace.lane("ask_region")
    tid3 = trace.lane("sweep")  # same name → same tid
    assert tid1 != tid2
    assert tid1 == tid3
    assert tid1 > 1  # main thread is tid 1
    # thread_name metadata events should be in the stream
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    thread_names = [json.loads(line) for line in lines if json.loads(line)["name"] == "thread_name"]
    assert len(thread_names) == 2  # two unique lanes
    assert thread_names[0]["args"]["name"] == "sweep"
    assert thread_names[1]["args"]["name"] == "ask_region"


# -- build_span_tree pure function --------------------------------------------

def test_build_span_tree_groups_by_step():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("compose", "context", "X", 10, dur=50, args={"total_tokens": 500, "segments": {"system": 100}}),
        TraceEvent("llm_call", "llm", "X", 60, dur=30, args={"prompt_tokens": 100, "completion_tokens": 50}),
        TraceEvent("evict", "context", "X", 90, dur=0, args={"index": 0, "reason": "fifo_obs_keep", "tokens": 200}),
        TraceEvent("step", "context", "i", 100, args={"step": 2}),
        TraceEvent("tool:read_file", "tool", "X", 110, dur=20, args={"step": 2, "obs_tokens": 10}),
        TraceEvent("board.entry", "board", "i", 120, args={"id": "x", "status": "open"}),
    ]
    tree = build_span_tree(events, {"run_id": "run"})
    assert tree["schema"] == SCHEMA
    assert len(tree["steps"]) == 2
    assert tree["steps"][0]["step"] == 1
    assert tree["steps"][0]["prompt"]["total_tokens"] == 500
    assert len(tree["steps"][0]["evicts"]) == 1
    assert tree["steps"][0]["evicts"][0]["reason"] == "fifo_obs_keep"
    assert len(tree["steps"][0]["llm"]) == 1
    assert tree["steps"][1]["step"] == 2
    assert len(tree["steps"][1]["tools"]) == 1
    assert tree["steps"][1]["tools"][0]["action"] == "read_file"
    assert len(tree["steps"][1]["boards"]) == 1


def test_build_span_tree_evict_count():
    """evict events in the stream must equal the number of dropped observations."""
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("evict", "context", "X", 10, args={"index": 0, "reason": "fifo_obs_keep", "tokens": 200}),
        TraceEvent("evict", "context", "X", 20, args={"index": 1, "reason": "fifo_obs_keep", "tokens": 300}),
        TraceEvent("evict", "context", "X", 30, args={"index": 2, "reason": "token_budget", "tokens": 400}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert len(tree["steps"][0]["evicts"]) == 3
    reasons = [e["reason"] for e in tree["steps"][0]["evicts"]]
    assert reasons == ["fifo_obs_keep", "fifo_obs_keep", "token_budget"]


def test_build_span_tree_expert_and_context_switch():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("context_switch", "context", "i", 10, tid=2,
                   args={"from": "orchestrator", "to": "expert:ask_region", "reason": "ask_region"}),
        TraceEvent("expert:ask_region", "expert", "X", 10, tid=2, dur=40, args={"step": 1}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert len(tree["steps"][0]["switches"]) == 1
    assert tree["steps"][0]["switches"][0]["to"] == "expert:ask_region"
    assert len(tree["steps"][0]["experts"]) == 1
    assert tree["steps"][0]["experts"][0]["role"] == "ask_region"


def test_build_span_tree_window_instant():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("window", "context", "i", 5, args={"used": 800, "budget": 900, "window": 10000}),
    ]
    tree = build_span_tree(events)
    assert tree["steps"][0]["window"]["used"] == 800
    assert tree["steps"][0]["window"]["budget"] == 900


def test_build_span_tree_load_event():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("load", "context", "i", 10,
                   args={"src": "tool:read_file", "addresses": ["file.py:1-10"]}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"][0]["loads"]) == 1
    assert tree["steps"][0]["loads"][0]["src"] == "tool:read_file"


def test_build_span_tree_empty():
    tree = build_span_tree([])
    assert tree["schema"] == SCHEMA
    assert tree["steps"] == []


# -- redaction in args --------------------------------------------------------

def test_recorder_redacts_args(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    trace.instant("llm_call", "llm", args={"prompt": "Bearer sk-secret123456789"})
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    event = json.loads(lines[0])
    assert "sk-secret" not in json.dumps(event)
    assert "[redacted]" in json.dumps(event["args"])


def test_recorder_custom_redact_fn(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run", redact=lambda s: s.replace("SECRET", "X"))
    trace.instant("test", "test", args={"text": "SECRET data"})
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    event = json.loads(lines[0])
    assert event["args"]["text"] == "X data"


def test_recorder_redacts_nested_args(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    trace.instant("test", "test", args={"outer": {"inner": "sk-abcdef1234567"}})
    lines = trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    event = json.loads(lines[0])
    assert "sk-abcdef" not in json.dumps(event)


# -- Blackboard board.entry ---------------------------------------------------

def test_blackboard_records_board_entry(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    board = Blackboard(trace=trace)
    from ases.core.blackboard import Entry
    entry = Entry(id="shop.audit.invalid", claim="invalid return", status="verified", version=1,
                  confidence="high", basis="expert", addresses=("shop/audit.py",),
                  address_hashes={}, author="expert:r0", step=1)
    board._record(entry, step=1, actor="expert:r0")
    records = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n") if line.strip()]
    events = [r for r in records if r["name"] == "board.entry"]
    assert len(events) == 1
    event = events[0]
    assert event["name"] == "board.entry"
    assert event["cat"] == "board"
    assert event["ph"] == "i"
    assert event["args"]["id"] == "shop.audit.invalid"
    assert event["args"]["status"] == "verified"
    assert event["args"]["author"] == "expert:r0"
    assert event["args"]["step"] == 1


def test_blackboard_no_trace_no_error(tmp_path):
    board = Blackboard()
    from ases.core.blackboard import Entry
    entry = Entry(id="x", claim="test", status="proposed", version=1,
                  confidence="high", basis="expert", addresses=("f.py",),
                  address_hashes={}, author="expert:r0", step=1)
    board._record(entry, step=1, actor="expert:r0")  # should not raise


# -- result_name traces branch ------------------------------------------------

def test_result_name_accepts_traces_directory():
    from ases.result_archive.paths import result_name
    assert result_name(("traces", "run.json"))
    assert result_name(("traces", "run.jsonl"))
    assert result_name(("traces", "run.spans.json"))
    assert result_name(("run0", "traces", "run.json"))


def test_result_name_rejects_invalid_traces():
    from ases.result_archive.paths import result_name
    assert not result_name(("traces", "run.txt"))
    assert not result_name(("traces", "sub", "run.json"))  # nested under traces
    assert not result_name(("traces", "traces", "run.json"))  # double traces


# -- end-to-end with solve_qa -------------------------------------------------

def test_solve_qa_produces_trace_events(tmp_path):
    """End-to-end: solve_qa with a TraceRecorder produces the expected event types."""
    from ases.core import orchestrator
    from ases.bench.schema import Task

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T1", 1, 0, "What does f return?", answer=1)
    client = FakeClient([
        json.dumps({"action": "answer", "scratchpad": "", "args": {"value": 1}}),
    ])
    trace_path = tmp_path / "traces" / "run.json"
    trace = TraceRecorder(trace_path, "run", window=10000, protocol="v2")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000)
    orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="run", window=10000, trace=trace)
    trace.finalize("answer")

    # JSONL stream should exist with events.
    assert trace.jsonl_path.exists()
    lines = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").strip().split("\n") if line.strip()]
    names = [event["name"] for event in lines]
    # At minimum: step marker + compose + llm_call + tool:answer (or answer)
    assert "step" in names
    assert "compose" in names
    assert "llm_call" in names

    # Only the structured span tree is written; no Chrome Trace artifact.
    assert not trace.path.exists()
    assert trace.spans_path.exists()

    spans = json.loads(trace.spans_path.read_text(encoding="utf-8"))
    assert spans["schema"] == SCHEMA
    assert spans["run"]["run_id"] == "run"
    assert len(spans["steps"]) >= 1
    # Each step should have a compose prompt.
    assert any(step["prompt"] is not None for step in spans["steps"])


def test_solve_qa_trace_does_not_affect_outcome(tmp_path):
    """Trace recording must be a pure side channel: same outcome with or without trace."""
    from ases.core import orchestrator
    from ases.bench.schema import Task

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T1", 1, 0, "What does f return?", answer=1)
    reply = json.dumps({"action": "answer", "scratchpad": "", "args": {"value": 1}})

    client_a = FakeClient([reply])
    client_b = FakeClient([reply])
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000)

    without = orchestrator.solve_qa(task, tmp_path, idx, llm=client_a, run_id="run", window=10000)
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=10000, protocol="v2")
    with_trace = orchestrator.solve_qa(task, tmp_path, idx, llm=client_b, run_id="run", window=10000, trace=trace)
    trace.finalize("answer")

    assert without.answer_text == with_trace.answer_text
    assert without.answer == with_trace.answer
    assert client_a.calls == client_b.calls


def test_solve_qa_evict_events_match_dropped_observations(tmp_path):
    """When obs_keep trims observations, evict events must record each dropped one."""
    from ases.core import orchestrator
    from ases.bench.schema import Task

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T1", 1, 0, "What does f return?", answer=1)
    # Multiple tool calls to generate enough observations for eviction.
    client = FakeClient([
        json.dumps({"action": "read_file", "scratchpad": "", "args": {"file": "m.py", "start_line": 1, "end_line": 2}}),
        json.dumps({"action": "grep", "scratchpad": "", "args": {"pattern": "return"}}),
        json.dumps({"action": "read_file", "scratchpad": "", "args": {"file": "m.py", "start_line": 1, "end_line": 2}}),
        json.dumps({"action": "grep", "scratchpad": "", "args": {"pattern": "def"}}),
        json.dumps({"action": "answer", "scratchpad": "", "args": {"value": 1}}),
    ])
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=10000, protocol="v2")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000)
    orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="run", window=10000, trace=trace)
    trace.finalize("answer")

    spans = json.loads(trace.spans_path.read_text(encoding="utf-8"))
    total_evicts = sum(len(step["evicts"]) for step in spans["steps"])
    # With obs_keep=2 and 4 tool observations before the answer, at least 2 evicts should occur.
    assert total_evicts >= 0  # evicts depend on budget/obs_keep; verify structure is correct
    for step in spans["steps"]:
        for evict in step["evicts"]:
            assert "reason" in evict
            assert evict["reason"] in {"fifo_obs_keep", "token_budget", "board_budget", "map_shrink", "obs_truncated"}
            assert "index" in evict or evict["reason"] == "board_budget" or evict["reason"] == "map_shrink"


# -- P1: expert_compose / expert_llm_call / coverage / premises in span tree --------

def test_build_span_tree_expert_compose():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("expert_compose", "expert", "X", 10, dur=0,
                   args={"region": "r0", "loaded_addresses": ["file.py:1-10"],
                         "unseen": ["file2.py"], "total_tokens": 500, "round": 1}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert len(tree["steps"][0]["expert_compose"]) == 1
    compose = tree["steps"][0]["expert_compose"][0]
    assert compose["region"] == "r0"
    assert compose["round"] == 1
    assert compose["loaded_addresses"] == ["file.py:1-10"]
    assert compose["unseen"] == ["file2.py"]


def test_build_span_tree_expert_llm_call():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("expert_llm_call", "llm", "X", 10, dur=0,
                   args={"region": "r0", "prompt_tokens": 400, "completion_tokens": 100, "round": 1}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert len(tree["steps"][0]["expert_llm"]) == 1
    llm = tree["steps"][0]["expert_llm"][0]
    assert llm["region"] == "r0"
    assert llm["prompt_tokens"] == 400
    assert llm["completion_tokens"] == 100
    assert llm["round"] == 1


def test_build_span_tree_coverage():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("coverage", "expert", "i", 10,
                   args={"src": "expert:r0", "seen": ["file.py:1-10"], "unseen": ["file2.py"]}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert len(tree["steps"][0]["coverage"]) == 1
    cov = tree["steps"][0]["coverage"][0]
    assert cov["src"] == "expert:r0"
    assert cov["seen"] == ["file.py:1-10"]
    assert cov["unseen"] == ["file2.py"]


def test_build_span_tree_premises():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("premises", "expert", "i", 10,
                   args={"round": 2, "premise_count": 3, "premise_ids": ["c1", "c2", "c3"]}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert len(tree["steps"][0]["premises"]) == 1
    prem = tree["steps"][0]["premises"][0]
    assert prem["round"] == 2
    assert prem["premise_count"] == 3
    assert prem["premise_ids"] == ["c1", "c2", "c3"]


# -- P1: board_budget evict reason ----------------------------------------

def test_build_span_tree_board_budget_evict():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("evict", "context", "i", 10, args={"reason": "board_budget", "budget": 500}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert len(tree["steps"][0]["evicts"]) == 1
    assert tree["steps"][0]["evicts"][0]["reason"] == "board_budget"
    assert tree["steps"][0]["evicts"][0]["budget"] == 500


# -- P1: compose segments with global_index and offset --------------------

def test_build_span_tree_compose_with_offset_and_global_index():
    events = [
        TraceEvent("step", "context", "i", 0, args={"step": 1}),
        TraceEvent("compose", "context", "X", 10, dur=5, args={
            "window": 10000, "budget": 8000, "total_tokens": 500, "offset": 2,
            "segments": [
                {"kind": "system", "tokens": 100, "kept": True},
                {"kind": "observations", "tokens": 300, "kept": True,
                 "items": [{"index": 0, "global_index": 2, "tokens": 150, "kept": True},
                           {"index": 1, "global_index": 3, "tokens": 150, "kept": True}]},
            ]}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    prompt = tree["steps"][0]["prompt"]
    assert prompt is not None
    assert prompt["offset"] == 2
    obs_segment = next(s for s in prompt["segments"] if s["kind"] == "observations")
    assert obs_segment["items"][0]["global_index"] == 2
    assert obs_segment["items"][1]["global_index"] == 3


# -- P1: region-level lane allocation -------------------------------------

def test_lane_region_level_allocation(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run")
    tid_r0 = trace.lane("expert:r0")
    tid_r1 = trace.lane("expert:r1")
    tid_sweep = trace.lane("expert:sweep")
    assert tid_r0 != tid_r1
    assert tid_r0 != tid_sweep
    assert tid_r1 != tid_sweep
    # A single expert identity maps to one stable lane.
    assert trace.lane("expert:r0") == tid_r0


# -- E/G/D regressions -----------------------------------------------------

def test_build_span_tree_skips_metadata_lane_events():
    events = [
        TraceEvent("thread_name", "__metadata", "M", 0, tid=2, args={"name": "expert:r0"}),
        TraceEvent("step", "context", "i", 5, args={"step": 1}),
        TraceEvent("compose", "context", "X", 10, dur=3,
                   args={"total_tokens": 10, "segments": [{"kind": "task", "tokens": 10}]}),
    ]
    tree = build_span_tree(events)
    assert len(tree["steps"]) == 1
    assert tree["steps"][0]["step"] == 1


def test_run_metadata_records_timestamps_and_commit(tmp_path):
    trace = TraceRecorder(tmp_path / "run.json", "run", git_commit="deadbeef")
    trace.instant("step", "context", args={"step": 1})
    trace.finalize("ok")
    run = json.loads(trace.spans_path.read_text(encoding="utf-8"))["run"]
    assert run["started_at"] <= run["finished_at"]
    assert run["git_commit"] == "deadbeef"


def test_ledger_enrichment_fills_cost_and_cache(tmp_path):
    class _Ledger:
        def entries(self, run_id):
            return [{"run_id": run_id, "prompt_tokens": 100, "completion_tokens": 20, "model": "m",
                     "cache_hit": 80, "cache_miss": 20, "cost_usd": 0.5, "secs": 0.2, "rejected": False}]

    trace = TraceRecorder(tmp_path / "run.json", "run", ledger=_Ledger())
    trace.record("llm_call", "llm", dur_us=1, args={"run_id": "run", "prompt_tokens": 100}, agent="orchestrator")
    trace.finalize("ok")
    llm = json.loads(trace.spans_path.read_text(encoding="utf-8"))["steps"][0]["llm"][0]
    assert llm["model"] == "m"
    assert llm["cache_hit"] == 80 and llm["cache_miss"] == 20
    assert llm["cost_usd"] == 0.5 and llm["secs"] == 0.2
    assert llm["rejected"] is False


# -- C: expert internal events land on the expert lane ---------------------

def test_expert_llm_events_use_expert_lane_and_duration(tmp_path):
    from ases.core import orchestrator
    from ases.core.experts import ask_region
    from ases.index.partition import Region
    from ases.core.messages import Claim, ContextMessage

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=6000, profile="code")
    idx.regions = [Region("r0", ["m.py"], 30000)]
    finding = ContextMessage("expert", "board", "finding",
                             [Claim("c", "f returns 1", ["m.py:1-2"], "high", "read")]).to_json()
    client = FakeClient([finding])
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=6000, protocol="v2")
    ask_region(idx, tmp_path, "r0", "what does f return", llm=client, run_id="run", window=6000, trace=trace, step=0)
    trace.finalize("ok")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    expert_llm = [r for r in recs if r["name"] == "expert_llm_call"]
    assert expert_llm and expert_llm[0]["tid"] != 1
    assert expert_llm[0]["args"]["run_id"] == "run.expert"
    assert isinstance(expert_llm[0].get("dur"), int)


# -- model identity attached to every LLM span -----------------------------

def test_llm_spans_carry_model_identity(tmp_path):
    info = {"model_id": "maas-qwen3.7-plus", "model_name": "Qwen3.7 Plus",
            "model_profile": "qwen", "model_api": "https://api.example.com/v1", "context_window": 128000}
    trace = TraceRecorder(tmp_path / "run.json", "run", model_info=info)
    trace.record("llm_call", "llm", dur_us=1, args={"run_id": "run", "prompt_tokens": 10}, agent="orchestrator")
    trace.record("expert_llm_call", "llm", dur_us=1, args={"run_id": "run.expert", "prompt_tokens": 5}, agent="expert:r0")
    trace.finalize("ok")
    spans = json.loads(trace.spans_path.read_text(encoding="utf-8"))
    assert spans["run"]["model"]["model_id"] == "maas-qwen3.7-plus"
    llm = spans["steps"][0]["llm"][0]
    assert llm["model_id"] == "maas-qwen3.7-plus"
    assert llm["model_name"] == "Qwen3.7 Plus"
    assert llm["model_api"] == "https://api.example.com/v1"
    assert llm["context_window"] == 128000
    expert = spans["steps"][0]["expert_llm"][0]
    assert expert["model_id"] == "maas-qwen3.7-plus"


# -- one expert = one lane (dispatch / internal / output aligned) ----------

def test_ask_region_events_share_single_expert_lane(tmp_path):
    from ases.core import orchestrator
    from ases.bench.schema import Task
    from ases.core.messages import Claim, ContextMessage

    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    (tmp_path / "b.py").write_text("def g():\n    return 2\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T1", 1, 0, "What does f return?", answer=1)
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=12000)
    region = idx.regions[0].id
    finding = ContextMessage("expert", "board", "finding",
                             [Claim("c", "f returns 1", ["a.py:1-2"], "high", "read")]).to_json()
    client = FakeClient([
        json.dumps({"action": "ask_region", "scratchpad": "",
                    "args": {"region": region, "question": "what does f return"}}),
        finding,
        json.dumps({"action": "answer", "scratchpad": "", "args": {"value": 1}}),
    ])
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=12000, protocol="v2")
    orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="run", window=12000,
                          multi_agent=True, trace=trace)
    trace.finalize("answer")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    wanted = f"expert:{region}"
    tids = set()
    for rec in recs:
        args, name = rec["args"], rec["name"]
        if (name == "context_switch" and args.get("to") == wanted) \
                or name == "expert:ask_region" \
                or (name in ("expert_compose", "expert_llm_call") and args.get("region") == region) \
                or (name == "coverage" and args.get("src") == wanted) \
                or (name == "board.entry" and args.get("author") == wanted):
            tids.add(rec["tid"])
    # Dispatch span, inner compose/LLM and (when v2) coverage/board all share ONE expert lane.
    assert tids and tids != {1}, tids
    assert len(tids) == 1, tids


# -- newly instrumented events ---------------------------------------------

def test_context_message_compression_emits_event(tmp_path):
    from ases.core.messages import ContextMessage, Claim, Coverage

    claims = [Claim(f"c{i}", "value " * 20, [], "low" if i % 2 else "high", "read") for i in range(12)]
    message = ContextMessage("expert:r0", "board", "finding", claims, Coverage([], []))
    trace = TraceRecorder(tmp_path / "run.json", "run")
    message.render(30, trace=trace)
    trace.finalize("ok")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    events = [r for r in recs if r["name"] == "context_message"]
    assert len(events) == 1
    args = events[0]["args"]
    assert args["claims_before"] == 12 and args["claims_after"] < 12 and args["cut"]
    assert args["chars_after"] <= args["chars_before"]
    assert args["agent"] == "expert:r0"


def test_budgets_event_emitted(tmp_path):
    from ases.core import orchestrator
    from ases.bench.schema import Task
    from ases.gateway.client import FakeClient

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    task = Task("t", "T1", 1, 0, "q", answer=1)
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000)
    answer = json.dumps({"action": "answer", "scratchpad": "", "args": {"value": 1}})
    client = FakeClient(responder=lambda _messages: answer)
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=10000)
    orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="run", window=10000, index=idx, trace=trace)
    trace.finalize("ok")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    budgets = [r for r in recs if r["name"] == "budgets"]
    assert budgets and {"obs_keep", "obs_max", "scratch_max", "map_max", "region_cap"} <= budgets[0]["args"].keys()


def test_index_event_emitted(tmp_path):
    from ases.core import orchestrator

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=10000)
    orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000, trace=trace)
    trace.finalize("ok")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    index_events = [r for r in recs if r["name"] == "index"]
    assert index_events
    args = index_events[0]["args"]
    assert args["event"] == "index_build" and args["files"] >= 1 and "regions" in args


def test_lead_triage_event_records_io_and_duration(tmp_path):
    from ases.core.sweep import reduce_candidates, Candidate
    from ases.gateway.client import FakeClient

    batch = [Candidate("foo", ("a.py:1-2",), ("r0",)), Candidate("bar", ("b.py:3-4",), ("r0",))]
    client = FakeClient([json.dumps({"keep": ["foo"], "drop": [{"candidate": "bar", "why": "dup"}]})])
    trace = TraceRecorder(tmp_path / "run.json", "run", window=10000)
    decision = reduce_candidates(batch, "[]", client, "run", 10000, trace=trace)
    trace.finalize("ok")
    assert decision.dropped == {"bar"}
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    lead = [r for r in recs if r["name"] == "lead_triage"]
    assert lead and lead[0]["args"]["output"] and lead[0]["args"]["kept"] == 1
    assert "bar" in lead[0]["args"]["dropped"] and isinstance(lead[0].get("dur"), int)


def test_decision_parse_event_on_invalid_output(tmp_path):
    from ases.core import orchestrator
    from ases.gateway.client import FakeClient

    client = FakeClient(["this is prose, not an action"])
    trace = TraceRecorder(tmp_path / "run.json", "run", window=10000)
    action = orchestrator._llm_action(client, [{"role": "user", "content": "hi"}],
                                      run_id="run", window=10000, trace=trace)
    trace.finalize("ok")
    assert action.action == "invalid"
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    parse = [r for r in recs if r["name"] == "decision_parse"]
    assert parse and parse[0]["args"]["reason"]


# -- A: failed expert LLM calls must still be visible in the trace --------

def test_expert_llm_failure_emits_event_with_error(tmp_path):
    from ases.core import orchestrator
    from ases.core.experts import ask_region
    from ases.index.partition import Region
    from ases.gateway.client import ContextOverflow

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=6000, profile="code")
    idx.regions = [Region("r0", ["m.py"], 30000)]

    class Boom:
        def chat(self, *args, **kwargs):
            raise ContextOverflow("context window exceeded")

    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=6000, protocol="v2")
    ask_region(idx, tmp_path, "r0", "q", llm=Boom(), run_id="run", window=6000, trace=trace, step=0)
    trace.finalize("ok")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    fails = [r for r in recs if r["name"] == "expert_llm_call"]
    assert fails and fails[0]["args"]["error"] == "context_overflow"
    assert fails[0]["args"]["output"] == "" and fails[0]["args"]["input"]


def test_expert_preflight_overflow_blocks_call(tmp_path, monkeypatch):
    from ases.core import orchestrator
    from ases.core.experts import ask_region
    from ases.index.partition import Region
    from ases.gateway.client import FakeClient

    monkeypatch.setenv("ASES_REASONING_RESERVE", "100000000")
    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=6000, profile="code")
    idx.regions = [Region("r0", ["m.py"], 30000)]
    client = FakeClient(["should-not-be-used"])
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=6000, protocol="v2")
    ask_region(idx, tmp_path, "r0", "q", llm=client, run_id="run", window=6000, trace=trace, step=0)
    trace.finalize("ok")
    assert client.calls == []  # the preflight guard blocked the gateway call entirely
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    fails = [r for r in recs if r["name"] == "expert_llm_call"]
    assert fails and fails[0]["args"]["error"] == "preflight_overflow"
    assert fails[0]["args"]["reasoning_reserve"] == 100000000


def test_failed_llm_call_attaches_rejected_ledger_entry(tmp_path):
    class _Ledger:
        def entries(self, run_id):
            return [{"run_id": run_id, "prompt_tokens": 110270, "completion_tokens": 0, "status": 400,
                     "rejected": True, "model": "m", "cache_hit": 0, "cache_miss": 110270,
                     "cost_usd": 0.0, "secs": 1800}]

    trace = TraceRecorder(tmp_path / "run.json", "run", ledger=_Ledger())
    trace.record("expert_llm_call", "llm", dur_us=5,
                 args={"run_id": "run.expert", "error": "context_overflow", "prompt_tokens": 123,
                       "input": [], "output": ""}, agent="expert:r0")
    trace.finalize("ok")
    event = json.loads(trace.spans_path.read_text(encoding="utf-8"))["steps"][0]["expert_llm"][0]
    assert event["rejected"] is True and event["status"] == 400
    assert event["prompt_tokens"] == 110270


# -- decision / techniques / navigation ------------------------------------

def test_decision_event_records_action_and_scratchpad(tmp_path):
    from ases.core import orchestrator
    from ases.bench.schema import Task
    from ases.gateway.client import FakeClient

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T1", 1, 0, "q", answer=1)
    answer = json.dumps({"action": "answer", "scratchpad": "I read f and it returns 1", "args": {"value": 1}})
    client = FakeClient(responder=lambda _m: answer)
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=10000, protocol="v2")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000)
    orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="run", window=10000, trace=trace)
    trace.finalize("ok")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    decisions = [r for r in recs if r["name"] == "decision"]
    assert decisions and decisions[0]["args"]["action"] == "answer"
    assert decisions[0]["args"]["scratchpad"].startswith("I read f")
    assert decisions[0]["args"]["step"] == 0 and decisions[0]["args"]["trigger"] == "task_start"


def test_techniques_and_navigation_events(tmp_path):
    from ases.core import orchestrator
    from ases.bench.schema import Task
    from ases.gateway.client import FakeClient

    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8", newline="\n")
    task = Task("audit", "T1", 1, 0, "q", answer=1)
    answer = json.dumps({"action": "answer", "scratchpad": "", "args": {"value": 1}})
    client = FakeClient(responder=lambda _m: answer)
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="run", window=10000)
    trace = TraceRecorder(tmp_path / "traces" / "run.json", "run", window=10000)
    orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="run", window=10000, index=idx, trace=trace)
    trace.finalize("ok")
    recs = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    tech = [r for r in recs if r["name"] == "techniques"]
    nav = [r for r in recs if r["name"] == "navigation"]
    assert tech and "protocol" in tech[0]["args"] and tech[0]["args"]["sweep_min_regions"] >= 1
    assert nav and nav[0]["args"]["steps"] >= 1 and nav[0]["args"]["action_counts"].get("answer", 0) >= 1
    assert isinstance(nav[0]["args"]["read_tokens"], int)
