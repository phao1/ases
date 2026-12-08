import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event, Lock, Thread
from textwrap import dedent

import pytest

from ases import cli, platform, tokens
from ases.agents import rlm_repl
from ases.agents.rlm import FINAL_STEP_NOTE, DockerRepl, LocalRepl, RLMConfig, RLMRunner, _compose
from ases.bench import cli_run
from ases.bench.report import build_report
from ases.bench.runners import RunContext, run_many, run_one
from ases.bench.schema import RunResult, Task, read_results, write_jsonl
from ases.gateway.client import ContextOverflow, FakeClient, ProxyClient
from ases.gateway.proxy import make_server
from ases.ledger import Ledger
from ases.repository import tree_sha256


def block(code):
    return f"```repl\n{dedent(code).strip()}\n```"


@pytest.fixture
def task_fixture(tmp_path):
    source = tmp_path / "source"
    (source / "shop").mkdir(parents=True)
    (source / "shop/a.py").write_text("def begin():\n    return 7 * 3\n", encoding="utf-8", newline="\n")
    (source / "shop/b.py").write_text("def end(value):\n    return value * 2\n", encoding="utf-8", newline="\n")
    (source / "tests").mkdir()
    (source / "tests/test_visible.py").write_text("# not in the shop context\n", encoding="utf-8", newline="\n")
    repo = {"kind": "path", "path": str(source), "tree_sha256": tree_sha256(source)}

    def task(kind):
        return Task(f"fixture.{kind}", kind, 0, 0,
                    "What is end(begin())?" if kind == "T2" else "Which functions multiply?",
                    tools_mode="readonly", answer=42 if kind == "T2" else None,
                    meta={"violations": ["shop.a.begin", "shop.b.end"]} if kind == "T6" else {}, repo=repo)

    return task


@pytest.fixture
def gateway(tmp_path, loopback_http):
    @contextmanager
    def start(fake, *, run_id, window, overflow_usage=None):
        ledger = Ledger(tmp_path / "ledger.jsonl")

        def upstream(method, path, body, headers):
            request = json.loads(body)
            assert method == "POST" and path == "/v1/chat/completions"
            assert "tools" not in request
            result = fake.chat(request["messages"], run_id="fake", window=0, max_tokens=request["max_tokens"])
            usage = overflow_usage if request["messages"][0]["content"].startswith("oversized ") else result.usage
            return 200, [("Content-Type", "application/json")], json.dumps({
                "choices": [{"message": {"content": result.text}}], "usage": usage,
            }).encode()

        with make_server(0, "test-placeholder", ledger, 1, upstream=upstream, job_windows={run_id: window}) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                yield ProxyClient(port=server.server_port), ledger
            finally:
                server.shutdown()
                thread.join()

    return start


@pytest.mark.parametrize("kind", ("T2", "T6"))
def test_rlm_reads_chunks_and_grades_final_var(kind, task_fixture, tmp_path):
    combine = "int(pieces[0]) * int(pieces[1])" if kind == "T2" else "pieces"
    fake = FakeClient([
        block('print(context_info["num_files"], sorted(context))'),
        block("chunks = list(context.items())") + "\n" + block(f'''
            pieces = [llm_query(path + "\\n" + text) for path, text in chunks]
            answer = {combine}
        '''),
        *(("21", "2") if kind == "T2" else ("a.begin", "b.end")),
        "FINAL_VAR(answer)",
    ])
    task = task_fixture(kind)
    ctx = RunContext(tmp_path / "exp", Ledger(tmp_path / "ledger.jsonl"), fake, None,
                     small_window=3000, big_window=7000, rlm=RLMRunner(repl=LocalRepl()))
    row = run_one("R", task, ctx)
    assert row.success, (row.error, row.answer_text, row.meta)
    assert row.answer_text == ("ANSWER=42" if kind == "T2" else "ANSWER=a.begin, b.end")
    root_calls = [call for call in fake.calls if call["run_id"] == row.run_id]
    assert len(root_calls) == 3 and {call["window"] for call in fake.calls} == {ctx.small_window}
    initial = root_calls[0]["messages"]
    assert len(initial) == 2 and task.prompt in initial[1]["content"]
    assert '"num_files": 2' in initial[1]["content"] and '"total_tokens":' in initial[1]["content"]
    assert "shop/a.py" in initial[1]["content"] and "return 7 * 3" not in initial[1]["content"]
    assert "2 ['shop/a.py', 'shop/b.py']" in root_calls[1]["messages"][-1]["content"]
    sub_calls = [call for call in fake.calls if call["run_id"].endswith(".sub")]
    assert [c["messages"][0]["content"].splitlines()[0] for c in sub_calls] == ["shop/a.py", "shop/b.py"]
    assert [item["action"] for item in row.meta["trace"]] == ["repl", "repl", "final"]
    assert [item["sub_calls"] for item in row.meta["trace"]] == [0, 2, 0]
    assert row.meta["trace"][0]["stdout_chars"] > 0
    assert not (ctx.exp_dir / "work" / row.run_id).exists()
    edit = task_fixture("T1")
    assert run_one("R", edit, ctx) is None
    assert run_many(["R"], [edit], ctx, results_path=ctx.exp_dir / "results.jsonl") == []


def test_real_repo_context_matches_b0_package_and_tests(tmp_path, monkeypatch):
    pristine = tmp_path / "minipkg-0.1.0"
    for folder in ("minipkg", "test", "examples"):
        (pristine / folder).mkdir(parents=True)
        (pristine / folder / "sample.py").write_text("def total():\n    return 1\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("ASES_REAL_SRC", str(tmp_path))
    task = Task("real", "R6", 0, 0, "Find the changed function", tools_mode="readonly",
                repo={"kind": "real", "name": "minipkg", "version": "0.1.0", "tree_sha256": tree_sha256(pristine)},
                meta={"violations": ["minipkg.sample.total"]})
    fake = FakeClient([block("print(sorted(context))"), "FINAL(sample.total)"])
    ctx = RunContext(tmp_path / "exp", Ledger(tmp_path / "ledger.jsonl"), fake, None,
                     rlm=RLMRunner(repl=LocalRepl()))
    row = run_one("R", task, ctx)
    assert row.success and row.answer_text == "ANSWER=sample.total"
    assert "['minipkg/sample.py', 'test/sample.py']" in fake.calls[-1]["messages"][-1]["content"]


@pytest.mark.parametrize(("size", "pre_rejected"), ((100_000, True), (10_000, False)))
def test_rlm_sub_window_is_enforced_and_metered_as_a_family(gateway, size, pre_rejected):
    window = 2400
    run_id = "R-task.with.dots-r0"

    def respond(messages):
        if messages[0]["role"] == "user":
            return "discarded" if messages[0]["content"].startswith("oversized ") else "8"
        if len(messages) == 2:
            return block(f'''
                print(llm_query("oversized " + "a" * {size}))
                value = llm_query("short")
                print(value)
            ''')
        assert "llm_query error: context window exceeded" in messages[-1]["content"]
        assert "discarded" not in messages[-1]["content"]
        return "FINAL_VAR(value)"

    fake = FakeClient(responder=respond)
    with gateway(fake, run_id=run_id, window=window,
                 overflow_usage={"prompt_tokens": window - 3, "completion_tokens": 4}) as (client, ledger):
        result = RLMRunner(repl=LocalRepl()).run({}, "What is the value?", llm=client, run_id=run_id, window=window)
    assert result.answer_text == "ANSWER=8", result.error
    root = ledger.entries(run_id)
    family = ledger.entries(run_id, family=True)
    assert len(root) == 2 and [entry["run_id"] for entry in family] == [run_id, run_id + ".sub", run_id + ".sub", run_id]
    assert family[1]["rejected"] and family[1].get("pre_rejected", False) is pre_rejected
    assert {entry["window"] for entry in family} == {window}
    assert ledger.summary(run_id, family=True)["max_delivered_tokens"] <= window


def test_root_and_sub_calls_share_the_task_fuse(gateway, task_fixture, tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_C_RUN_CALLS", "2")
    task = task_fixture("T2")
    run_id = f"R-{task.id}-r0"
    fake = FakeClient([block('print(llm_query("one"), llm_query("two"))'), "42"])
    with gateway(fake, run_id=run_id, window=3000) as (client, ledger):
        ctx = RunContext(tmp_path / "exp", ledger, client, None, small_window=3000, rlm=RLMRunner(repl=LocalRepl()))
        row = run_one("R", task, ctx)
    entries = ledger.entries(run_id, family=True)
    assert len(fake.calls) == 2 and row.n_calls == len(entries) == 3
    assert entries[-1]["budget_scope"] == "task" and entries[-1]["run_id"] == run_id + ".sub"
    assert not row.success and row.error == "budget exhausted"
    assert row.meta["max_llm_calls"] == 2 and row.meta["trace"][0]["sub_calls"] == 2


def test_repl_output_and_iteration_caps():
    fake = FakeClient([block('print("字" * 30_000)'), block("#" + "x" * 850)])
    runner = RLMRunner(RLMConfig(max_iterations=2, observation_tokens=50), LocalRepl())
    result = runner.run({}, "Question", llm=fake, run_id="R-cap-r0", window=1800)
    assert "iteration limit" in result.error and result.answer_text == ""
    first, last = fake.calls
    assert FINAL_STEP_NOTE not in first["messages"][-1]["content"]
    output = last["messages"][-1]["content"].removesuffix(FINAL_STEP_NOTE).split("\n", 1)[1]
    assert last["messages"][-1]["content"].endswith(FINAL_STEP_NOTE)
    assert tokens.estimate(output) <= 50 and "stdout truncated" in output
    assert [step["step"] for step in result.trace] == [1, 2]
    assert result.trace[0]["stdout_chars"] == 30_001 and len(result.trace[1]["code"]) == 600


def test_root_trims_oldest_turns_and_retries_exact_overflow():
    history = [("old code", "old output" * 160), ("recent code", "recent output")]
    messages = _compose("instructions", "question", history, 80, last=True)
    assert [message["content"] for message in messages] == [
        "instructions", "question", "recent code", "recent output" + FINAL_STEP_NOTE,
    ]

    def reply(messages):
        if len(messages) > 2:
            raise ContextOverflow("exact proxy rejection")
        if messages[-1]["content"].endswith(FINAL_STEP_NOTE):
            return "FINAL_VAR(saved)"
        return block("saved = 6")

    fake = FakeClient(responder=reply)
    runner = RLMRunner(RLMConfig(max_iterations=2), LocalRepl())
    result = runner.run({}, "Question", llm=fake, run_id="R-retry-r0", window=1800)
    assert result.answer_text == "ANSWER=6" and len(fake.calls) == 3
    assert len(fake.calls[-1]["messages"]) == 2 and fake.calls[-1]["messages"][-1]["content"].endswith(FINAL_STEP_NOTE)
    fake = FakeClient()
    result = runner.run({}, "x" * 8000, llm=fake, run_id="R-overflow-r0", window=1800)
    assert "instructions exceed the context window" in result.error and not fake.calls


def test_repl_syntax_errors_and_invalid_final_var_are_recoverable():
    def reply(messages):
        output = messages[-1]["content"]
        if "Could not read the FINAL_VAR value" in output:
            return "FINAL(details (nested)\nANSWER=4)"
        if "SyntaxError" in output:
            assert "FINAL(0)" in output
            return "FINAL_VAR(undefined)"
        return block("x =") + "\n" + block('print("FINAL(0)")')

    result = RLMRunner(repl=LocalRepl()).run({}, "Question", llm=FakeClient(responder=reply),
                                           run_id="R-recovery-r0", window=2200)
    assert result.answer_text == "details (nested)\nANSWER=4"
    assert [step["action"] for step in result.trace] == ["repl", "repl", "final"]


@pytest.mark.parametrize("stop", ("execution", "total", "cancel"))
def test_repl_process_is_killed_on_timeout_or_cancel(stop, monkeypatch):
    entered, release, cancelled = Event(), Event(), Event()
    processes = []
    popen = subprocess.Popen
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-placeholder")
    monkeypatch.setenv("OTHER_API_KEY", "other-placeholder")

    def start(*args, **kwargs):
        if platform.WINDOWS:
            env = kwargs["env"]
            assert "OTHER_API_KEY" not in env and "DEEPSEEK_API_KEY" not in env
            assert env["USERPROFILE"] == env["HOME"]
            assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            assert kwargs["env"] == {} and kwargs["start_new_session"]
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    def respond(messages):
        if messages[0]["role"] == "system":
            if stop == "cancel":
                return block('llm_query("blocked")')
            if stop == "execution":
                return block("while True:\n    pass")
        entered.set()
        assert release.wait(4)
        return "finished"

    monkeypatch.setattr(rlm_repl.subprocess, "Popen", start)
    runner = RLMRunner(RLMConfig(execution_timeout_s=0.15 if stop == "execution" else 3,
                                 timeout_s=0.5 if stop == "total" else 10), LocalRepl())
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(runner.run, {}, "Question", llm=FakeClient(responder=respond),
                             run_id="R-stop-r0", window=1800, cancelled=cancelled)
        try:
            if stop == "cancel":
                assert entered.wait(3)
                cancelled.set()
            result = future.result(3)
            assert result.error == {"execution": "RLM REPL execution timed out", "total": "RLM timed out",
                                    "cancel": "RLM cancelled"}[stop]
            process, = processes
            assert process.poll() == platform.KILLED_EXIT_CODE
        finally:
            release.set()


def test_docker_command_and_missing_docker_infra(task_fixture, tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_RLM_IMAGE", "python:3.12-alpine-test")
    repl = DockerRepl()
    command = repl.command(tmp_path / "context.json", "test-rlm")
    assert command[:4] == ["docker", "run", "--rm", "-i"]
    assert command[command.index("--network") + 1] == "none" and "--read-only" in command
    assert command[command.index("--memory") + 1] == "1g"
    assert command[command.index("--cpus") + 1] == "1" and command[command.index("--pids-limit") + 1] == "128"
    assert sum(value.endswith(":ro") for value in command) == 2 and repl.image in command
    assert "-e" not in command and "--env" not in command
    assert "--env=HTTPS_PROXY=" in command and "--env=https_proxy=" in command
    assert all(arg.endswith("_PROXY=") or arg.endswith("_proxy=") for arg in command if arg.startswith("--env="))

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-placeholder")
    monkeypatch.setenv("DOCKER_AUTH_CONFIG", "other-placeholder")

    def missing(*args, **kwargs):
        assert kwargs["env"].get("DEEPSEEK_API_KEY") is None
        assert kwargs["env"].get("DOCKER_AUTH_CONFIG") is None
        raise FileNotFoundError("docker")

    monkeypatch.setattr(rlm_repl.subprocess, "Popen", missing)
    fake = FakeClient()
    ctx = RunContext(tmp_path / "exp", Ledger(tmp_path / "ledger.jsonl"), fake, None)
    row = run_one("R", task_fixture("T2"), ctx)
    assert row.error.startswith("infra: Docker executable") and not fake.calls


def test_batch_is_bounded_and_results_keep_input_order():
    barrier = Barrier(4)
    lock = Lock()
    active = peak = 0

    def reply(messages):
        nonlocal active, peak
        if messages[0]["role"] == "user":
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait(3)
                return messages[0]["content"]
            finally:
                with lock:
                    active -= 1
        if len(messages) == 2:
            return block('answers = llm_query_batch([str(i) for i in range(8)])')
        return "FINAL_VAR(answers)"

    runner = RLMRunner(RLMConfig(batch=True), LocalRepl())
    result = runner.run({}, "Question", llm=FakeClient(responder=reply), run_id="R-batch-r0", window=2500)
    assert result.answer_text == "ANSWER=" + ", ".join(map(str, range(8)))
    assert result.trace[0]["sub_calls"] == 8 and peak == 4


def test_run_cli_and_paired_report(task_fixture, tmp_path, monkeypatch):
    from ases.agents.kernels import KERNELS

    t2, t6, edit = (task_fixture(kind) for kind in ("T2", "T6", "T1"))
    tasks = tmp_path / "tasks.jsonl"
    write_jsonl(tasks, [t2, t6, edit])
    fake = FakeClient(["FINAL(42)", "FINAL(a.begin, b.end)"])
    monkeypatch.setattr(cli_run, "ProxyClient", lambda **kwargs: fake)

    def unexpected(*args, **kwargs):
        pytest.fail("R-only runs do not inspect a Pi image")

    monkeypatch.setitem(KERNELS, "pi-docker", unexpected)
    exp = tmp_path / "exp"
    assert cli.main(["run", "--tasks", str(tasks), "--groups", "R", "--exp", str(exp),
                     "--proxy-port", "12345", "--concurrency", "1", "--rlm-local"]) == 0
    rows = read_results(exp / "results.jsonl")
    assert len(rows) == 2 and all(row.success for row in rows)
    assert "| R | T6 | 1 | 100.0%" in (exp / "report.md").read_text(encoding="utf-8")
    report = build_report([t2, t6, edit], rows + [
        RunResult(t2.id, "C", f"C-{t2.id}-r0", True), RunResult(t6.id, "C", f"C-{t6.id}-r0", False),
        RunResult(edit.id, "C", f"C-{edit.id}-r0", True), RunResult(edit.id, "R", f"R-{edit.id}-r0", True),
    ], n_boot=10)
    assert "| T2 | C vs R | 1 | 100% / 100% |" in report
    assert "| T6 | C vs R | 1 | 0% / 100% |" in report
    assert "| Overall | C vs R | 2 | 50% / 100% |" in report and "| T1 | C vs R |" not in report
