"""A refreshed stale snapshot stops asking for the check that already happened."""

import json

from ases.bench.schema import Task
from ases.core import orchestrator as core
from ases.core.protocol import Action
from ases.core.protocol_run import ProtocolRun, ToolResult
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index import codegraph


def action(name, **args):
    return json.dumps({"action": name, "args": args})


def test_scripted_edit_marks_a_refreshed_source_snapshot_resolved(tmp_path):
    replies = [
        action("read", address="value.py:L1-2"),
        action("replace", file="value.py", old="initial", new="current"),
        action("read", address="value.py:L1-2"),
        action("done", summary="Updated"),
    ]
    (tmp_path / "value.py").write_text("def rate():\n    return 'initial'\n", encoding="utf-8")
    llm = FakeClient(replies)
    result = core.solve(Task("change", "U1", 0, 0, "Change the rule."), tmp_path, llm=llm, pi=None,
                        run_id="resolved", standalone=True, window=200_000, state_dir=tmp_path / "state",
                        techniques=Techniques(protocol="v2", consistency="fresh"),
                        edit_options=core.EditOptions(tool_mode=True))
    prompts = [call["messages"][1]["content"] for call in llm.calls]
    assert len(prompts) == len(replies)
    assert "Please reread" in prompts[2]
    assert "refreshed below" in prompts[3]
    assert "Please reread" not in prompts[3]
    # Masking and counting still happen for every delivery of the old snapshot.
    assert result.meta["consistency"]["obsolete_source_views"] == 2
    assert result.meta["consistency"]["obsolete_masked_views"] == 2


def test_source_refresh_is_scoped_to_the_changed_path_and_rearms(tmp_path):
    padding = "".join(f"# padding {line}\n" for line in range(12))
    (tmp_path / "a.py").write_text("X = 1\n" + padding, encoding="utf-8")
    (tmp_path / "b.py").write_text("Y = 2\n", encoding="utf-8")
    context = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    context.consistency = "fresh"
    graph = codegraph.build(tmp_path)
    a_heading = '[read {"address": "a.py"}]\n'
    b_heading = '[read {"address": "b.py"}]\n'
    old = context.read("read", {"address": "a.py"}, graph, 200)
    context.observe(0, "read", a_heading, old)
    old_text = a_heading + old.text
    (tmp_path / "a.py").write_text("X = 2\n" + padding, encoding="utf-8")
    context.invalidate({"a.py"}, graph, step=1)
    projected, obsolete = context.project([old_text], 0)
    assert obsolete == {0: "source"} and "Please reread" in projected[0]
    assert "X = 1" not in projected[0]

    other = context.read("read", {"address": "b.py"}, graph, 200)
    context.observe(1, "read", b_heading, other)
    projected, obsolete = context.project([old_text, b_heading + other.text], 0)
    assert "Please reread" in projected[0]

    fresh = context.read("read", {"address": "a.py"}, graph, 200)
    context.observe(2, "read", a_heading, fresh)
    projected, obsolete = context.project([old_text, b_heading + other.text, a_heading + fresh.text], 0)
    assert obsolete == {0: "source"}
    assert "refreshed below" in projected[0] and "Please reread" not in projected[0]
    assert "X = 2" in projected[2]

    (tmp_path / "a.py").write_text("X = 3\n" + padding, encoding="utf-8")
    context.invalidate({"a.py"}, graph, step=2)
    projected, obsolete = context.project([old_text, b_heading + other.text, a_heading + fresh.text], 0)
    assert obsolete == {0: "source", 2: "source"}
    assert "Please reread" in projected[0] and "Please reread" in projected[2]


def test_grep_resolves_when_the_changed_path_is_visible_again(tmp_path):
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("B = 2\n", encoding="utf-8")
    context = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    context.consistency = "fresh"
    graph = codegraph.build(tmp_path)
    heading = "[grep]\n"
    query = Action("grep", {"pattern": "="})
    first = core.grep_observation(query, tmp_path, core.Budgets.for_window(10_000))
    context.observe(0, "grep", heading, ToolResult(first.text, grep=first))
    original = [heading + first.text]
    (tmp_path / "a.py").write_text("A = 3\n", encoding="utf-8")
    context.invalidate({"a.py"}, graph, step=1)
    projected, obsolete = context.project(original, 0)
    assert obsolete == {0: "grep"} and "Please rerun grep" in projected[0]

    other = context.read("read", {"address": "b.py"}, graph, 200)
    context.observe(1, "read", '[read {"address": "b.py"}]\n', other)
    projected, obsolete = context.project(original + ['[read {"address": "b.py"}]\n' + other.text], 0)
    assert "Please rerun grep" in projected[0]

    second = core.grep_observation(query, tmp_path, core.Budgets.for_window(10_000))
    context.observe(2, "grep", heading, ToolResult(second.text, grep=second))
    projected, obsolete = context.project(original + ['[read {"address": "b.py"}]\n' + other.text,
                                                       heading + second.text], 0)
    assert obsolete == {0: "grep"}
    assert "refreshed below" in projected[0] and "Please rerun grep" not in projected[0]
    assert "A = 1" not in projected[0]


def test_board_query_resolves_an_old_board_view(tmp_path):
    (tmp_path / "a.py").write_text("X = 1\n", encoding="utf-8")
    context = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    context.consistency = "fresh"
    graph = codegraph.build(tmp_path)
    context.tool({"op": "note", "text": "claim", "addresses": ["a.py"]}, graph, step=0, budget=200)
    view = context.tool({"op": "query"}, graph, step=1, budget=200)
    heading = '[board {"op": "query"}]\n'
    context.observe(0, "board", heading, view)
    original = [heading + view.text]
    (tmp_path / "a.py").write_text("X = 2\n", encoding="utf-8")
    context.invalidate({"a.py"}, graph, step=2)
    projected, obsolete = context.project(original, 0)
    assert obsolete == {0: "board"} and "Please query BOARD" in projected[0]

    active = context.tool({"op": "query", "filter": "requests"}, graph, step=3, budget=200)
    active_heading = '[board {"op": "query", "filter": "requests"}]\n'
    context.observe(1, "board", active_heading, active)
    projected, obsolete = context.project(original + [active_heading + active.text], 0)
    assert "Please query BOARD" in projected[0]

    fresh = context.tool({"op": "query", "filter": "stale"}, graph, step=3, budget=200)
    fresh_heading = '[board {"op": "query", "filter": "stale"}]\n'
    context.observe(2, "board", fresh_heading, fresh)
    projected, obsolete = context.project(original + [active_heading + active.text, fresh_heading + fresh.text], 0)
    assert obsolete == {0: "board"}
    assert "refreshed below" in projected[0] and "Please query BOARD" not in projected[0]
    assert "claim" not in projected[0]


def test_observe_arm_keeps_the_original_snapshot_after_a_fresh_read(tmp_path):
    (tmp_path / "a.py").write_text("X = 1\n", encoding="utf-8")
    context = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    context.consistency = "observe"
    graph = codegraph.build(tmp_path)
    heading = '[read {"address": "a.py"}]\n'
    old = context.read("read", {"address": "a.py"}, graph, 200)
    context.observe(0, "read", heading, old)
    old_text = heading + old.text
    (tmp_path / "a.py").write_text("X = 2\n", encoding="utf-8")
    context.invalidate({"a.py"}, graph, step=1)
    fresh = context.read("read", {"address": "a.py"}, graph, 200)
    context.observe(1, "read", heading, fresh)
    projected, obsolete = context.project([old_text, heading + fresh.text], 0)
    assert obsolete == {0: "source"}
    assert projected == [old_text, heading + fresh.text]
