import io
import json
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import pytest

from ases import batch, config
from ases.agents.pi import AgentResult
from ases.batch_progress import BatchProgress
from ases.bench import cli_run, runners
from ases.bench.report import paired_comparisons, split_infra
from ases.bench.schema import RunResult, Task, read_results, read_tasks, write_jsonl
from ases.bench.suites import SuiteRegistry
from ases.cli import main
from ases.compare import CompareRuntime
from ases.core.techniques import Techniques
from ases.gateway import proxy
from ases.gateway.client import FakeClient, ProxyClient
from ases.ledger import Ledger
from ases.repository import tree_sha256

from test_compare import TEST_TOKEN, action, repo
from test_portal_live import serve_portal

_ENDPOINT = "https://batch-model.invalid/v1"
_HEADER = "fixture-routing-marker"
_MODEL = "company-free"
_WINDOW = 200_000


@dataclass
class FakeKernel:
    port: int
    directory: Path
    hook: Callable[[str], None]

    def run(self, workdir, prompt, cfg, *, run_id):
        self.hook(run_id)
        answer = ProxyClient(port=self.port).chat([{"role": "user", "content": prompt}],
                                                   run_id=run_id, window=cfg.window)
        return AgentResult(answer.text, 0, 0.01, self.directory / "agent.log", False)


@pytest.fixture
def batch_setup(monkeypatch, tmp_path, local_workspace):
    suite_dir = tmp_path / "suites"
    suite_dir.mkdir()
    monkeypatch.setenv("ASES_SUITES_DIR", str(suite_dir))
    monkeypatch.setenv("ASES_REAL_SRC", str(tmp_path / "no-real-sources"))
    models = tmp_path / "endpoints.json"
    profile = {"base_url": _ENDPOINT, "model": "model-for-tests", "context_window": _WINDOW, "max_retries": 0,
               "label": "公司模型", "free": True, "api_key_env": "ASES_TEST_BATCH_TOKEN",
               "extra_headers": {"X-Route": _HEADER}, "extra_body": {"thinking": {"type": "disabled"}}}
    models.write_text(json.dumps({"profiles": {_MODEL: profile, "priced": {**profile, "free": False,
                                                                           "price_input": 2}}}), encoding="utf-8", newline="\n")
    monkeypatch.setenv("ASES_MODELS_FILE", str(models))
    monkeypatch.setenv("ASES_TEST_BATCH_TOKEN", TEST_TOKEN)
    tasks = [Task(key, "T2", 7, 12_000, f"Which value? {key}", "readonly", answer=1)
             for key in ("one.qa", "two", "three", "four")]
    tasks.append(Task("edit", "T1", 7, 12_000, "Edit a file"))
    suite = suite_dir / "sample.jsonl"
    write_jsonl(suite, tasks)
    trace, responses = [], []

    def answer(messages):
        prompt = str(messages[-1]["content"])
        if "Reply with your reasoning briefly" in prompt and prompt.startswith("Which value?"):
            return "ANSWER=2" if "three" in prompt else "ANSWER=1"
        return action("answer", value=1)

    fake = FakeClient(responder=answer)

    def forward(method, path, body, headers):
        assert method == "POST" and path == "/v1/chat/completions"
        assert headers["Authorization"] == "Bearer " + TEST_TOKEN
        assert headers["X-Route"] == _HEADER
        data = json.loads(body)
        messages = data["messages"]
        if responses and (status := responses.pop(0)) != 200:
            return status, [], json.dumps({"error": {"message": f"{_ENDPOINT} {TEST_TOKEN} {_HEADER}"}}).encode()
        result = fake.chat(messages, run_id="upstream", window=_WINDOW)
        content = result.text
        if messages[0]["content"] == "请简短回复 OK。":
            content = "OK"
        if data.get("stream"):
            frame = {"choices": [{"delta": {"content": content}}], "usage": result.usage}
            return 200, [("Content-Type", "text/event-stream")], f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode()
        message = {"content": content}
        if data.get("tools"):
            message["tool_calls"] = [{"type": "function", "function": {"name": "ases_probe", "arguments": "{}"}}]
        return 200, [("Content-Type", "application/json")], json.dumps({
            "choices": [{"message": message}], "usage": result.usage,
        }).encode()

    monkeypatch.setattr(proxy, "_url_upstream", lambda endpoint, profile: forward)

    def runtime(hook=None):
        def factory(group, port, directory, cancelled):
            def run(run_id):
                trace.append(run_id)
                if hook is not None:
                    hook(run_id, cancelled)
            return FakeKernel(port, directory, run)
        return CompareRuntime(pi_factory=factory, isolation="none")

    spec = {"suite": "local/sample.jsonl", "model_profile": _MODEL, "kernel": "pi",
            "small_window": 30_000, "big_window": 50_000, "groups": ["C", "B"],
            "concurrency": 1, "isolation": "none"}
    return runtime, spec, suite, trace, fake, responses


def _get(request, path):
    status, body = request("GET", path)
    assert status == 200, body
    return body


def _post(request, path, data, code=202):
    status, body = request("POST", path, data, authorized=True)
    assert status == code, body
    return body


def _await(request, path, state):
    until = time.monotonic() + 8
    while time.monotonic() < until:
        value = _get(request, path)
        if value["status"] == state:
            return value
        if value["status"] in {"failed", "budget_exhausted"}:
            pytest.fail(str(value))
        time.sleep(.02)
    pytest.fail(f"等待任务状态 {state} 超时，当前状态 {value}")


def test_registry_matches_the_checked_in_development_sets(batch_setup, tmp_path, capsys):
    _, _, suite, _, _, _ = batch_setup
    registry = SuiteRegistry()
    suites = {entry["id"]: entry for entry in registry.options()}
    assert {key: entry["task_count"] for key, entry in suites.items() if not key.startswith("local/")} == {
        "s0": 36, "s0-180k": 36, "s0-900k": 36, "s0-900k-edit": 24, "s1": 24, "synthdocs": 10,
        "synthdocs-cross": 40,
    }
    assert "约 15 万 token" in suites["s0-180k"]["description"]
    assert "约 74 万 token" in suites["s0-900k"]["description"]
    assert suites["synthdocs-cross"]["available"] and suites["s0-900k-edit"]["available"]
    assert {task.type for task in registry.tasks(registry.get("synthdocs-cross"))} == {"T7", "T8"}
    assert not suites["s1"]["available"] and "ASES_REAL_SRC" in suites["s1"]["reason"]
    assert registry.get(str(suite)).id == "local/sample.jsonl"
    hidden = suite.parent / "held-out"
    hidden.mkdir()
    write_jsonl(hidden / "private.jsonl", read_tasks(suite))
    assert {entry["id"] for entry in registry.options()} == suites.keys()
    for path in (hidden / "private.jsonl", tmp_path / "outside.jsonl"):
        with pytest.raises(ValueError, match="找不到"):
            registry.get(str(path))
    assert main(["suites"]) == 0
    output = capsys.readouterr().out
    assert "规格对照\t10 题" in output
    assert "synthdocs-cross\t多份资料对照\t40 题" in output


def test_registry_rejects_symlinked_suites(batch_setup, symlink):
    _, _, suite, _, _, _ = batch_setup
    link = suite.parent / "linked.jsonl"
    symlink(link, suite.name)
    registry = SuiteRegistry()
    assert all(entry["id"] != "local/linked.jsonl" for entry in registry.options())
    with pytest.raises(ValueError, match="找不到"):
        registry.get(str(link))


@pytest.mark.parametrize("suite_id", ["synthdocs-cross", "local/sample.jsonl"])
def test_batch_and_run_share_auto_techniques_and_cross_checkout(
        serve_portal, batch_setup, tmp_path, monkeypatch, suite_id):
    runtime, spec, _, _, fake, _ = batch_setup
    registry = SuiteRegistry()
    suite = registry.get(suite_id)
    cross_task = registry.tasks(registry.get("synthdocs-cross"))[0]
    tasks = [cross_task]
    if suite_id != "synthdocs-cross":
        tasks.insert(0, registry.tasks(suite)[0])
        write_jsonl(suite.path, tasks)

    def answer(messages):
        task = next(task for task in tasks if task.prompt in messages[-1]["content"])
        return action("answer", value=task.meta["violations"] if task.type == "T7" else task.answer)

    cross_trees = []
    prepare = runners.prepare_workdir

    def capture_tree(task, dest, **kwargs):
        root = prepare(task, dest, **kwargs)
        if task == cross_task:
            cross_trees.append(tree_sha256(root))
        return root

    fake.responder = answer
    monkeypatch.setattr(runners, "prepare_workdir", capture_tree)
    monkeypatch.setattr(cli_run, "resolve_kernel", lambda _: None)
    monkeypatch.setattr(cli_run, "ProxyClient", lambda **_: fake)
    with serve_portal(runtime()) as request:
        job_id = _post(request, "/api/batches", {
            **spec, "suite": suite_id, "groups": ["C"], "selection": {"mode": "first", "limit": len(tasks)},
        })["id"]
        job = _await(request, f"/api/batches/{job_id}", "completed")
        assert job["spec"]["techniques"] == asdict(Techniques())
    batch_exp = tmp_path / "portal-batches" / job_id
    assert read_tasks(batch_exp / "tasks.jsonl") == tasks
    cli_exp = tmp_path / "cli"
    assert main(["run", "--tasks", str(suite.path), "--exp", str(cli_exp), "--groups", "C",
                 "--small-window", str(spec["small_window"]), "--big-window", str(spec["big_window"]),
                 "--model-profile", _MODEL, "--proxy-port", "12345", "--concurrency", "1",
                 "--limit", str(len(tasks))]) == 0

    first, second = cross_trees
    assert first == second
    for left, right in zip(read_results(batch_exp / "results.jsonl"),
                           read_results(cli_exp / "results.jsonl"), strict=True):
        assert left.success and right.success
        assert left.task_id == right.task_id
        assert left.meta["techniques"] == right.meta["techniques"]
        expected = ("knowledge", "v2") if left.task_id == cross_task.id else ("code", "v1")
        assert (left.meta["techniques"]["index"], left.meta["techniques"]["protocol"]) == expected


def test_batch_lifecycle_report_and_export(serve_portal, batch_setup, tmp_path, capsys):
    runtime, spec, _, _, fake, _ = batch_setup
    with serve_portal(runtime()) as request:
        assert request("POST", "/api/batches", spec)[0] == 403
        assert request("GET", "/api/options", headers={"Origin": "http://example.invalid"})[0] == 403
        job_id = _post(request, "/api/batches", {**spec, "budget_usd": 0})["id"]
        path = f"/api/batches/{job_id}"
        job = _await(request, path, "completed")
        assert job["task_count"] == 3 and job["estimated_calls"] == 39
        assert job["free"] and "budget_usd" not in job["spec"] and "cost_usd" not in job["usage"]
        assert job["groups"]["C"]["passes"] == 3
        assert job["groups"]["B"]["failures"] == 1
        assert job["usage"]["calls"] == 6 and job["usage"]["tokens"] > 0
        assert job["groups"]["B"]["max_tokens"] > 0 and job["groups"]["C"]["window"] == 30_000
        assert not job["can_resume"] and not job["can_retry"]
        assert _get(request, "/api/batches")["batches"][0]["id"] == job_id
        assert _get(request, "/api/jobs")["jobs"][0]["kind"] == "batch"
        report = _get(request, job["report"])
        assert report["small_sample"] and report["pairs"][0]["pairs"] == 3
        assert report["by_type"]["T2"]["B"]["passed"] == 2
        assert report["failures"] == [{"task_id": "three", "group": "B", "status": "fail",
                                       "reason": "答案与评分要求不符", "rep": 0}]
        text = _get(request, job["report_md"])
        assert "题数太少，不下结论" in text and "单 Agent · 大窗口" in text
        with zipfile.ZipFile(io.BytesIO(_get(request, job["export"]))) as archive:
            assert "manifest.json" in archive.namelist()
            assert any(name.endswith("/results.jsonl") for name in archive.namelist())
            for name in archive.namelist():
                payload = archive.read(name).decode()
                assert all(secret not in payload for secret in (TEST_TOKEN, _ENDPOINT, _HEADER, "Which value?"))

    exp = tmp_path / "portal-batches" / job_id
    assert (exp / "report.md").read_text(encoding="utf-8") == text
    tasks = read_tasks(exp / "tasks.jsonl")
    valid, _ = split_infra(read_results(exp / "results.jsonl"))
    pair = next(paired_comparisons(tasks, valid, scopes=("Overall",)))
    assert report["pairs"][0]["delta"] == pair.delta
    assert report["pairs"][0]["interval"] == list(pair.interval)
    assert report["pairs"][0]["sign_p"] == pair.sign_p
    assert main(["report", "--exp", str(exp)]) == 0
    assert "Paired comparisons" in (exp / "report.md").read_text(encoding="utf-8")
    assert len(fake.calls) == 6
    capsys.readouterr()


def test_batch_cancel_then_resume_after_portal_restart(serve_portal, batch_setup, tmp_path, monkeypatch, repo):
    runtime, spec, _, trace, fake, _ = batch_setup
    spec["techniques"] = {"protocol": "v2", "verify": "off"}
    started = threading.Event()
    stopped = threading.Event()

    def hold(_run_id, cancelled):
        started.set()
        if cancelled.wait(8):
            stopped.set()
            raise OSError("kernel stopped")

    with serve_portal(runtime(hold)) as request:
        job_id = _post(request, "/api/batches", spec)["id"]
        path = f"/api/batches/{job_id}"
        assert started.wait(5)
        with monkeypatch.context() as patch:
            patch.setattr(Ledger, "entries", lambda *args, **kwargs: pytest.fail("Progress reread the ledger"))
            for _ in range(3):
                live = _get(request, path)
                assert live["status"] == "running" and live["groups"]["C"]["done"] == 1
                assert live["running"][0]["group"] == "B" and live["running"][0]["elapsed_s"] >= 0
                assert live["eta_s"] is None
            assert _get(request, live["report"])["groups"]["C"]["passed"] == 1
        second = _post(request, "/api/batches", spec)["id"]
        assert _get(request, f"/api/batches/{second}")["status"] == "queued"
        compare = _post(request, "/api/jobs", {
            "repo": str(repo), "mode": "qa", "prompt": "Which value?", "groups": ["C"],
            "model_profile": _MODEL, "kernel": "pi", "small_window": 30_000, "big_window": 50_000,
        })["id"]
        assert _get(request, f"/api/jobs/{compare}")["status"] == "queued"
        assert _post(request, f"/api/jobs/{compare}/cancel", {}, 200)["status"] == "cancelled"
        assert _post(request, f"/api/batches/{second}/cancel", {}, 200)["status"] == "cancelled"
        _post(request, f"/api/batches/{second}/resume", {})
        assert _post(request, f"/api/batches/{second}/cancel", {}, 200)["status"] == "cancelled"
        assert _post(request, path + "/cancel", {}, 200)["status"] in {"cancelling", "cancelled"}
        assert stopped.wait(5)
        assert _await(request, path, "cancelled")["can_resume"]

    exp = tmp_path / "portal-batches" / job_id
    state = json.loads((exp / "job.json").read_text(encoding="utf-8"))
    state["status"] = "running"
    (exp / "job.json").write_text(json.dumps(state), encoding="utf-8", newline="\n")
    for filename in ("results.jsonl", "ledger.jsonl"):
        with (exp / filename).open("ab") as stream:
            stream.write(b'{"unfinished"')
    with serve_portal(runtime()) as request:
        status = _get(request, path)
        assert status["status"] == "interrupted" and status["can_resume"]
        assert status["groups"]["C"]["done"] == 1
        _post(request, path + "/resume", {})
        final = _await(request, path, "completed")
        assert not final["can_resume"] and final["usage"]["calls"] == 6
        assert final["spec"]["techniques"] == asdict(Techniques(protocol="v2", verify="off"))
    assert trace.count("B-one.qa-r0") == 2
    rows = read_results(exp / "results.jsonl")
    assert sum(row.run_id == "C-one.qa-r0" for row in rows) == 1
    for row in rows:
        if row.group == "C":
            assert row.meta["techniques"]["protocol"] == "v2"
            assert row.meta["techniques"]["verify"] == "off"
    assert Techniques.parse(json.loads((exp / "exp.json").read_text(encoding="utf-8"))["techniques"]) == Techniques(protocol="v2", verify="off")
    state = json.loads((exp / "job.json").read_text(encoding="utf-8"))
    state["status"] = "running"  # The worker died between the last result and publishing the report.
    (exp / "job.json").write_text(json.dumps(state), encoding="utf-8", newline="\n")
    initial_calls = len(fake.calls)
    with serve_portal(runtime()) as request:
        interrupted = _get(request, path)
        assert interrupted["status"] == "interrupted" and interrupted["can_resume"]
        _post(request, path + "/resume", {})
        _await(request, path, "completed")
    assert len(fake.calls) == initial_calls


def test_retry_only_infra_and_status_cache(serve_portal, batch_setup, tmp_path, monkeypatch):
    runtime, spec, _, _, _, failures = batch_setup
    failures.extend([503])
    reads = []
    original = batch.records

    def watched(path, **kwargs):
        if path.name == "ledger.jsonl":
            reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(batch, "records", watched)
    with serve_portal(runtime()) as request:
        job_id = _post(request, "/api/batches", spec)["id"]
        path = f"/api/batches/{job_id}"
        job = _await(request, path, "completed")
        assert job["can_retry"] and job["groups"]["C"]["infra_errors"] == 1
        assert _get(request, job["report"])["groups"]["C"]["scored"] == 2
        for _ in range(4):
            _get(request, path)
        assert len(reads) <= 1
        _post(request, path + "/retry", {})
        final = _await(request, path, "completed")
        assert not final["can_retry"]
        assert final["groups"]["C"]["passes"] == 3
        assert final["groups"]["B"]["failures"] == 1
        assert final["usage"]["calls"] == 7
        _post(request, path + "/retry", {}, 400)
    rows = read_results(tmp_path / "portal-batches" / job_id / "results.jsonl")
    assert len(rows) == 7 and len({row.run_id for row in rows}) == 6
    assert rows[-1].run_id == rows[0].run_id


def test_legacy_batch_retries_with_saved_switches(serve_portal, batch_setup, tmp_path):
    runtime, spec, _, _, _, failures = batch_setup
    failures.append(503)
    techniques = asdict(Techniques(index="knowledge", protocol="v2"))
    with serve_portal(runtime()) as request:
        job_id = _post(request, "/api/batches", {
            **spec, "groups": ["C"], "selection": {"mode": "first", "limit": 1}, "techniques": techniques,
        })["id"]
        path = f"/api/batches/{job_id}"
        assert _await(request, path, "completed")["can_retry"]

    exp = tmp_path / "portal-batches" / job_id
    state = json.loads((exp / "job.json").read_text(encoding="utf-8"))
    state["spec"]["techniques"] = ["knowledge", "shared-board"]
    (exp / "job.json").write_text(json.dumps(state), encoding="utf-8", newline="\n")
    manifest = json.loads((exp / "exp.json").read_text(encoding="utf-8"))
    del manifest["techniques"]
    manifest.update(index_profile="knowledge", protocol="v2")
    (exp / "exp.json").write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
    [row] = read_results(exp / "results.jsonl")
    row.meta = {"protocol": "v2"}  # An old failure before the solver recorded its index.
    write_jsonl(exp / "results.jsonl", [row])

    with serve_portal(runtime()) as request:
        assert _get(request, path)["spec"]["techniques"] == techniques
        _post(request, path + "/retry", {})
        assert _await(request, path, "completed")["groups"]["C"]["passes"] == 1
    _, retried = read_results(exp / "results.jsonl")
    assert retried.meta["techniques"]["index"] == "knowledge"
    assert retried.meta["techniques"]["protocol"] == "v2"


def test_options_budget_and_model_diagnostics(serve_portal, batch_setup, repo):
    runtime, spec, _, _, fake, _ = batch_setup
    with serve_portal(runtime()) as request:
        options = _get(request, "/api/options")
        assert next(item for item in options["model_profiles"] if item["name"] == _MODEL) == {
            "name": _MODEL, "label": "公司模型", "window": _WINDOW, "free": True,
        }
        assert options["defaults"]["selection"] == 3 and options["hints"]["cpus"] > 0
        switches = {item["id"]: (item["name"], item["options"]) for item in options["techniques"]}
        toggle = {"auto": "自动", "on": "开", "off": "关"}
        assert switches == {
            "index": ("资料目录", {"auto": "自动", "code": "只看代码", "knowledge": "代码和文档一起"}),
            "protocol": ("交流方式", {"auto": "自动", "v1": "各写各的", "v2": "共享白板"}),
            "consult": ("互相提问", toggle), "sweep": ("逐块通读", toggle),
            "verify": ("交卷前核对", toggle), "global_view": ("先看全貌", toggle),
            "recursive": ("大块继续拆", toggle), "resolve": ("说法不一时复核", toggle),
            "split": ("分块方式", {"auto": "自动", "static": "固定分块", "question": "按问题分",
                                  "directory": "按路径分", "random": "固定随机分块"}),
        }
        assert all(item["explain"] for item in options["techniques"])
        assert request("POST", "/api/models/test", {"name": _MODEL})[0] == 403
        for extra in ({"base_url": _ENDPOINT}, {"api_key": TEST_TOKEN}, {"extra_headers": {"a": _HEADER}}):
            _post(request, "/api/models/test", {"name": _MODEL, **extra}, 400)
            _post(request, "/api/batches", {**spec, **extra}, 400)
        assert not fake.calls
        check = _post(request, "/api/models/test", {"name": _MODEL}, 200)
        assert check["ok"] and len(check["lines"]) == 5
        for invalid in ({"suite": "../outside.jsonl"}, {"groups": ["B"]}, {"kernel": "custom"},
                        {"small_window": 0}, {"big_window": _WINDOW + 1}, {"reps": True}, {"concurrency": 0},
                        {"techniques": ["other"]}, {"selection": {"mode": "ids", "ids": ["missing"]}},
                        {"selection": {"mode": "types", "types": ["T1"]}, "groups": ["C", "B0"]}):
            _post(request, "/api/batches", {**spec, **invalid}, 400)
        for invalid, hint in (
            ({"techniques": {"consult": "on"}}, "共享白板"),
            ({"techniques": {"index": "code", "global_view": "on"}}, "代码和文档一起"),
            ({"techniques": {"protocol": "v2", "consult": "on"}, "groups": ["C", "C1"]}, "区域专家"),
            ({"techniques": {"sweep": "on"}, "selection": {"mode": "all"}}, "问答题"),
        ):
            assert hint in _post(request, "/api/batches", {**spec, **invalid}, 400)["error"]
        assert _get(request, "/api/batches")["batches"] == []
        priced = {**spec, "model_profile": "priced"}
        _post(request, "/api/batches", {**priced, "budget_usd": 1}, 400)
        _post(request, "/api/batches", {**priced, "budget_usd": 4, "confirm_cost": True}, 400)
        priced_job = _post(request, "/api/batches", {**priced, "budget_usd": 1, "confirm_cost": True,
                                                     "selection": {"mode": "ids", "ids": ["two"]}})["id"]
        status = _await(request, f"/api/batches/{priced_job}", "completed")
        assert not status["free"] and status["usage"]["cost_usd"] > 0
        initial_calls = len(fake.calls)
        zero = _post(request, "/api/batches", {**priced, "budget_usd": 0, "confirm_cost": True})["id"]
        assert _await(request, f"/api/batches/{zero}", "budget_exhausted")["usage"]["calls"] == 0
        assert len(fake.calls) == initial_calls
        comparison = {"repo": str(repo), "mode": "qa", "prompt": "Which value?", "groups": ["C"],
                      "model_profile": _MODEL, "kernel": "pi", "small_window": 30_000, "big_window": 50_000}
        compare_id = _post(request, "/api/jobs", comparison)["id"]
        compare_job = _await(request, f"/api/jobs/{compare_id}", "completed")
        assert compare_job["spec"]["model_profile"] == _MODEL and compare_job["spec"]["free"]
        history = _get(request, "/api/jobs")["jobs"]
        assert [job["kind"] for job in history] == ["compare", "batch", "batch"]
        payload = json.dumps([options, check, status, compare_job, history])
        for secret in (TEST_TOKEN, _ENDPOINT, _HEADER, "ASES_TEST_BATCH_TOKEN", "extra_headers", "base_url"):
            assert secret not in payload


def test_progress_eta_after_three_results():
    tasks = [Task(str(i), "T2", 0, 0, "Find the value.", answer=1) for i in range(8)]
    progress = BatchProgress(tasks, ("C",), small_window=1000, big_window=2000, reps=1, concurrency=2, free=True)
    for i, seconds in enumerate((5, 3, 40)):
        progress.finish(RunResult(str(i), "C", f"C-{i}-r0", True, secs=seconds))
        assert progress.snapshot(active=True)["eta_s"] == (12.5 if i == 2 else None)
    assert progress.snapshot(active=False)["eta_s"] is None
