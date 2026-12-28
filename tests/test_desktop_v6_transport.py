"""Exercise the V6 counterfactual and delivery evidence on actual solver turns."""

import json

from ases.bench.grade import grade
from ases.bench.schema import RunResult, Task
from ases.core.handoff import HandoffRecorder, read_events
from ases.core.messages import Claim, ContextMessage
from ases.core.orchestrator import build_index, solve_qa
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from scripts.desktop_v6_audit import FLAGS
from scripts.desktop_v6_delivery import capture
from scripts.desktop_v6_funnel import funnel


def _action(name, **args):
    return json.dumps({"action": name, "args": args})


def test_actual_expert_to_main_delivery_then_recheck_and_incremental_hit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    # Two disjoint findings under the real 200K window and partitioner.
    patch, items = [], []
    for i in range(2):
        file = f"section{i}.py"
        items.append(f"section{i}.cap{i}")
        patch.append(dict(file=file, old="return 7", new="return 11"))
        source = f"def cap{i}():\n    return 11\n" + ("# " + "x" * 96 + "\n") * 1950
        (repo / file).write_text(source, encoding="utf-8")
        # A smaller, compliant sibling fits beside each cap. The combined source exceeds one window.
        sibling = f"def sibling{i}():\n    return 7\n" + ("# " + "y" * 96 + "\n") * 1450
        (repo / f"sibling{i}.py").write_text(sibling, encoding="utf-8")
    task = Task("audit", "T6", 1, 0, "List functions returning more than seven.", "readonly", k=2,
                meta={"patch": patch, "violations": items})
    index = build_index(repo, llm=None, run_id="index", window=200_000, profile="knowledge")
    assert len(index.regions) == 2

    def run(group):
        multi = group == "C"
        replies = []
        for i, item in enumerate(items if multi else items[:1]):
            path = patch[i]["file"]
            address = path + ":L1-2"
            if multi:
                region = next(r.id for r in index.regions if path in r.files)
                claim = Claim(str(i), f"Observed cap{i} returning eleven", [address], "high", "read", item, "positive")
                replies.extend([_action("ask_region", region=region, question=task.prompt),
                                ContextMessage("e", "board", "finding", [claim]).to_json()])
            replies.append(_action("read", address=address))
        replies.append(_action("answer", value=items if multi else items[:1]))
        llm = FakeClient(replies)
        run_id = f"{group}-{task.id}-r0"
        log = tmp_path / f"{group}.jsonl"
        with capture() as receipts:
            outcome = solve_qa(task, repo, index, llm=llm, run_id=run_id, window=200_000,
                               multi_agent=multi, recorder=HandoffRecorder(log, run_id),
                               techniques=Techniques.from_flags([FLAGS]), state_dir=tmp_path / group)
        assert all(call["window"] == 200_000 for call in llm.calls)
        assert ("ask_region" in llm.calls[0]["messages"][0]["content"]) == multi
        assert sum(call["run_id"] == run_id + ".expert" for call in llm.calls) == (2 if multi else 0)
        success, _ = grade(task, outcome.answer_text, repo)
        assert success == multi
        return RunResult(task.id, group, run_id, success, outcome.answer_text), read_events(log), receipts

    solo, solo_events, solo_prompts = run("C1")
    control = funnel(task, repo, solo_events, solo, solo_prompts)
    assert control["expert_calls"] == control["linked"] == 0 and control["final_hits"] == 1
    row, events, prompts = run("C")
    counts = funnel(task, repo, events, row, prompts, solo=solo)
    for stage in ("expert_calls", "expert_regions", "proposed", "grounded", "novel", "delivered",
                  "rechecked", "adopted", "adopted_regions", "final_hits"):
        assert counts[stage] == 2, stage
    assert counts["linked"] == 1
    assert counts["unique_source_estimate"] == counts["expert_source_estimate"] > 200_000
    # Replaying just the claims, addresses and final answer does not prove delivery.
    missing = funnel(task, repo, events, row, [], solo=solo)
    assert missing["delivered"] == missing["adopted"] == missing["linked"] == 0
