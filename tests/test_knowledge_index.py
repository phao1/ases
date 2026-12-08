"""Bounded tree expansion, incremental reuse and profile integration."""

import json
import re
from collections import Counter
from pathlib import Path

from ases import cli, cli_compare, cli_solve, tokens
from ases.bench.runners import RunContext, run_agent
from ases.bench.schema import RunResult, Task
from ases.core import index_cache, orchestrator
from ases.core.experts import ask_region
from ases.gateway.client import FakeClient
from ases.knowledge.graph import build
from ases.knowledge.tree import FANOUT
from ases.knowledge.view import build_view
from ases.ledger import Ledger


def _build(root: Path, **kwargs) -> orchestrator.Index:
    return orchestrator.build_index(root, llm=kwargs.pop("llm", None), run_id="sample",
                                    window=10_000, profile="knowledge", **kwargs)


def _action(action: str, **args) -> str:
    return json.dumps({"action": action, "args": args})


def _repo(root: Path) -> None:
    root.mkdir(exist_ok=True)
    (root / "rules.md").write_text("# Billing\n## Settled refunds\nSettled refunds must be zero.\n", encoding="utf-8", newline="\n")
    (root / "billing.py").write_text("def refund():\n    return 5\n", encoding="utf-8", newline="\n")
    (root / "settings.json").write_text('{"handler": "billing.refund"}', encoding="utf-8", newline="\n")


def test_tree_has_bounded_fanout_and_complete_paged_navigation(tmp_path: Path) -> None:
    for i in range(150):
        (tmp_path / f"subject-{i:03}.txt").write_text(f"Topic {i}\n" + "a whole paragraph " * 4, encoding="utf-8", newline="\n")
    (tmp_path / "guide.md").write_text("".join(f"# Subject {i}\nDetails for topic {i}.\n" for i in range(155)), encoding="utf-8", newline="\n")
    graph = build(tmp_path)
    view = build_view(graph, region_cap=20, window=10_000, run_id="test")
    tree = view.tree
    assert len(view.regions) > FANOUT ** 2
    assert tokens.estimate(tree.render(100)) <= 100 and tree.root in tree.render(100)
    seen, leaves = set(), Counter()

    def walk(node_id: str) -> None:
        assert node_id not in seen
        seen.add(node_id)
        node = tree.nodes[node_id]
        assert len(node.children) <= FANOUT
        if not node.children:
            leaves[node.address] += 1
            return
        displayed = []
        for page in range(1, len(node.children) + 1):
            result = tree.expand(node.id, page=page, max_tokens=112)
            assert tokens.estimate(result) <= 112
            for line in result.splitlines()[1:]:
                if match := re.match(r"n\d+\.[a-z0-9]+", line):
                    displayed.append(match[0])
            if "Next page" not in result:
                break
        assert tuple(displayed) == node.children
        for child in node.children:
            walk(child)

    walk(tree.root)
    assert seen == tree.nodes.keys()
    assert leaves == Counter(unit.address for units in graph.units.values() for unit in units)
    assert len(tree.nodes[tree.root].children) > 1
    assert "Next page" in tree.expand(next(n.id for n in tree.nodes.values() if len(n.children) == FANOUT),
                                      max_tokens=112)
    assert "must be an integer" in tree.expand(tree.root, page=0)
    assert tree.to_data() == build_view(graph, region_cap=20, window=10_000, run_id="other").tree.to_data()


def test_incremental_tree_reuses_units_and_unaffected_branches(tmp_path: Path) -> None:
    for i in range(30):
        (tmp_path / f"topic-{i:02}.md").write_text(f"# Introduction\nTopic {i}.\n## Rule\nAlways use cents.\n", encoding="utf-8", newline="\n")
    original = build_view(build(tmp_path), region_cap=20, window=10_000, run_id="test")
    changed = tmp_path / "topic-07.md"
    changed.write_text(changed.read_text(encoding="utf-8").replace("cents", "mills"), encoding="utf-8", newline="\n")
    updated = build_view(build(tmp_path), region_cap=20, window=10_000, run_id="test", previous=original)
    before, after = original.tree.nodes, updated.tree.nodes
    assert before.keys() == after.keys()
    changed_id = next(node.id for node in before.values() if node.address == "topic-07.md#introduction/rule")
    parents = {child: node.id for node in before.values() for child in node.children}
    touched = {changed_id}
    while changed_id in parents:
        changed_id = parents[changed_id]
        touched.add(changed_id)
    assert {key for key in before if before[key] is not after[key]} == touched
    rebuilt = build_view(build(tmp_path), region_cap=20, window=10_000, run_id="test")
    assert rebuilt.tree.to_data() == updated.tree.to_data()


def test_incremental_keeps_feasible_regions_when_a_file_grows(tmp_path: Path) -> None:
    for i in range(8):
        (tmp_path / f"{i}.txt").write_text("x" * 28, encoding="utf-8", newline="\n")
    original = build_view(build(tmp_path), region_cap=39, window=10_000, run_id="test")
    (tmp_path / "7.txt").write_text("x" * 31, encoding="utf-8", newline="\n")
    updated = build_view(build(tmp_path), region_cap=39, window=10_000, run_id="test", previous=original)
    assert [r.files for r in updated.regions] == [r.files for r in original.regions]
    assert [r.tokens for r in updated.regions] == [36, 37]
    untouched = next(node for node in original.tree.nodes.values() if node.kind == "region"
                     and node.title.startswith(original.regions[0].id))
    assert updated.tree.nodes[untouched.id] is untouched


def test_halo_expert_sees_neighbor_signature_within_budget(tmp_path: Path) -> None:
    (tmp_path / "shipping.py").write_text("def refund(amount: int):\n    return amount // 7  # BODY_SENTINEL\n"
                                           + "# filler " * 1100, encoding="utf-8", newline="\n")
    (tmp_path / "rules.md").write_text("# Refund Rules\nUse \x60shipping.refund\x60 for settled refunds.\n"
                                       + "Documentation. " * 650, encoding="utf-8", newline="\n")
    plain = _build(tmp_path)
    assert not plain.knowledge.halos
    index = _build(tmp_path, halo_tokens=80)
    assert len(index.regions) == 2
    docs = next(region for region in index.regions if "rules.md" in region.files)
    halo = index.knowledge.halos[docs.id]
    assert "Neighbour context" in halo and "def refund(amount: int)" in halo
    assert tokens.estimate(halo) <= 80 and "BODY_SENTINEL" not in halo
    client = FakeClient(replies=[json.dumps({"answer": "see source", "evidence": ["rules.md:2"]})])
    ask_region(index, tmp_path, docs.id, "Which function should I read?", llm=client, run_id="test", window=10_000)
    [call] = client.calls
    system, user = [message["content"] for message in call["messages"]]
    assert "Use \x60shipping.refund\x60" in user and halo in user and "BODY_SENTINEL" not in user
    assert tokens.estimate(system) + tokens.estimate(user) + call["max_tokens"] <= call["window"]


def test_knowledge_walkthrough_uses_map_then_reads_both_sources(tmp_path: Path) -> None:
    workdir = tmp_path / "work" / "C1-mixed-r0" / "sample"
    workdir.parent.mkdir(parents=True)
    _repo(workdir)
    step = 0

    def respond(messages: list[dict]) -> str:
        nonlocal step
        system, user = [m["content"] for m in messages]
        assert "expand {" in system and "read {" in system
        step += 1
        if step == 1:
            assert "Settled refunds must be zero" not in user and "return 5" not in user
            root = re.search(r"Expand (n\d+\.root)", user)[1]
            return _action("expand", node=root)
        if step == 2:
            region = re.search(r"Children of .*\n(n\d+\.[0-9a-f]+)", user)[1]
            return _action("expand", node=region)
        if step == 3:
            assert "rules.md#billing/settled-refunds" in user and "sym:billing.refund" in user
            return _action("read", address="rules.md#billing/settled-refunds")
        if step == 4:
            assert "3| Settled refunds must be zero." in user
            return _action("read", address="sym:billing.refund")
        assert "3| Settled refunds must be zero." in user and "2|     return 5" in user
        return _action("answer", value="billing.refund violates the settled refund rule by returning 5.",
                       derivation="rules.md#billing/settled-refunds and billing.py:L2-2")

    client = FakeClient(responder=respond)
    task = Task("mixed", "U2", 0, 0, "Does billing follow the documented rule?")
    result = RunResult(task.id, "C1", "C1-mixed-r0", None)
    context = RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), client, None,
                         small_window=10_000, index_profile="knowledge")
    run_agent(context, task, workdir, result)
    assert not result.error and "violates" in result.answer_text
    assert [entry["action"] for entry in result.meta["trace"]] == ["expand", "expand", "read", "read", "answer"]
    for call in client.calls:
        assert sum(tokens.estimate(msg["content"]) for msg in call["messages"]) + call["max_tokens"] <= call["window"]


def test_knowledge_edit_refreshes_addresses(tmp_path: Path) -> None:
    _repo(tmp_path)
    script = iter([
        _action("replace", file="rules.md", old="## Settled refunds", new="## Completed refunds"),
        _action("read", address="rules.md#billing/completed-refunds"),
        _action("done", summary="Updated the heading."),
    ])

    def respond(messages: list[dict]) -> str:
        user = messages[1]["content"]
        if "[read " in user:
            assert "2| ## Completed refunds" in user
        return next(script)

    task = Task("edit", "U1", 0, 0, "Rename the settled refunds heading.")
    outcome = orchestrator.solve(task, tmp_path, llm=FakeClient(responder=respond), pi=None,
                                 run_id="edit", window=10_000, standalone=True, profile="knowledge")
    assert outcome.answer_text == "Updated the heading."


def test_knowledge_summaries_are_opt_in_metered_and_cached(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _repo(root)
    client = FakeClient(responder=lambda _: "Node responsibilities.")
    _build(root, llm=client)
    assert not client.calls
    cache = tmp_path / "summaries"
    full = _build(root, llm=client, summaries=True, cards_dir=cache)
    tree = full.knowledge.tree
    assert len(client.calls) == len(tree.nodes)
    assert {call["run_id"] for call in client.calls} == {"sample.index"}
    assert any("must be zero" in call["messages"][1]["content"] for call in client.calls)
    assert "Node responsibilities" in full.repo_map and "rules.md#billing" in full.repo_map
    leaf = next(node for node in tree.nodes.values() if node.address == "rules.md#billing/settled-refunds")
    assert leaf.address in tree.expand(leaf.id)
    assert all(sum(tokens.estimate(msg["content"]) for msg in call["messages"]) + call["max_tokens"] <= call["window"]
               for call in client.calls)
    again = _build(root, llm=FakeClient(), summaries=True, cards_dir=cache)
    assert again.repo_map == full.repo_map
    source = root / "billing.py"
    source.write_text(source.read_text(encoding="utf-8").replace("return 5", "return 0"), encoding="utf-8", newline="\n")
    incremental = FakeClient(responder=lambda _: "Updated.")
    updated = _build(root, llm=incremental, summaries=True, cards_dir=cache, previous=full)
    assert len(incremental.calls) == sum(node is not tree.nodes[key] for key, node in updated.knowledge.tree.nodes.items())
    assert len(incremental.calls) < len(tree.nodes)


def test_cache_keys_knowledge_by_tree_profile_and_options(tmp_path: Path, monkeypatch) -> None:
    _repo(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "history.log").write_text("This file belongs to the ASES state directory.", encoding="utf-8", newline="\n")
    options = {"run_id": "run", "window": 10_000, "profile": "knowledge"}
    code = index_cache.load_or_build(tmp_path, state, run_id="run", window=10_000)
    first = index_cache.load_or_build(tmp_path, state, **options)
    assert code.profile == "code" and "rules.md" not in code.graph.files
    assert first.profile == "knowledge" and "rules.md" in first.knowledge.graph.files
    assert "state/history.log" not in first.knowledge.graph.files

    build_index = orchestrator.build_index
    prior = []

    def record_build(*args, **kwargs):
        prior.append(kwargs.get("previous"))
        return build_index(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "build_index", record_build)
    cached = index_cache.load_or_build(tmp_path, state, **options)
    assert cached.repo_map == first.repo_map
    assert cached.knowledge.tree.to_data() == first.knowledge.tree.to_data() and not prior
    (tmp_path / "rules.md").write_text("# Billing\n## Settled refunds\nSettled refunds must be five.\n", encoding="utf-8", newline="\n")
    updated = index_cache.load_or_build(tmp_path, state, **options)
    assert len(prior) == 1 and prior[0].knowledge.tree.to_data() == first.knowledge.tree.to_data()
    assert "must be five" in orchestrator.resolve(tmp_path, "rules.md#billing/settled-refunds")
    assert updated.knowledge.tree.nodes[updated.knowledge.tree.root].content_hash != (
        first.knowledge.tree.nodes[first.knowledge.tree.root].content_hash
    )
    halo = index_cache.load_or_build(tmp_path, state, **options, halo_tokens=64)
    assert halo.knowledge.halo_tokens == 64


def test_cli_index_profile_defaults_and_opt_in(tmp_path: Path, monkeypatch) -> None:
    solve, compare = [], []
    monkeypatch.setattr(cli_solve, "_turn", lambda args, *_: solve.append(args.index_profile) or 0)
    monkeypatch.setattr(cli_compare, "estimate", lambda spec, *_, **__: compare.append(spec.index_profile) or {})
    for flags in ([], ["--index-profile", "knowledge"]):
        assert cli.main(["solve", "--workdir", str(tmp_path), "--prompt", "Read.", "--api-key-env",
                         "ASES_TEST_UNUSED", "--upstream-base-url", "http://127.0.0.1:1/v1", *flags]) == 0
        assert cli.main(["compare", "--repo", str(tmp_path), "--prompt", "Read.", "--mode", "qa",
                         "--budget-usd", "1", *flags]) == 0
    assert solve == compare == ["code", "knowledge"]
