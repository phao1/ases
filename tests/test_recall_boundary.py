"""Compare the actual prompt and the recall counters across split reads and retries."""

from dataclasses import replace

import pytest

from ases.core import orchestrator as core
from ases.core.handoff_context import PromptView
from ases.core.protocol import Action
from ases.core.protocol_run import ProtocolRun
from ases.gateway.client import ContextOverflow, FakeClient
from ases.index import codegraph


def _window(root, keep):
    (root / "rate.py").write_text("RATE = 357\nFEE = 43\nOTHER = 13\n", encoding="utf-8")
    graph = codegraph.build(root)
    run = ProtocolRun(root, None, omit=(), large_python=True)
    run.recall_cited = True
    limits = replace(core.Budgets.for_window(10_000), obs_keep=keep)
    state = core.LoopState("compute", scratchpad="need rate.py:L1-3")

    def read(lines):
        action = Action("read", {"address": "rate.py:L" + lines})
        page = run.read(action.action, action.args, graph, 300)
        core._observe(state, action, page, limits, context=run)

    read("1-3")
    run.delivered(PromptView(state.observations[:1]), 1, 0)
    core._observe(state, Action("grep", {"pattern": "useful"}), "signal " * 100, limits)
    return state, run, core.Index(graph, "map", [], limits), read


@pytest.mark.parametrize("first, gap", [("1-2", False), ("1", True)])
def test_adjacent_visible_reads_jointly_cover_the_citation(tmp_path, first, gap):
    state, run, index, read = _window(tmp_path, 3)
    read(first)
    read("3")
    llm = FakeClient(['{"action":"answer","value":400}'])
    _, view = core._take_turn("system", index, state, llm=llm, run_id="q", window=10_000,
                              stop_on_overflow=True, on_event=None, handoff=None, context=run)
    prompt = llm.calls[0]["messages"][1]["content"]
    assert ("signal " in prompt) == (not gap)
    assert prompt.count("FEE = 43") == 1
    assert prompt.count("RATE = 357") == 1 + int(gap)
    assert [i for i, _ in view.indexed()] == [0 if gap else 1, 2, 3]
    assert run.recall_stats == {"pressure_turns": 1, "recalled_turns": int(gap)}


def test_gateway_rejecting_recall_does_not_count_as_delivery(tmp_path):
    state, run, index, _ = _window(tmp_path, 2)
    core._observe(state, Action("calc", {}), "latest", index.budgets)

    def respond(messages):
        if len(llm.calls) == 1:
            raise ContextOverflow("rejected first request")
        return '{"action":"answer","value":400}'

    llm = FakeClient(responder=respond)
    _, view = core._take_turn("system", index, state, llm=llm, run_id="q", window=10_000, tool_mode=True,
                              stop_on_overflow=True, on_event=None, handoff=None, context=run)
    rejected, delivered = [c["messages"][1]["content"] for c in llm.calls]
    assert "RATE = 357" in rejected and "RATE = 357" not in delivered
    assert "latest" in delivered and view.recalled is None
    assert run.recall_stats == {"pressure_turns": 1, "recalled_turns": 0}


def test_no_pressure_counter_if_even_the_last_observation_was_dropped(tmp_path):
    state, run, index, _ = _window(tmp_path, 2)
    core._observe(state, Action("calc", {}), "latest " * 70, index.budgets)
    # Leave just enough room for fixed instructions after reserving model output.
    state.task_text = "q" * 26_240
    llm = FakeClient(['{"action":"answer","value":400}'])
    _, view = core._take_turn("system", index, state, llm=llm, run_id="q", window=10_000,
                              stop_on_overflow=True, on_event=None, handoff=None, context=run)
    assert "# Observation" not in llm.calls[0]["messages"][1]["content"]
    assert view.observations == [] and view.offset == len(state.observations)
    assert run.recall_stats == {"pressure_turns": 0, "recalled_turns": 0}
