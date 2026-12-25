"""The prompt may recover a page, never invent a new read or let it change identity."""

import json
from dataclasses import replace

import pytest

from ases.bench.schema import Task
from ases.core import orchestrator as core
from ases.core.edit_history import ReadHistory
from ases.core.handoff import Address
from ases.core.handoff_context import PromptView
from ases.core.protocol import Action
from ases.core.protocol_run import ProtocolRun
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index import codegraph


def case(tmp_path):
    (tmp_path / "rate.py").write_text("RATE = 357\nOTHER = 13\n", encoding="utf-8")
    graph = codegraph.build(tmp_path)
    run = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    run.recall_cited = True
    action = Action("read", {"address": "rate.py:L1-1"})
    page = run.read("read", action.args, graph, 300)
    state = core.LoopState("compute", scratchpad="need rate.py:L1")
    b = core.Budgets.for_window(10_000)
    core._observe(state, action, page, b, context=run)
    core._observe(state, Action("grep", {"pattern": "x"}), "noise" * 100, b)
    core._observe(state, Action("calc", {}), "latest", b)
    return state, run, graph, b


def compose(state, run, b, **kwargs):
    view = PromptView()
    msgs = core._compose("system", "map", state, 10_000, b, context=run, view=view, **kwargs)
    assert core._prompt_size(msgs, tool_mode=kwargs.get("tool_mode", False)) <= 8_300
    return view, msgs


@pytest.mark.parametrize("tool_mode", [True, False])
def test_identity_budget_and_only_delivered_metrics(tmp_path, tool_mode):
    state, run, _, b = case(tmp_path)
    run.delivered(PromptView(state.observations[:1]), 1, 0)
    full = list(state.observations)
    run.recall_cited = False
    baseline, old = compose(state, run, b, tool_mode=tool_mode)
    assert baseline.observations == full[-2:]
    run.recall_cited = True
    view, new = compose(state, run, b, tool_mode=tool_mode)
    assert list(view.indexed()) == [(0, full[0]), (2, full[2])]
    assert state.observations == full
    assert core._prompt_size(new, tool_mode=tool_mode) < core._prompt_size(old, tool_mode=tool_mode)
    assert run.recall_stats["recalled_turns"] == 0
    run.delivered(view, 3, 0)
    assert run.recall_stats == {"pressure_turns": 1, "recalled_turns": 1}
    assert compose(state, run, replace(b, obs_keep=3))[0].observations == full
    print("tool mode", tool_mode, "FIFO / cited",
          *(core._prompt_size(m, tool_mode=tool_mode) for m in (old, new)))


@pytest.mark.parametrize("reason", ["never", "partial", "stale", "wrong", "range", "small", "edit", "latest"])
def test_never_trade_ineligible_observations(tmp_path, reason):
    state, run, graph, b = case(tmp_path)
    if reason != "never":
        raw = state.observations[0]
        run.delivered(PromptView([raw[:-3] if reason == "partial" else raw]), 1, 0)
    if reason == "stale":
        run.invalidate({"rate.py"}, graph, step=2)
    if reason == "wrong":
        state.scratchpad = "other.py:L1"
    if reason == "range":
        state.scratchpad = "rate.py:L1-2"
    if reason == "small":
        state.observations[1] = "x"
    if reason == "edit":
        state.obs_actions[1] = "replace"
    if reason == "latest":
        b = replace(b, obs_keep=1)
    view, _ = compose(state, run, b)
    assert view.recalled is None and view.observations == state.observations[-b.obs_keep:]


def test_board_reference_and_history_index(tmp_path):
    state, run, graph, b = case(tmp_path)
    state.scratchpad = ""
    run.delivered(PromptView(state.observations[:1]), 1, 0)
    run.tool({"op": "note", "text": "policy", "addresses": ["rate.py:L1"]}, graph, step=2, budget=200)
    view, _ = compose(state, run, b)
    assert view.recalled == 0
    history = ReadHistory()
    for position in range(3):
        history.observe(position, (Address("rate.py", 1, 1),), "x" * 4_000)
    history.delivered(["x" * 4_000] * 2, view.offset, view.positions)
    assert [r.deliveries for r in history.reads.values()] == [1, 0, 1]
    assert history.end == 3


def test_solve_qa_pair_and_protocol_guard(tmp_path):
    (tmp_path / "rate.py").write_text("RATE = 357\n" + "# noise " * 100 + "\n", encoding="utf-8")
    idx = core.build_index(tmp_path, llm=None, run_id="build", window=10_000)
    task = Task("q", "T2", 0, 0, "Find the rate")
    with pytest.raises(ValueError, match="protocol=v2"):
        Techniques(recall="cited").for_run(qa=True, multi_agent=False)
    for mode in ("auto", "cited"):
        llm = FakeClient([json.dumps(entry) for entry in [
            {"action": "read", "address": "rate.py:L1"},
            {"action": "grep", "pattern": "noise", "scratchpad": "rate.py:L1"},
            {"action": "calc", "expression": "2+2"},
            {"action": "answer", "value": 357},
        ]])
        run = core.solve_qa(task, tmp_path, idx, llm=llm, run_id=mode, window=10_000,
                            techniques=Techniques.from_flags(["protocol=v2,recall=" + mode]))
        assert ("RATE = 357" in llm.calls[-1]["messages"][1]["content"]) == (mode == "cited")
        assert len(llm.calls) == 4
        if mode == "cited":
            assert run.meta["recall"]["recalled_turns"] == 1
        else:
            assert "recall" not in run.meta and "recall" not in run.meta["techniques"]


def test_public_telemetry_preserves_counts_only():
    from ases.eval_metrics import execution_evidence
    from ases.eval_trace import _telemetry

    public = execution_evidence({"ases": _telemetry(
        {"pressure_turns": 4, "recalled_turns": 2, "cited_path": "a.py"})})["ases"]
    assert public["pressure_turns"] == 4 and public["recalled_turns"] == 2
    assert "cited_path" not in public
    assert "recalled_turns" not in _telemetry({"recalled_turns": True})


def test_isolated_ablation_holds_board_and_other_switches_constant():
    from ases.bench.ablation import _arms

    pair = _arms(["recall"], [Task("q", "T8", 0, 0, "rate")], "C")
    assert pair["full"].protocol == "v2"
    assert pair["full"] == replace(pair["no-recall"], recall="cited")
    with pytest.raises(ValueError, match="separately"):
        _arms(["recall", "protocol"], [], "C")


def test_new_read_in_pending_prompt_already_covers_the_citation(tmp_path):
    state, run, graph, b = case(tmp_path)
    run.delivered(PromptView(state.observations[:1]), 1, 0)
    state.observations.pop()
    state.obs_actions.pop()
    action = Action("read", {"address": "rate.py:L1"})
    core._observe(state, action, run.read("read", action.args, graph, 300), b, context=run)
    view, messages = compose(state, run, b)
    assert view.recalled is None and [i for i, _ in view.indexed()] == [1, 2]
    assert messages[1]["content"].count("RATE = 357") == 1
    assert run.recall_stats == {"pressure_turns": 0, "recalled_turns": 0}
