"""Hermetic v6 audits using real CLI results and deliberately inconsistent artifacts."""

import json
import time
from contextlib import contextmanager, nullcontext
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ases.bench import cli_run, runners
from ases.bench.schema import Task, write_jsonl
from ases.core import index_cache, orchestrator
from ases.core.messages import Claim, ContextMessage
from ases.core.orchestrator import build_index
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient, ReplyTruncated
from ases.index.partition import Region
from ases.ledger import Ledger
from ases.models import ModelProfile
from scripts.desktop_v6_audit import BASE, FLAGS, Hold, audit_arm
from scripts import desktop_v6_worker as worker
from scripts.desktop_loop_v6 import command


@pytest.fixture
def run(tmp_path, monkeypatch):
    def prepare(task, workdir):
        workdir.mkdir(parents=True)
        for file in ("left.py", "right.py"):
            (workdir / file).write_text("cap = 2\n", encoding="utf-8")

    def build(workdir, exp, **kwargs):
        idx = build_index(workdir, llm=None, **kwargs)
        idx.regions = [Region(side, [f"{side}.py"], 2) for side in ("left", "right")]
        return idx

    monkeypatch.setattr(runners, "prepare_workdir", prepare)
    monkeypatch.setattr(index_cache, "load_or_build", build)
    monkeypatch.setenv("ASES_C_RUN_CALLS", "60")
    monkeypatch.setenv("ASES_C_RUN_USD", "0.15")

    def execute(group="C", *, ask=True, correct=True, limit=False, guard=False, cutoff=0, legacy=False):
        root = tmp_path / "probe" if legacy else tmp_path
        folder = root / group
        path = root / "tasks.jsonl"
        task = Task("public-test", "T2" if guard else "T6", 2002, 900_000, "private task", "readonly",
                    answer=2 if guard else None, meta={} if guard else {"violations": ["left.cap"]})
        write_jsonl(path, [task])
        plan = dict(task_id=task.id, kind=task.type, seed=task.repo_seed, regions=2,
                    tasks_sha256=sha256(path.read_bytes()).hexdigest(), stage="guard" if guard else "probe")
        ledger = Ledger(folder / "ledger.jsonl")
        replies = []
        if ask:
            replies += [json.dumps(dict(action="ask_region", region="left", question="read cap")),
                        ContextMessage("fixture", "board", "finding", [
                            Claim("a", "cap is two", ["left.py:L1-1"], "high", "read", "left.cap")
                        ]).to_json()]
        if limit:
            replies += [json.dumps({"action": "read", "address": "right.py"})] * 22
        else:
            value = 2 if guard else ["left.cap"]
            replies.append(json.dumps(dict(action="answer", value=value if correct else [])))

        if cutoff:
            replies = replies[:2 if ask else 0] + [json.dumps({"action": "read", "address": "right.py"})] * cutoff

        class Metered(FakeClient):
            def chat(self, messages, *, run_id, window, **kwargs):
                truncated = cutoff == len(self.calls) + 1
                ledger.record(dict(run_id=run_id, model="test", ts=time.time(), window=window, status=200,
                                   rejected=False, prompt_tokens=200, completion_tokens=20, cache_hit=150,
                                   cache_miss=50, cost_usd=.001, secs=.01, max_tokens=kwargs["max_tokens"],
                                   **({"reply_truncated": True} if truncated else {})))
                if truncated:
                    raise ReplyTruncated(reasoning_only=True, output_tokens=20)
                return super().chat(messages, run_id=run_id, window=window, **kwargs)

        # Exercise cli_run, run_many, run_one and handoff persistence without binding any port.
        profile = ModelProfile("sample", "https://example.invalid/v1", "test", 200000, price_input=20)
        stub = SimpleNamespace(server_port=1, serve_forever=lambda **kw: None, shutdown=lambda: None)

        def reserve(port, key, log, budget, **options):
            assert options["job_windows"] == {f"{group}-{task.id}-r0": 200000}
            assert budget == .1 and not options.get("estimate_unmetered")
            return nullcontext(stub)

        monkeypatch.setattr(cli_run, "profile_from_args", lambda args: profile)
        monkeypatch.setattr(cli_run, "read_key", lambda *a: None)
        monkeypatch.setattr(cli_run, "make_server", reserve)
        monkeypatch.setattr(worker, "select_profile", lambda *args: profile)
        monkeypatch.setattr(cli_run, "ProxyClient", lambda **kw: Metered(replies))
        monkeypatch.setattr(cli_run, "run_git", lambda cmd, *a, **kw: SimpleNamespace(
            stdout=BASE if cmd == "rev-parse" else ""))
        monkeypatch.setattr(cli_run, "write_report", lambda exp: None)
        if legacy:
            # Exercise the unmodified B exception path with only the old delivery
            # observer enabled. No editing of the result or fabrication of a trace.
            original_qa = orchestrator._solve_qa
            capture = worker.capture

            @contextmanager
            def original_capture():
                with capture() as prompts, patch.object(orchestrator, "_solve_qa", original_qa):
                    yield prompts

            monkeypatch.setattr(worker, "capture", original_capture)
        auth = dict(profile="sample", per_arm=.1, identity=worker.fingerprint(profile))
        assert worker.execute(dict(op="dispatch", folder=str(root), plan=plan, group=group, auth=auth)) == {}
        receipt = json.loads((folder / "delivery.json").read_bytes())
        row = json.loads((folder / "results.jsonl").read_bytes())
        if cutoff:
            assert row["error"] == repr(ReplyTruncated()) and not row["success"] and row["answer_text"] == ""
            if legacy:
                assert not {"terminal", "index_profile", "steps", "trace", "multi_agent", "cards"} & row["meta"].keys()
                state = dict(version=6, base=BASE, state="PENDING_AUDIT", reserved=2,
                             active=["probe", group], dispatched=[["probe", group]], auth=auth,
                             plans={"probe": plan}, arms={"probe": {}}, decisions={})
                (tmp_path / "board.json").write_text(json.dumps(state), encoding="utf-8")
            else:
                info = worker.execute(dict(op="audit", folder=str(root), plan=plan, group=group, auth=auth))
                assert set(info) == {"metrics"} and info["metrics"]["success"] is None
                assert info["metrics"]["failure"]["code"] == "reply_truncated"
        else:
            assert len(receipt["prompts"]) == len(replies) - int(ask)
            assert row["error"] == ("step limit" if limit else "")
        return lambda: audit_arm(folder, plan, group, "sample", .1, "test")
    return execute


def test_real_two_arm_grading_metering_and_handoffs(run):
    solo = run("C1", ask=False, correct=False)
    collab = run()
    _, _, control = solo()
    assert not control["success"] and control["calls"] == 1 and control["expert_calls"] == 0
    row, events, counts = collab()
    assert any(e.dst == "expert:left" for e in events)
    assert counts == dict(success=True, calls=3, expert_calls=1, seconds=row.secs, usd=.003,
                          max_delivered_tokens=220, tokens=660, noncached_tokens=210, unmetered=0,
                          rejected=0, window=200000)


def test_context_pointer_cannot_supply_a_claim_or_replay_another_step(run, tmp_path):
    check = run()
    path = next((tmp_path / "C/handoffs").glob("*.jsonl"))
    events = list(map(json.loads, path.read_bytes().splitlines()))
    pointer = next((e for e in events if "context_address" in e), None)
    if pointer is None:  # The pinned solver predates context-address records.
        assert check()[2]["expert_calls"] == 1
        return
    assert check()[2]["expert_calls"] == 1
    for update in ({"claims": [{"item": "invented"}]}, {"context_address": "ctx:agent#1"}):
        write_jsonl(path, [dict(e, **update) if e is pointer else e for e in events])
        with pytest.raises(Hold, match="unexpected_context_pointer"):
            check()
    write_jsonl(path, [pointer, *events])
    with pytest.raises(Hold, match="unexpected_context_pointer"):
        check()


def test_unused_expert_and_step_limit_do_not_create_a_win(run):
    assert run("C1", ask=False, limit=True)()[2]["success"] is False
    assert run(ask=False)()[2]["expert_calls"] == 0


def test_numeric_guard_regraded(run):
    assert run(guard=True)()[2]["success"] is True


@pytest.mark.parametrize("group,cutoff,steps,role", [
    ("C1", 14, 13, "main"), ("C1", 1, 0, "main"), ("C", 2, 0, "expert"), ("C", 3, 1, "main"),
])
def test_terminal_cutoff_is_not_a_malformed_artifact(run, tmp_path, group, cutoff, steps, role):
    check = run(group, ask=group == "C", cutoff=cutoff)
    row, _, metrics = check()
    assert row.meta["steps"] == len(row.meta["trace"]) == steps
    assert row.meta["index_profile"] == "knowledge" and row.meta["multi_agent"] is (group == "C")
    assert not row.meta["cards"] and "grade_detail" not in row.meta
    assert metrics["success"] is None and metrics["calls"] == cutoff
    failure = metrics["failure"]
    assert failure["code"] == "reply_truncated" and failure["role"] == role
    assert failure["reasoning_only"] and failure["completion_tokens"] == 20
    prompts = json.loads((tmp_path / group / "delivery.json").read_bytes())["prompts"]
    assert len(prompts) == failure["delivered_turns"] == steps + int(role == "expert")


@pytest.mark.parametrize("edit", [
    {"run_id": "C-public-test-r0.verify"}, {"run_id": "unrelated"}, {"window": 1000000},
    {"model": "other"}, {"ts": 0}, {"cost_usd": .5}, {"cost_usd": -1}, {"cache_hit": 500},
    {"status": 500}, {"status": True}, {"usage_estimated": True}, {"unmetered": True},
    {"rejected": True}, {"budget_exhausted": True}, {"completion_tokens": 200000},
    {"prompt_tokens": "200"}, {"cache_hit": 149, "cache_miss": 51},
])
def test_ledger_drift_holds_arm(tmp_path, run, edit):
    check = run()
    ledger = tmp_path / "C" / "ledger.jsonl"
    rows = list(map(json.loads, ledger.read_bytes().splitlines()))
    rows[1].update(edit)
    write_jsonl(ledger, rows)
    with pytest.raises(Hold):
        check()


@pytest.mark.parametrize("case", ["duplicate", "truncated", "origin", "role", "grade", "hand", "count", "task"])
def test_incomplete_or_contradictory_run_is_not_a_loss_or_win(tmp_path, run, case):
    check = run()
    folder = tmp_path / "C"
    path = folder / "results.jsonl"
    data = json.loads(path.read_bytes())
    if case == "duplicate":
        path.write_bytes(path.read_bytes() * 2)
    elif case == "truncated":
        path.write_bytes(path.read_bytes() + b"{")
    elif case == "hand":
        hand = next((folder / "handoffs").glob("*.jsonl"))
        write_jsonl(hand, [r for r in map(json.loads, hand.read_bytes().splitlines()) if r["src"] != "repository"])
    elif case == "task":
        (tmp_path / "tasks.jsonl").write_bytes(b"{}\n")
    else:
        if case == "origin":
            data["meta"]["git_commit"] += "+dirty"
        elif case == "role":
            data["meta"]["multi_agent"] = False
        elif case == "count":
            data["n_calls"] += 1
        else:
            data["success"] = False
        write_jsonl(path, [data])
    with pytest.raises(Hold):
        check()


def test_pair_only_differs_by_group_and_directory(tmp_path, run):
    solo = run("C1", ask=False)
    collab = run()
    path = tmp_path / "C" / "exp.json"
    data = json.loads(path.read_bytes())
    data["context_window"] += 1
    path.write_text(json.dumps(data), encoding="utf-8")
    for check in (solo, collab):
        with pytest.raises(Hold, match="pair_drift"):
            check()


@pytest.mark.parametrize("edit", [
    {"reps": 2}, {"only_ids": None}, {"model_profile": "other"}, {"allow_code_change": True},
    {"budget": .2}, {"small_window": 1000000}, {"git_commit": "f" * 40},
    {"techniques": Techniques.from_flags([FLAGS.replace("resolve=auto", "resolve=off")]).to_dict()},
])
def test_frozen_configuration_even_before_second_arm(tmp_path, run, edit):
    check = run("C1", ask=False)
    path = tmp_path / "C1" / "exp.json"
    settings = json.loads(path.read_bytes())
    settings.update(edit)
    path.write_text(json.dumps(settings), encoding="utf-8")
    with pytest.raises(Hold):
        check()


def test_read_only_inspection_of_legacy_cutoff_keeps_incomplete_fields_unknown(tmp_path, run, monkeypatch):
    check = run("C1", ask=False, cutoff=14, legacy=True)
    with pytest.raises(Hold, match="reply_truncated_without_trace"):
        check()
    monkeypatch.setattr(worker, "select_profile", lambda *args: pytest.fail("profile lookup"))
    monkeypatch.setattr(cli_run, "make_server", lambda *args, **kw: pytest.fail("server start"))

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    result = command(["inspect-failure", "--archive", str(tmp_path)])
    assert snapshot() == before
    assert result["read_only"] and result["state"] == "RUNTIME_ERROR"
    m = result["metrics"]
    assert m["calls"] == 14 and m["success"] is None
    assert m["failure"] == dict(code="reply_truncated", role="main", delivered_turns=13,
                                completed_steps=None, requested_output_limit=1500, completion_tokens=20,
                                reasoning_only=None, has_tool_call=None)
    assert "sample" not in json.dumps(result)
    assert "private task" not in json.dumps(result)


@pytest.mark.parametrize("edit", ["absent", "old", "unmetered", "bogus", "answer", "success", "delivery", "trace"])
def test_legacy_failure_requires_independent_consistent_evidence(tmp_path, run, edit):
    run("C1", ask=False, cutoff=3, legacy=True)
    folder = tmp_path / "probe/C1"
    if edit == "delivery":
        receipt = folder / "delivery.json"
        data = json.loads(receipt.read_bytes())
        data["prompts"].pop()
        receipt.write_text(json.dumps(data), encoding="utf-8")
    elif edit in ("answer", "success", "trace"):
        path = folder / "results.jsonl"
        data = json.loads(path.read_bytes())
        if edit == "trace":
            data["meta"]["trace"] = []
        else:
            data.update({"success": True} if edit == "success" else {"answer_text": "invented"})
        write_jsonl(path, [data])
    else:
        path = folder / "ledger.jsonl"
        calls = list(map(json.loads, path.read_bytes().splitlines()))
        if edit in ("absent", "old"):
            calls[-1].pop("reply_truncated")
            if edit == "old":
                calls[0]["reply_truncated"] = True
        elif edit == "bogus":
            calls[-1]["reply_truncated"] = "true"
        else:
            calls[-1]["unmetered"] = True
        write_jsonl(path, calls)
    with pytest.raises(Hold):
        command(["inspect-failure", "--archive", str(tmp_path)])


def test_terminal_usage_must_match_ledger(run, tmp_path):
    check = run("C1", ask=False, cutoff=2)
    path = tmp_path / "C1/results.jsonl"
    row = json.loads(path.read_bytes())
    row["meta"]["terminal"]["output_tokens"] += 1
    write_jsonl(path, [row])
    with pytest.raises(Hold, match="cutoff_mismatch"):
        check()


def test_success_with_truncated_main_call_is_not_admitted(tmp_path, run):
    check = run("C1", ask=False)
    path = tmp_path / "C1/ledger.jsonl"
    row = json.loads(path.read_bytes())
    row["reply_truncated"] = True
    write_jsonl(path, [row])
    with pytest.raises(Hold, match="conflicting_outcome"):
        check()
