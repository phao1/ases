import io
import json
import re
import tarfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from ases.bench.schema import RunResult, write_jsonl
from ases.bench.synth.tasks import make_tasks, prepare_workdir
from ases.core.orchestrator import build_index
from ases.core.protocol_stories import STORIES
from ases.ledger import Ledger
from ases.tokens import estimate

REPO = Path(__file__).resolve().parents[1]
WINDOW = 4000
PRIVATE = "/srv/private-build/credentials.txt"
KEY = "sk-" + "sample-fixture-only"
FORMAL_SEED = 4004


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", newline="\n")


def event(step, action, **args):
    return {"step": step, "action": action, "args": args}


def row(task, group, success, trace=(), *, answer="", **meta):
    return RunResult(task.id, group, f"{group}-{task.id}-r0", success, answer_text=answer,
                     meta={"window": 100_000 if group in {"B", "B0"} else WINDOW, **meta, "trace": list(trace)})


def pi_archive(path, run, files):
    events = []
    for i, file in enumerate(files):
        events.extend([
            {"type": "tool_execution_start", "toolCallId": str(i), "toolName": "read", "args": {"path": f"/work/{file}"}},
            {"type": "tool_execution_end", "toolCallId": str(i), "toolName": "read",
             "result": {"content": [{"type": "text", "text": "def saved_read():\n    pass\n"}]}},
        ])
    events.append({"type": "message_end", "message": {"role": "assistant", "content": run.answer_text}})
    with tarfile.open(path, "w:gz") as archive:
        def member(name, content):
            payload = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
        member("pi-example/agent.log", "\n".join(json.dumps(event) for event in events))
        member("pi-example/home/pi/models.json", json.dumps({"baseUrl": f"http://127.0.0.1/r/{run.run_id}/w/100000/v1"}))


@pytest.fixture
def portal_modules(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    import build_portal
    import portal_showcase

    return build_portal, portal_showcase


@pytest.fixture
def history(tmp_path):
    root, seed_dir = tmp_path / "data", tmp_path / "seed"
    tasks = make_tasks(91, 16_000, seed_dir)
    by_id = {task.id: task for task in tasks}
    audit = by_id["s0-t6-m1-01"]
    chain = by_id["s0-t2-k4-01"]
    chain.meta["chain"]["effects"] = ["+ 3", None, None, None]
    short_chain = by_id["s0-t2-k2-01"]
    edit = by_id["s0-t3-k3-01"]
    other_edit = by_id["s0-t3-k4-01"]
    formal = replace(audit, id="excluded-formal-audit", repo_seed=FORMAL_SEED)
    unpaired = replace(audit, id="excluded-unpaired-audit")

    generated = prepare_workdir(audit, seed_dir / "audit")
    index = build_index(generated, llm=None, run_id="fixture", window=WINDOW)
    violation = audit.meta["violations"][0]
    candidate = index.graph.definition("shop." + violation)
    sibling = next(symbol for symbol in index.graph.module_symbols(candidate.id.rpartition(".")[0])
                   if symbol.id != candidate.id and symbol.kind == "function")
    owner = next(region for region in index.regions if candidate.file in region.files)
    trace = [event(0, "ask_region", region=owner.id, question=f"Review these files: {PRIVATE}; api_key={KEY}"),
             event(1, "read_symbol", symbol=candidate.id), event(2, "read_symbol", symbol=sibling.id),
             {"step": 3, "action": "answer", "value": [violation]}]
    runs = []
    for task in (audit, formal, unpaired):
        runs.extend([
            row(task, "C", True, trace, answer=f"ANSWER={violation}", regions=len(index.regions),
                steps=4, map_tokens=estimate(index.repo_map)),
            row(task, "B", task is unpaired, answer="ANSWER=other.item"),
            row(task, "C1", False, [event(0, "grep", pattern=f"^{re.escape('def ' + candidate.id.split('.')[-1])}")],
                answer="ANSWER=other.item"),
        ])
    audit_run, pi_run, no_expert = runs[:3]
    pi_run.meta["source_exp"] = "runs/pi-source"

    for task in (chain, short_chain):
        steps = [event(i, "read_symbol", symbol="shop." + symbol)
                 for i, symbol in enumerate(task.meta["chain"]["steps"])]
        steps.extend([event(len(steps), "calc", expr="3+4"), {"step": len(steps) + 1, "action": "answer", "value": task.answer}])
        runs.append(row(task, "C", True, steps, answer=f"ANSWER={task.answer}"))
        whole = row(task, "B0", True, answer=f"ANSWER={task.answer}")
        whole.n_calls = 1
        runs.append(whole)

    r1, r2 = root / "runs/r1", root / "runs/r2"
    write_jsonl(r2 / "tasks.jsonl", [formal, unpaired, short_chain, audit, chain])
    write_jsonl(r2 / "results.jsonl", [row(audit, "C", False), *runs])
    write_json(r2 / "exp.json", {"tasks": "tasks.jsonl"})
    write_json(r2 / "fidelity.json", {"runs": {
        run.run_id: {"items": [{"item": candidate.id, "s1": visible, "s2": surfaced, "s3": None, "s4": run.success}],
                     "final_extras": [] if run.success else ["other.item"]}
        for run, visible, surfaced in [(audit_run, True, None), (pi_run, False, False), (no_expert, True, None)]
    }})
    ledger = Ledger(r2 / "ledger.jsonl")
    ledger.set_attempt_start(audit_run.run_id, 10)
    ledger.record({"run_id": audit_run.run_id, "ts": 1, "prompt_tokens": 800})
    ledger.record({"run_id": audit_run.run_id, "ts": 10, "status": 400, "rejected": True, "prompt_tokens": 4001})
    ledger.record({"run_id": audit_run.run_id + ".expert", "ts": 11.5, "prompt_tokens": 1500, "completion_tokens": 20})
    for i in range(4):
        ledger.record({"run_id": audit_run.run_id, "ts": 11 + i, "prompt_tokens": 100 + i, "completion_tokens": 20})
    for run in runs:
        if run.task_id == chain.id:
            for i in range(run.n_calls or len(run.meta["trace"])):
                ledger.record({"run_id": run.run_id, "ts": 10 + i, "prompt_tokens": 9000 if run.group == "B0" else 90 + i})
    origin = root / "runs/pi-source"
    origin.mkdir()
    first, second = sorted(index.graph.files, reverse=True)[:2]
    pi_archive(origin / "pi-logs.tgz", pi_run, [first, second])

    edit_trace = [event(0, "replace", file="shop/context.py", old="class Context:", new="class RenamedContext:"),
                  event(1, "run_tests"),
                  event(2, "replace", file="shop/context.py", old="class RenamedContext:", new="class Context:"),
                  event(3, "run_tests")]
    write_jsonl(r1 / "tasks.jsonl", [edit, other_edit])
    write_jsonl(r1 / "results.jsonl", [row(edit, "C", True, edit_trace), row(edit, "C1", True),
                                     row(other_edit, "C", True, edit_trace[:3]), row(other_edit, "A", False)])
    write_json(r1 / "exp.json", {"tasks": "tasks.jsonl"})
    write_json(root / "docs/portal/status.json", {"ratios": [
        {"id": "R1", "exp": "runs/r1", "small": WINDOW, "big": 100_000},
        {"id": "R2", "exp": "runs/r2", "small": WINDOW, "big": 100_000},
    ]})
    return root, audit_run, candidate, (first, second), other_edit


def _all_tags(value):
    if isinstance(value, dict):
        yield from value.get("techniques", [])
        for child in value.values():
            yield from _all_tags(child)
    elif isinstance(value, list):
        for child in value:
            yield from _all_tags(child)


def test_showcase_builds_all_cases_from_public_offline_fixtures(portal_modules, history, tmp_path, monkeypatch):
    portal, showcase = portal_modules
    root, audit_run, symbol, files, edit_task = history

    def forbid_extraction(*_args, **_kwargs):
        pytest.fail("Pi source logs must be streamed")

    monkeypatch.setattr(tarfile.TarFile, "extract", forbid_extraction)
    monkeypatch.setattr(tarfile.TarFile, "extractall", forbid_extraction)
    document = portal.build_portal(root, tmp_path / "out.html", datetime(2026, 12, 4)).read_text(encoding="utf-8")
    payload = json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>', document, re.S)[1])
    data = payload["showcase"]
    assert 'id="technique-showcase"' in document and data["copy"]["title"] in document
    ids = {item["id"] for item in payload["content"]["techniques"]}
    assert set(_all_tags(data["cases"])) == ids
    assert showcase.byte_size(data) <= 250_000
    encoded = json.dumps(data)
    assert all(value not in encoded for value in [PRIVATE, str(tmp_path), "/work/", KEY, "excluded-formal-audit"])
    audit, chain, edit, tree, sim = data["cases"]
    assert (audit["id"], audit["run_id"], len(audit["regions"])) == ("audit", audit_run.run_id, audit_run.meta["regions"])
    assert audit["truth"][0]["item"] == symbol.id
    a, b, c = audit["runs"]
    assert (a["group"], b["group"], c["group"]) == ("C", "C1", "B")
    assert a["steps"][0]["regions"] == [audit["truth"][0]["region"]]
    assert {"shard", "invariant"} <= set(a["steps"][0]["techniques"])
    assert [a["steps"][i]["verification"] for i in (1, 2)] == ["candidate", "sibling"]
    assert a["steps"][1]["address"] == "sym:" + symbol.id
    assert all("merge" in a["steps"][i]["techniques"] for i in (1, 2))
    assert b["steps"][0]["files"] == [symbol.file]
    assert [step["files"][0] for step in c["steps"] if step["action"] == "read"] == list(files)
    assert [step["prompt"] for step in a["steps"]] == [100, 101, 102, 103] and a["max_total"] == 1520
    assert a["funnel"][0]["s2"] is None and a["funnel"][0]["s4"] is True
    assert c["funnel"][0]["loss"] == "never_visible" and c["extras"] == ["other.item"]
    assert chain["task"] == "s0-t2-k4-01" and len({hop["region"] for hop in chain["hops"]}) >= 3
    assert [hop["step"] for hop in chain["hops"]] == [1, 2, 3, 4] and chain["hops"][0]["effect"] == "+ 3"
    assert chain["calculations"][0]["result"] == "3+4 = 7" and chain["whole"]["prompt"] == 9000
    assert chain["answer"] == chain["truth"]
    assert edit["task"] == edit_task.id and edit["files_touched"] == 1
    assert edit["controls"] == [{"group": "A", "run_id": f"A-{edit_task.id}-r0", "success": False}]
    assert [step["ok"] for step in edit["steps"] if step["action"] == "run_tests"] == [True, False, True]
    assert all(len(step["diff"]) <= 6 for step in edit["steps"] if step["action"] == "replace")
    assert tree["task"] == audit["task"] and len(tree["repo_map"]) <= 1500
    assert tree["kind"] == "offline" and tree["map_rebuilt"] is True
    assert any(node["children"] for node in tree["root"]["children"])
    assert all(len(node["previews"]) <= 3 for node in tree["root"]["children"])
    assert sim["kind"] == "simulated" and len(sim["scenarios"]) == len(STORIES) == 7
    assert sim["scenarios"][0]["v2"]["board"][0]["addresses"] == ["sym:rules.amount"]
    assert {item["id"] for item in sim["synthdocs"]["excerpts"]} == {"heading", "key", "symbol"}
    assert "RISK-CAP" in sim["synthdocs"]["excerpts"][0]["source"]
    assert all(len(item["source"].splitlines()) <= 8 for item in sim["synthdocs"]["excerpts"])


def test_omits_mismatched_region_count_and_enforces_cap(portal_modules, history, monkeypatch, caplog):
    portal, showcase = portal_modules
    root, audit_run, _, _, _ = history
    exp = root / "runs/r2"
    rows = portal.load_rows(exp, root)
    next(run for run in rows if run.run_id == audit_run.run_id).meta["regions"] += 1
    source = showcase.Experiment(exp, "R2", WINDOW, 100_000, None, portal.load_tasks(exp, root), rows)
    ledger = portal.task_compare.AttemptLedgers(root)
    assert showcase.audit_cases(source, root, {FORMAL_SEED}, ledger) == []
    assert "region count differs" in caplog.text

    copy = {"title": "技术实例"}
    monkeypatch.setattr(showcase, "MAX_BYTES", showcase.byte_size({"copy": copy, "cases": []}))
    result = showcase.build_showcase(root, (), REPO / "bench/data/synthdocs/dev/tasks.jsonl", {FORMAL_SEED}, ledger, copy, str)
    assert result == {"copy": copy, "cases": []}
    assert "embedded JSON would exceed" in caplog.text


def test_showcase_copy_schema():
    copy = json.loads((REPO / "docs/portal/showcase.json").read_text(encoding="utf-8"))
    assert set(copy["cases"]) == {"audit", "chain", "edit", "tree", "simulation"}
    assert set(copy["cases"]["simulation"]["scenarios"]) == set(STORIES)
    assert set(copy["provenance"]) == {"recorded", "offline", "simulated"}
    assert all(case["title"] and case["takeaway"] for case in copy["cases"].values())

    def strings(value):
        if isinstance(value, dict):
            assert value
            for key, item in value.items():
                assert re.fullmatch(r"[a-z][a-z0-9_]*", key)
                strings(item)
        else:
            assert isinstance(value, str) and value.strip()

    strings(copy)
