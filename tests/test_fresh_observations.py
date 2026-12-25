"""Replay checks for edit-time copies of source and board observations."""

import json
from dataclasses import replace

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator as core
from ases.core.edit_history import ReadHistory
from ases.core.handoff import Address
from ases.core.handoff_context import PromptView
from ases.core.protocol import Action
from ases.core.protocol_run import ProtocolRun, ToolResult
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index import codegraph


def action(name, **args):
    return json.dumps({"action": name, "args": args})


def test_switch_is_independent_and_resume_safe():
    assert "consistency" not in Techniques().to_dict()
    assert "consistency" not in Techniques.options()
    fresh = Techniques.from_flags(["protocol=v2,consistency=fresh"])
    assert Techniques.parse(fresh.to_dict()) == fresh
    assert replace(fresh, consistency="observe").for_resume() != fresh.for_resume()
    with pytest.raises(ValueError, match="protocol=v2"):
        Techniques(consistency="observe").for_run(multi_agent=True, qa=False)
    with pytest.raises(ValueError, match="consistency"):
        Techniques.from_flags(["consistency=invalid"])


@pytest.mark.parametrize("tool_mode", [True, False])
def test_three_way_edit_trajectory(tmp_path, tool_mode):
    replies = [
        action("read", address="value.py:L1-2"),
        action("grep", pattern="initial"),
        action("board", op="note", text="Old rule", addresses=["value.py:L2-2"]),
        action("board", op="query"),
        action("replace", file="value.py", old="initial", new="current"),
        action("read", address="value.py:L1-2"),
        action("done", summary="Updated"),
    ]
    prompts, outcomes = {}, {}
    for mode in ("auto", "observe", "fresh"):
        root = tmp_path / mode
        root.mkdir()
        code = root / "value.py"
        code.write_text("def rate():\n    return 'initial'\n", encoding="utf-8")
        llm = FakeClient(replies)
        result = core.solve(Task("change", "U1", 0, 0, "Change the rule."), root, llm=llm, pi=None,
                            run_id=mode, standalone=True, window=200_000, state_dir=tmp_path / "state",
                            techniques=Techniques(protocol="v2", consistency=mode),
                            edit_options=core.EditOptions(tool_mode=tool_mode))
        assert result.answer_text == "Updated" and "current" in code.read_text(encoding="utf-8")
        assert len(llm.calls) == len(replies)
        prompts[mode] = [c["messages"][1]["content"] for c in llm.calls]
        outcomes[mode] = result
    assert prompts["auto"] == prompts["observe"]
    assert prompts["observe"][:5] == prompts["fresh"][:5]
    assert "consistency" not in outcomes["auto"].meta
    before, after = (outcomes[m].meta["consistency"] for m in ("observe", "fresh"))
    assert before == {"obsolete_source_views": 2, "obsolete_grep_views": 2,
                      "obsolete_board_views": 4, "obsolete_masked_views": 0}
    assert after == {**before, "obsolete_masked_views": 8}
    for text in prompts["fresh"][-2:]:
        # The edit diff still shows the removed line with a minus sign.
        assert "-    return 'initial'" in text and text.count("return 'initial'") == 1
        assert "Old rule" not in text
        assert "[Stale source" in text and "[Stale grep" in text and "[Stale board" in text
        assert "replace applied" in text and "Stale: 1" in text
    assert prompts["fresh"][-1].count("return 'current'") == 2  # diff and new read
    assert prompts["observe"][-1].count("return 'initial'") == 3  # diff, read and grep
    print("tool_mode", tool_mode, "replayed obsolete views 8 -> 0, user prompt tokens after edit",
          *(sum(tokens.estimate(s) for s in prompts[m][-2:]) for m in ("observe", "fresh")))


def tracked(tmp_path):
    (tmp_path / "a.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("Y = 2\n", encoding="utf-8")
    context = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    context.consistency = "fresh"
    return context, codegraph.build(tmp_path)


def test_stale_source_cannot_verify_a_new_note_or_reenter_after_reversion(tmp_path):
    context, graph = tracked(tmp_path)
    heading = "[read]\n"
    page = context.read("read", {"address": "a.py"}, graph, 200)
    context.observe(0, "read", heading, page)
    old = heading + page.text
    context.delivered(PromptView([old]), 1, 0)
    context.invalidate({"a.py"}, graph, step=2)
    context.invalidate({"a.py"}, graph, step=3)
    context.tool({"op": "note", "text": "replacement", "addresses": ["a.py"]}, graph, step=4, budget=100)
    verify = {"op": "verify", "id": "c000001", "reason": "checked"}
    context.observe(1, "read", heading, page)
    projected, obsolete = context.project([old, old], 0)
    assert obsolete == {0: "source"} and projected[1] == old
    assert sum(context.replay_counts.values()) == 0
    context.delivered(PromptView(projected[:1], obsolete=obsolete), 5, 1)
    assert "before reviewing" in context.tool(verify, graph, step=6, budget=100).text
    context.delivered(PromptView(projected[1:], offset=1), 7, 2)
    assert "verified" in context.tool(verify, graph, step=8, budget=100).text


def test_query_fragments_keep_versions_without_granting_evidence(tmp_path):
    context, graph = tracked(tmp_path)
    context.tool({"op": "note", "text": "first claim " * 20, "addresses": ["a.py"]}, graph, step=0, budget=200)
    result = context.tool({"op": "query"}, graph, step=1, budget=60)
    assert not result.entries and result.revisions == (("c000001", 1),)
    context.observe(7, "board", "[board]\n", result)
    original = ["[board]\n" + result.text]
    context.invalidate({"b.py"}, graph, step=2)
    assert context.project(original, 7) == (original, {})
    (tmp_path / "a.py").unlink()
    context.invalidate({"a.py"}, graph, step=3)
    shown, obsolete = context.project(original, 7)
    assert obsolete == {7: "board"} and "first claim" not in shown[0]
    # Explicitly asking about stale evidence is still possible.
    query = context.tool({"op": "query", "filter": "stale"}, graph, step=4, budget=200)
    context.observe(8, "board", "[board]\n", query)
    assert "[stale]" in context.project(["[board]\n" + query.text], 8)[0][0]


def test_unrelated_files_compaction_and_undelivered_counts(tmp_path):
    context, graph = tracked(tmp_path)
    st = core.LoopState("Compute")
    b = core.Budgets.for_window(10_000)
    for name in ("a.py", "a.py", "b.py"):
        read = Action("read", {"address": name})
        core._observe(st, read, context.read("read", read.args, graph, 100), b, context=context)
    initial = st.observations.copy()
    context.invalidate({"a.py"}, graph, step=1)
    view = PromptView()
    for _ in range(2):
        msgs = core._compose("system", "map", st, 10_000, b, view=view, context=context)
        assert view.offset == 1 and view.obsolete == {1: "source"}
        assert view.observations[1] == initial[-1] and "X = 1" not in msgs[1]["content"]
        assert core._prompt_size(msgs, tool_mode=False) <= 8300
    assert st.observations == initial and sum(context.replay_counts.values()) == 0
    context.delivered(view, 2, 0)
    assert context.replay_counts["obsolete_masked_views"] == 1
    history = ReadHistory()
    history.observe(1, (Address("a.py", 1, 2),), "x" * 5000)
    history.reads[1].fold = True
    history.changed({"a.py"})
    archived = history.project(initial, 0)
    assert "file changed since this read" in archived[1]
    assert context.project(archived, 0)[1] == {0: "source"}


def test_helper_result_only_hidden_when_no_longer_live(tmp_path):
    context, graph = tracked(tmp_path)
    context.tool({"op": "note", "text": "rule", "addresses": ["a.py"]}, graph, step=1, budget=100)
    entry = context.board.entries["c000001"]
    result = ToolResult("rule", entries=(entry,))
    context.observe(0, "consult", "[consult]\n", result)
    original = ["[consult]\nrule"]
    context.board.review(entry.id, "verified", "ok", {"a.py": ((0, 6),)}, step=2)
    assert context.project(original, 0) == (original, {})
    context.board.review(entry.id, "refuted", "wrong", {"a.py": ((0, 6),)}, step=3)
    shown, obsolete = context.project(original, 0)
    assert obsolete == {0: "board"} and "rule" not in shown[0]


def test_grep_is_atomic_across_mixed_hits_and_excludes_unrelated_paths(tmp_path):
    context, graph = tracked(tmp_path)
    action = Action("grep", {"pattern": "="})
    result = core.grep_observation(action, tmp_path, core.Budgets.for_window(10_000))
    assert {hit.path for _, hit in result.hits} == {"a.py", "b.py"}
    context.observe(3, "grep", "[grep]\n", ToolResult(result.text, grep=result))
    original = ["[grep]\n" + result.text]
    context.invalidate({"other.py"}, graph, step=1)
    assert context.project(original, 3) == (original, {})
    context.invalidate({"a.py"}, graph, step=2)
    projected, obsolete = context.project(original, 3)
    assert obsolete == {3: "grep"}
    assert "a.py" not in projected[0] and "b.py" not in projected[0]
    context.delivered(PromptView(projected, offset=3, obsolete=obsolete), 3, 0, graph=graph)
    assert not context._read
