"""Branch-specific checks for query-ranked maps and traversal."""

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core.orchestrator import EditOptions, Index, build_index, solve
from ases.core.query_navigation import prioritize
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient


def _index(root: Path) -> Index:
    (root / "billing.py").write_text(
        "".join(f"def fee_{i:02}(): return {i}\n" for i in range(27)) +
        "def settleRefund(): return 9999\n", encoding="utf-8")
    return build_index(root, llm=None, run_id="test", window=10_000, profile="knowledge")


def _action(action: str, **args) -> str:
    return json.dumps({"action": action, "args": args})


def test_query_mode_requires_knowledge_and_is_not_the_default() -> None:
    requested = Techniques.from_flags(["global_view=query"])
    with pytest.raises(ValueError, match="global_view=query requires index=knowledge"):
        requested.for_run(qa=True, multi_agent=True)
    for qa in (True, False):
        enabled = requested.for_run(default_index="knowledge", qa=qa, multi_agent=True)
        assert enabled.global_view == "query" and enabled.hierarchy
        assert Techniques(index="knowledge").for_run(qa=qa, multi_agent=True).global_view == "on"


def test_unmatched_and_ubiquitous_terms_fall_back_to_static(tmp_path: Path) -> None:
    idx = _index(tmp_path)
    for prompt in ("", "unrelatedterm", "billing", "123 456", "sym"):
        result = prioritize(idx, prompt)
        assert result.repo_map == idx.repo_map and result.tree is idx.knowledge.tree
        assert not result.matched_units and not result.changed_nodes and not result.map_changed


def test_reordered_pages_retain_ids_budgets_and_static_cache(tmp_path: Path) -> None:
    idx = _index(tmp_path)
    original = idx.knowledge.tree.to_data()
    target = "sym:billing.settleRefund"
    assert target not in idx.repo_map
    chosen = prioritize(idx, "Check refund")
    assert chosen.matched_units == 1 and chosen.changed_nodes > 1
    assert chosen.map_changed and target in chosen.repo_map and "9999" not in chosen.repo_map
    assert chosen.tree.nodes[chosen.tree.root].top_units[0] == target
    assert chosen == prioritize(idx, "refund refund")
    for budget in (0, 20, 100, 3000):
        assert tokens.estimate(chosen.tree.render(budget)) <= budget
    for key, node in chosen.tree.nodes.items():
        before = idx.knowledge.tree.nodes[key]
        assert sorted(node.children) == sorted(before.children)
        assert node.links == before.links and node.address == before.address
        if not node.children:
            continue
        shown = []
        for page in range(1, len(node.children) + 1):
            text = chosen.tree.expand(key, page=page, max_tokens=112)
            assert tokens.estimate(text) <= 112
            shown.extend(re.findall(r"(?m)^(n\d+\.[0-9a-f]+)", text))
            if "Next page" not in text:
                break
        assert tuple(shown) == node.children
    assert idx.knowledge.tree.to_data() == original
    assert target not in prioritize(idx, "fee_07").repo_map


def test_qa_expands_then_reads_from_projected_map(tmp_path: Path) -> None:
    idx = _index(tmp_path)
    task = Task("qa", "U2", 0, 0, "What is the refund amount?")
    nav = prioritize(idx, task.prompt)
    region = nav.tree.nodes[nav.tree.root].children[0]
    first = nav.tree.nodes[region].children[0]
    assert first != idx.knowledge.tree.nodes[region].children[0]
    fake = FakeClient([_action("expand", node=region), _action("read", address="sym:billing.settleRefund"),
                       _action("answer", value="9999", evidence=["sym:billing.settleRefund"])])
    out = solve(task, tmp_path, llm=fake, pi=None, index=idx, window=10_000, run_id="qa", multi_agent=False,
                techniques=Techniques(global_view="query"))
    users = [call["messages"][1]["content"] for call in fake.calls]
    assert "sym:billing.settleRefund" in users[0] and "9999" not in users[0]
    assert re.search(r"Children of .*\n" + re.escape(first), users[1])
    assert "return 9999" in users[2]
    assert out.meta["query_navigation"]["map_changed"]
    assert out.meta["map_tokens"] == tokens.estimate(nav.repo_map)
    assert out.meta["source_metrics"]["expansions"] == 1
    assert out.meta["source_metrics"]["retrieval_hits"] == 1


@pytest.mark.parametrize("defer", [True, False])
def test_edit_recomputes_order_after_symbol_change(tmp_path: Path, defer: bool) -> None:
    idx = _index(tmp_path)
    task = Task("edit", "U1", 0, 0, "Rename settleRefund to issueCredit.")
    root = idx.knowledge.tree.root
    fake = FakeClient([_action("replace", file="billing.py", old="settleRefund", new="issueCredit"),
                       _action("expand", node=root), _action("done", summary="Done.")])
    out = solve(task, tmp_path, llm=fake, pi=None, index=idx, window=10_000, run_id="edit", standalone=True,
                techniques=Techniques(global_view="query"), edit_options=EditOptions(defer_index=defer))
    assert "sym:billing.settleRefund" in fake.calls[0]["messages"][1]["content"]
    last = fake.calls[-1]["messages"][1]["content"]
    assert "sym:billing.issueCredit" in last and "sym:billing.settleRefund" not in last
    assert out.meta["query_navigation"]["map_changed"]
    assert "sym:billing.issueCredit" not in idx.repo_map
    assert idx.knowledge.tree.to_data() == build_index(
        tmp_path, llm=None, run_id="edit", window=10_000, profile="knowledge").knowledge.tree.to_data()


def test_cjk_and_tight_map_do_not_copy_user_input(tmp_path: Path) -> None:
    (tmp_path / "rules.md").write_text("".join(f"# Rule {n}\n" for n in range(17)) +
                                        "# 退款政策\n敏感示例正文\n", encoding="utf-8")
    index = build_index(tmp_path, llm=None, run_id="test", window=10_000, profile="knowledge")
    result = prioritize(index, "如何退款？ UNIQUE_MARKER")
    assert result.matched_units == 1 and "退款政策" in result.repo_map
    assert "敏感示例正文" not in result.repo_map and "UNIQUE_MARKER" not in result.repo_map
    small = replace(index, budgets=replace(index.budgets, map_max=40))
    assert tokens.estimate(prioritize(small, "如何退款？").repo_map) <= 40


def test_execution_report_contains_only_fixed_navigation_fields() -> None:
    from ases.eval_metrics import execution_evidence

    counts = {"matched_units": 7, "changed_nodes": 1, "map_changed": False}
    raw = {"global_view": "query", "query_navigation": dict(counts, extra="untrusted address")}
    reported = execution_evidence({"ases": raw})["ases"]
    assert reported["global_view"] == "query" and reported["query_navigation"] == counts
    for bad in (-2, True, "1", 2**65):
        raw["query_navigation"]["matched_units"] = bad
        assert "query_navigation" not in execution_evidence({"ases": raw})["ases"]
