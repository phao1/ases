import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace

import pytest

from ases.agents.pi import AgentResult
from ases.bench import runners
from ases.bench.runners import RunContext, RunPlan, run_many, run_one
from ases.bench.schema import RunResult, Task, read_results
from ases.bench.synth.tasks import make_tasks
from ases.core import orchestrator
from ases.core.techniques import Techniques
from ases.gateway.client import BudgetExhausted, FakeClient
from ases.index.codegraph import CodeGraph
from ases.index.partition import Region
from ases.ledger import Ledger


@pytest.fixture(scope="module")
def tasks(tmp_path_factory):
    return make_tasks(1001, 8000, tmp_path_factory.mktemp("runner-tasks"))


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(runners, "cleanup", shutil.rmtree)
    return RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), FakeClient(), None,
                      small_window=11000, big_window=20000)


@pytest.mark.parametrize("kind", ("T2", "T6"))
def test_pi_groups_grade_and_account(ctx, tasks, kind):
    question = next(task for task in tasks if task.type == kind)
    answer_format = "<comma-separated list of module.name>" if kind == "T6" else "<integer>"
    expected = ", ".join(question.meta["violations"]) if kind == "T6" else question.answer
    edit = next(task for task in tasks if task.type == "T1")

    class Pi:
        def run(self, workdir, prompt, cfg, *, run_id):
            assert not (workdir / ".synth_meta.json").exists()
            assert not (workdir / "tests/_hidden").exists()
            if run_id.startswith("A-"):
                assert cfg.window == 11000 and cfg.tools == "read,grep,find,ls"
                assert prompt.startswith(question.prompt) and prompt.endswith(f"ANSWER={answer_format}.")
                answer = f"ANSWER={expected}"
            else:
                assert cfg.window == 20000 and cfg.tools is None
                assert prompt.endswith("one-paragraph summary of the change.")
                for patch in edit.meta["reference_patch"]:
                    path = workdir / patch["file"]
                    path.write_text(path.read_text(encoding="utf-8").replace(patch["old"], patch["new"]), encoding="utf-8", newline="\n")
                answer = "Restored helper."
            ctx.ledger.record(dict(run_id=run_id, prompt_tokens=20123, rejected=True, cost_usd=.1))
            ctx.ledger.record(dict(run_id=run_id, prompt_tokens=512, status=200, cost_usd=.2))
            return AgentResult(answer, 0, .01, workdir / "agent.log", False)

    ctx.pi = Pi()
    for group, task in [("A", question), ("B", edit)]:
        result = run_one(group, task, ctx, rep=2)
        assert result.success, (result.error, result.meta)
        assert result.run_id == f"{group}-{task.id}-r2"
        assert result.n_calls == 2 and result.rejected_calls == 1
        assert result.max_prompt_tokens == 20123 and result.meta["accepted_max_prompt_tokens"] == 512
        assert result.cost_usd == pytest.approx(.3) and result.secs > 0
        assert result.meta["grade_detail"]
        assert not (ctx.exp_dir / "work" / result.run_id).exists()


def test_b0_calls_once_and_skips_edits(ctx, tasks):
    question = tasks[0]
    ctx.llm = FakeClient([f"ANSWER={question.answer}"])
    row = run_one("B0", question, ctx)
    assert row.success
    call, = ctx.llm.calls
    assert call["window"] == ctx.big_window and call["max_tokens"] == 8192
    message, = call["messages"]
    headers = [line for line in message["content"].splitlines() if line.startswith("### ")]
    assert headers == sorted(headers) and "### shop/context.py" in headers
    assert "### tests/" not in message["content"] and question.prompt in message["content"]
    edit = next(t for t in tasks if t.type == "T3")
    assert run_one("B0", edit, ctx) is None
    assert run_many(["B0"], [edit], ctx, results_path=ctx.exp_dir / "results.jsonl") == []
    overflow = run_one("B0", question, replace(ctx, big_window=5000))
    assert overflow.error == "repo exceeds window" and not overflow.success
    assert len(ctx.llm.calls) == 1


def test_b0_schedules_t6_with_the_full_patched_shop(ctx, tasks):
    task = next(task for task in tasks if task.type == "T6" and task.k == 3)
    ctx.llm = FakeClient(["ANSWER=" + ", ".join(task.meta["violations"])])
    [result] = run_many(["B0"], [task], ctx, results_path=ctx.exp_dir / "results.jsonl", keep_workdirs=True)
    assert result.success, (result.error, result.meta)
    [call] = ctx.llm.calls
    assert call["window"] == ctx.big_window
    [message] = call["messages"]
    content = message["content"]
    assert task.prompt in content and content.endswith("ANSWER=<comma-separated list of module.name>.")
    workdir = ctx.exp_dir / "work" / result.run_id
    assert [line for line in content.splitlines() if line.startswith("### ")] == [
        f"### {path.relative_to(workdir).as_posix()}" for path in sorted((workdir / "shop").glob("*.py"))
    ]
    for patch in task.meta["patch"]:
        assert patch["new"] in content and patch["old"] not in content


@pytest.mark.parametrize("kind", ("T2", "U2"))
def test_b0_leaves_omitted_paths_out_of_the_prompt(ctx, kind):
    workdir = ctx.exp_dir / "repo"
    shop = workdir / "shop"
    hidden = shop / "omitted"
    hidden.mkdir(parents=True)
    (shop / "main.py").write_text("EXAMPLE = 1\n", encoding="utf-8", newline="\n")
    (hidden / "nested.py").write_text("EXAMPLE = 2\n", encoding="utf-8", newline="\n")
    single = shop / "skip.py"
    single.write_text("EXAMPLE = 3\n", encoding="utf-8", newline="\n")
    ctx.omit_paths = (single, hidden)
    ctx.llm = FakeClient(["ANSWER=1"])
    task = Task("paths", kind, 0, 0, "Read the available source.")
    row = RunResult(task.id, "B0", "B0-paths-r0", False)

    runners.run_agent(ctx, task, workdir, row)

    [call] = ctx.llm.calls
    [message] = call["messages"]
    content = message["content"]
    assert "### shop/main.py" in content
    assert "shop/skip.py" not in content and "shop/omitted/" not in content


def test_c_solver_receives_public_task_and_small_window(ctx, tasks, monkeypatch):
    task = tasks[0]
    module = ModuleType("ases.core.orchestrator")

    def solve(public, workdir, *, llm, pi, run_id, window, multi_agent, on_region_count, trace=None):
        assert multi_agent is True
        assert trace is not None and hasattr(trace, "spans_path")
        assert public.answer is None and public.meta == {} and public.hidden_tests == {}
        assert public.prompt.startswith(task.prompt) and public.prompt.endswith("ANSWER=<integer>.")
        assert workdir.name == run_id and window == ctx.small_window
        assert llm is ctx.llm and pi is ctx.pi
        on_region_count(2)
        return SimpleNamespace(answer_text=f"ANSWER={task.answer}", meta={"steps": 3})

    module.solve = solve
    monkeypatch.setitem(sys.modules, module.__name__, module)
    row = run_one("C", task, ctx)
    assert row.success and row.meta["steps"] == 3
    assert row.meta["tools_version"] == 2
    ctx.ledger.record(dict(run_id=f"C-{task.id}-r1", status=429, budget_exhausted=True))
    broken = run_one("C", task, ctx, rep=1)
    assert not broken.success and broken.error == "budget exhausted"
    # Usage is available after completion: even a final answer can put the run over budget.
    ctx.ledger.record(dict(run_id=f"C-{task.id}-r2", status=200, cost_usd=.16))
    overspent = run_one("C", task, ctx, rep=2)
    assert not overspent.success and overspent.error == "budget exhausted"


@pytest.mark.parametrize(
    ("group", "regions", "configured", "spent", "caps", "success"),
    [
        ("C", 30, (60, .15), (65, .3), (130, .6), True),
        ("C1", 30, (60, .15), (131, .3), (130, .6), False),
        ("C", 30, (60, .15), (65, .61), (130, .6), False),
        ("C1", 30, (200, .8), (143, .7), (200, .8), True),
        ("C", 12, (60, .15), (61, .1), (None, None), False),
    ],
)
def test_c_task_fuse_uses_regional_limits(ctx, tasks, monkeypatch, group, regions, configured,
                                        spent, caps, success):
    monkeypatch.setenv("ASES_C_RUN_CALLS", str(configured[0]))
    monkeypatch.setenv("ASES_C_RUN_USD", str(configured[1]))
    task = tasks[0]
    run_id = f"{group}-{task.id}-r0"

    def index(workdir, *, llm, run_id, window, cards_dir, **kwargs):
        directory = [Region(f"r{i}", [f"m{i}.py"], 4) for i in range(regions)]
        return orchestrator.Index(CodeGraph(workdir), "map", directory, orchestrator.Budgets.for_window(window))

    def respond(messages):
        assert Ledger(ctx.ledger.path).run_caps(run_id) == (caps if regions > 12 else None)
        calls, usd = spent
        ctx.ledger.record(dict(run_id=run_id + ".expert", cost_usd=usd, status=200))
        for _ in range(calls - 1):
            ctx.ledger.record(dict(run_id=run_id + ".lead", status=200))
        return json.dumps({"action": "answer", "args": {"value": task.answer}})

    monkeypatch.setattr(orchestrator, "build_index", index)
    ctx.llm = FakeClient(responder=respond)
    row = run_one(group, task, ctx)
    assert (row.n_calls, row.cost_usd) == spent
    assert (row.meta.get("max_llm_calls"), row.meta.get("max_cost_usd")) == caps
    assert row.success is success and row.error == ("" if success else "budget exhausted")


def test_concurrent_schedulers_resume_and_recover_partial_line(ctx, tasks):
    path = ctx.exp_dir / "results.jsonl"
    path.write_bytes(b'{"run_i')
    ctx.llm = FakeClient(responder=lambda msgs: next(
        f"ANSWER={t.answer}" for t in tasks[:2] if t.prompt in msgs[0]["content"]))
    interrupted = ctx.exp_dir / "work" / f"B0-{tasks[0].id}-r0"
    interrupted.mkdir(parents=True)
    (interrupted / "stale").touch()

    def schedule():
        return run_many(["B0"], tasks[:2], ctx, reps=2, concurrency=2, results_path=path,
                        keep_workdirs=True)

    with ThreadPoolExecutor(2) as pool:
        rows = sum(pool.map(lambda _: schedule(), range(2)), [])
    assert len(rows) == 4 and all(r.success for r in rows)
    assert len(ctx.llm.calls) == len({r.run_id for r in read_results(path)}) == 4
    assert schedule() == []
    assert interrupted.exists() and not (interrupted / "stale").exists()


def test_budget_stops_new_jobs(ctx, tasks, caplog):
    def spend(messages):
        ctx.ledger.record(dict(run_id=f"B0-{tasks[0].id}-r0", cost_usd=.5))
        return f"ANSWER={tasks[0].answer}"

    ctx.llm = FakeClient(responder=spend)
    path = ctx.exp_dir / "results.jsonl"
    rows = run_many(["B0"], tasks[:3], ctx, concurrency=1, budget_usd=.5, results_path=path)
    assert len(rows) == 1 and read_results(path) == rows
    assert "budget exhausted" in caplog.text and len(ctx.llm.calls) == 1


def test_formal_seed_budget_failure_is_saved_before_stopping(ctx, tasks):
    task = tasks[0]
    run_id = f"B0-{task.id}-r0"

    def deny(messages):
        ctx.ledger.record({"run_id": run_id, "status": 429, "budget_exhausted": True, "budget_scope": "job"})
        raise BudgetExhausted()

    ctx.llm = FakeClient(responder=deny)
    ctx.cancelled = Event()
    techniques = Techniques("code", "v1", "off", "off", "off", "off", "off", "off", "static")
    ctx.plan = RunPlan({("B0", task.type): techniques}, "protocol", "model", (100, .6))
    path = ctx.exp_dir / "results.jsonl"

    [row] = run_many(["B0"], [task], ctx, reps=2, concurrency=1, results_path=path)

    assert ctx.cancelled.is_set() and len(ctx.llm.calls) == 1
    assert row.error == "infra: seed budget exhausted" and read_results(path) == [row]
