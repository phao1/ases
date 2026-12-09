import http.server
import json
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ases import config, platform
from ases.agents.isolation import Isolation
from ases.agents.pi import LocalPiRunner
from ases.bench.real import tree_sha256
from ases.bench.schema import RunResult, Task, read_results
from ases.bench.synth.tasks import prepare_workdir
from ases.cli import main
from ases.compare import CompareRuntime, CompareSpec, ComparisonJob, run_compare
from ases.compare.artifacts import DIFF_LIMIT, _capture, changes
from ases.compare.report import comparison_report, markdown
from ases.compare.source import RepoSource, git_env
from ases.gateway.client import BudgetExhausted, FakeClient, ProxyClient
from ases.gateway.proxy import make_server
from ases.ledger import Ledger

TEST_TOKEN = "compare-test-placeholder"


def action(name, **args):
    return json.dumps({"action": name, "args": args})


@pytest.fixture
def upstream(loopback_http):
    def serve(client: FakeClient, *, usage=None):
        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                assert self.path == "/v1/chat/completions"
                assert self.headers.get("Authorization") == f"Bearer {TEST_TOKEN}"
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert data["thinking"] == {"type": "disabled"}
                response = client.chat(data["messages"], run_id="upstream", window=0,
                                       max_tokens=data["max_tokens"], json_mode="response_format" in data)
                body = json.dumps({"choices": [{"message": {"content": response.text}, "finish_reason": "stop"}],
                                   "usage": usage if usage is not None else {**response.usage, "prompt_cache_hit_tokens": 3}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return loopback_http(Upstream)
    return serve


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "amount.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    return path


def rows(job_dir):
    return {row.group: row for row in read_results(job_dir / "results.jsonl")}


def test_pipe_capture_keeps_bounded_tail(tmp_path):
    command = [sys.executable, "-c", "print('x' * 200_000 + 'final line')"]
    result = _capture(command, tmp_path, Isolation().environment(tmp_path), timeout=10, limit=128,
                      cancelled=threading.Event(), tail=True)
    assert result.exit_code == 0 and result.truncated and result.output.rstrip().endswith("final line")
    assert len(result.output) == 128


def test_copy_and_verify_local_snapshot(repo, tmp_path, monkeypatch):
    for name in (".git", "node_modules", ".venv", "__pycache__", ".env"):
        (repo / name).mkdir()
    source = RepoSource.parse(str(repo))
    pristine = tmp_path / "pristine"
    digest = source.stage(pristine)
    assert digest == tree_sha256(pristine)
    assert {path.name for path in pristine.iterdir()} == {"amount.py"}
    task = Task("task", "U1", 0, 0, "Change the value", repo={
        "kind": "path", "path": str(pristine), "tree_sha256": digest,
    })
    (repo / "amount.py").write_text("VALUE = 99\n", encoding="utf-8", newline="\n")
    work = prepare_workdir(task, tmp_path / "work")
    assert (work / "amount.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    (pristine / "amount.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        prepare_workdir(task, tmp_path / "bad-work")
    assert not (tmp_path / "bad-work").exists()
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setattr(config, "RUNS_DIR", runs)
    with pytest.raises(ValueError, match="inside ASES runs"):
        RepoSource.parse(runs.as_uri())
    with pytest.raises(ValueError, match="readable directory"):
        RepoSource.parse(str(tmp_path / "missing"))


def test_snapshot_keeps_relative_links_and_rejects_external_links(repo, tmp_path, symlink):
    symlink(repo / "alias.py", "amount.py")
    source = RepoSource.parse(str(repo))
    snapshot = tmp_path / "snapshot"
    assert source.stage(snapshot) == tree_sha256(snapshot)
    assert (snapshot / "alias.py").is_symlink()
    assert source.scan("").skipped_files == ["alias.py"]
    symlink(repo / "external.py", tmp_path / "outside.py")
    with pytest.raises(ValueError, match="link leaves"):
        source.stage(tmp_path / "bad-source")


def test_file_url_shallow_git_checkout_at_ref(repo, tmp_path):
    def git(*args):
        return platform.run_git("-C", str(repo), *args, env=git_env(), check=True,
                                capture_output=True, encoding="utf-8").stdout.strip()

    git("init", "-q", "-b", "main")
    git("add", "amount.py")
    git("-c", "user.name=ASES", "-c", "user.email=ases@local", "commit", "-qm", "one")
    revision = git("rev-parse", "HEAD")
    (repo / "amount.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
    git("-c", "user.name=ASES", "-c", "user.email=ases@local", "commit", "-qam", "two")
    bare = tmp_path / "upstream.git"
    git("clone", "-q", "--bare", str(repo), str(bare))
    for ref, expected in ((revision, 1), ("main", 2), ("", 2)):
        path = tmp_path / f"snapshot-{ref or 'head'}"
        digest = RepoSource.parse(bare.as_uri(), ref).stage(path)
        assert (path / "amount.py").read_text(encoding="utf-8") == f"VALUE = {expected}\n"
        assert not (path / ".git").exists() and tree_sha256(path) == digest


def test_unified_diff_uses_relative_names_and_caps_large_patches(repo, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "large.txt").write_text("abcd\n" * 50_000, encoding="utf-8", newline="\n")
    delta = changes(repo, work, tmp_path)
    assert delta.files_changed == ["amount.py", "large.txt"]
    assert "diff --git a/amount.py b/amount.py" in delta.diff
    assert "diff --git a/large.txt b/large.txt" in delta.diff
    assert delta.diff_truncated and len(delta.diff.encode("utf-8")) <= DIFF_LIMIT


def test_cli_estimate_does_not_call_upstream(repo, upstream, monkeypatch, capsys):
    fake = FakeClient()
    with upstream(fake) as port:
        monkeypatch.setenv("ASES_UPSTREAM_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_TOKEN)
        assert main(["compare", "--repo", str(repo), "--prompt", "What is VALUE?", "--mode", "qa",
                     "--groups", "C,B0", "--budget-usd", "1"]) == 0
    estimate = json.loads(capsys.readouterr().out)
    assert estimate["repo_tokens"] > 0 and estimate["estimated_usd"] > 0
    assert [group["group"] for group in estimate["groups"]] == ["C", "B0"]
    assert not fake.calls


def test_cli_compares_c_and_rlm_for_qa(repo, upstream, monkeypatch, tmp_path, capsys):
    (repo / "broken.py").write_bytes(b"\0\xff")
    (repo / "large.txt").write_text("x" * 200_001, encoding="utf-8", newline="\n")
    (repo / ".env").mkdir()
    job = tmp_path / "rlm-job"
    args = ["compare", "--repo", str(repo), "--prompt", "What is VALUE?", "--groups", "C,R",
            "--budget-usd", "1", "--small-window", "5000", "--answer-format", "JSON",
            "--env-file", str(tmp_path / "unused-env-file")]
    with pytest.raises(SystemExit) as exc:
        main([*args, "--mode", "edit"])
    assert exc.value.code == 2 and "R is available only for QA" in capsys.readouterr().err
    assert main([*args, "--mode", "qa"]) == 0
    assert [group["group"] for group in json.loads(capsys.readouterr().out)["groups"]] == ["C", "R"]

    answer = '  {"value": 1}\n'

    def respond(messages):
        if messages[0]["role"] == "user":
            assert messages[0]["content"] == "VALUE = 1\n"
            return answer
        if "persistent Python REPL" in messages[0]["content"]:
            if len(messages) > 2:
                assert "['amount.py']" in messages[-1]["content"]
                return "FINAL_VAR(answer)"
            assert "Use this answer format: JSON" in messages[1]["content"]
            assert "VALUE = 1" not in messages[1]["content"]
            return '```repl\nprint(sorted(context))\nanswer = llm_query(context["amount.py"])\n```'
        return action("answer", value=answer)

    with upstream(FakeClient(responder=respond)) as port:
        monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_TOKEN)
        monkeypatch.setenv("ASES_UPSTREAM_BASE_URL", f"http://127.0.0.1:{port}/v1")
        assert main([*args, "--mode", "qa", "--confirm-cost", "--job-dir", str(job), "--rlm-local"]) == 0

    report = json.loads((job / "report.json").read_text(encoding="utf-8"))
    c, r = report["groups"]
    assert c["answer"] == r["answer"] == answer and c["status"] == r["status"] == "ungraded"
    assert r["window_compliant"] and r["calls"] == 3
    assert r["call_series"][1]["run_id"].endswith(".sub") and r["call_series"][1]["window"] == 5000
    assert r["skipped_files"] == ["broken.py", "large.txt"] and not r["files_changed"]
    assert r["trace"][0]["detail"].startswith("print(sorted(context))")
    assert rows(job)["R"].meta["trace"][0]["sub_calls"] == 1


def test_edit_compares_fake_local_pi_and_ases_through_proxy(repo, upstream, fake_pi, tmp_path, local_workspace):
    pi = fake_pi('''
        import json
        import sys
        from pathlib import Path

        delegated = "Edit ONLY the file" in sys.stdin.read()
        file = Path("amount.py")
        assert file.read_text() == "VALUE = 1\\n"
        file.write_text(f"VALUE = {2 if delegated else 3}\\n")
        print(json.dumps({"type": "message_end", "message": {"role": "assistant",
                          "content": [{"type": "text", "text": "Edited the value."}]}}))
    ''')

    class MeteredPi(LocalPiRunner):
        def run(self, workdir, prompt, cfg, *, run_id):
            ProxyClient(port=self.port).chat([{"role": "user", "content": prompt}], run_id=run_id,
                                             window=cfg.window, max_tokens=cfg.max_output)
            return super().run(workdir, prompt, cfg, run_id=run_id)

    def respond(messages):
        if messages[0]["role"] != "system":
            return "Edit the file."
        if "worker finished" in messages[-1]["content"]:
            return action("done", summary="Updated VALUE to 2.")
        return action("delegate", file="amount.py", instruction="Set VALUE to 2.")

    fake = FakeClient(responder=respond)
    job = tmp_path / "job"
    (repo / "check_value.py").write_text("from amount import VALUE\nassert VALUE == 2\nprint('ok')\n",
                                        encoding="utf-8", newline="\n")
    spec = CompareSpec(str(repo), "Set VALUE to 2.", test_command="python check_value.py")
    with upstream(fake) as port:
        runtime = CompareRuntime(TEST_TOKEN, f"http://127.0.0.1:{port}/v1",
                                 lambda group, port, state, stop: MeteredPi(str(pi), runs_dir=state, port=port, cancelled=stop))
        report = run_compare(spec, job, runtime=runtime)

    assert report["status"] == "completed", report["error"]
    assert report["baseline"]["exit_code"] != 0
    c, b = report["groups"]
    assert c["success"] is True and b["success"] is False
    assert c["answer"] == "Updated VALUE to 2." and b["answer"] == "Edited the value."
    assert c["test"]["output"] == "ok\n"
    assert c["files_changed"] == b["files_changed"] == ["amount.py"]
    assert "amount.py | 2 +-" in c["diff_stat"]
    assert "--- a/amount.py\n+++ b/amount.py" in c["diff"] and "+VALUE = 2" in c["diff"]
    assert "+VALUE = 3" in b["diff"]
    assert c["window_compliant"] and b["window_compliant"]
    assert c["chart"] and c["calls"] == 3 and b["calls"] == 1
    assert c["call_series"][1]["run_id"].endswith(".w1")
    assert c["call_series"][1]["cache_hit"] == 3
    assert c["max_delivered"] < c["window"]
    assert report["c_trace"]["actions"] == {"delegate": 1, "done": 1}
    assert report["ratios"]["cost_c_over_b"] > 0 and report["ratios"]["seconds_c_over_b"] > 0
    assert rows(job)["C"].success
    assert "C 通过测试；B 未通过测试。" in report["takeaway"]
    saved = json.loads((job / "report.json").read_text(encoding="utf-8"))
    assert saved["takeaway"] == report["takeaway"]
    assert [run["status"] for run in saved["groups"]] == ["pass", "fail"]
    document = (job / "report.md").read_text(encoding="utf-8")
    for label in ("# 仓库任务对比", "## C 的步骤轨迹", "| C | 通过 |", "| B | 未通过 |",
                  "### 文件改动", "### 测试结果", "## 原始仓库基线测试"):
        assert label in document
    events = [json.loads(line) for line in (job / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {event["type"] for event in events if event["group"] == "C"} == {"started", "activity", "call", "finished"}
    assert (repo / "amount.py").read_text(encoding="utf-8") == (job / "pristine/amount.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_comparison_report_localizes_takeaway_and_window_check():
    windows = {"C": 30_000, "B0": 40_000}
    job = {
        "id": "sample",
        "spec": {"mode": "qa", "small_window": 30_000, "big_window": 40_000, "test_command": "",
                 "prompt": "读取常量。", "budget_usd": 1},
        "groups": {group: {"status": "completed", "window": window} for group, window in windows.items()},
    }
    rows = {group: RunResult("sample", group, f"{group}-sample-r0", None, "42", secs=4.75,
                             meta={"call_series": [{"prompt_tokens": n - 10, "completion_tokens": 10} for n in calls]})
            for group, calls in {"C": [5_000, 7_000, 6_000, 6_100], "B0": [5_800]}.items()}

    report = comparison_report(job, rows, "completed")
    assert report["takeaway"] == "C 用 4 次调用（单次最多 7.0K ≤ 30K 小窗）作答；B0 用 1 次 5.8K 调用作答；均未评分。"
    c, b0 = report["groups"]
    assert (c["status"], c["seconds"], c["max_delivered"], b0["window_compliant"]) == ("ungraded", 4.75, 7000, True)
    document = markdown(report)
    assert "| C | 未评分 | 4 | 0.000000 | 4.75 | 7,000 / 30,000 | 0 | 窗口内 |" in document
    assert "| 调用序号 | 输入 | 输出 | 缓存命中输入 | 状态 |" in document
    assert "| 2 | 6990 | 10 | 0 | 成功交付 |" in document

    rows["C"].meta["call_series"][1]["prompt_tokens"] = 30_001
    over_window = comparison_report(job, rows, "completed")
    assert "超窗" in over_window["takeaway"] and "| 超窗 |" in markdown(over_window)

    job["groups"]["C"]["window"] = 29_999
    rows["C"].meta["call_series"][1]["prompt_tokens"] = 29_989
    assert "29,999 ≤ 29,999 小窗" in comparison_report(job, rows, "completed")["takeaway"]


@pytest.mark.parametrize("big_window,fits", [(6000, False), (40_000, True)])
def test_qa_whole_repo_window_and_generic_source_tools(repo, upstream, tmp_path, big_window, fits):
    (repo / "main.ts").write_text("export const count = 42;\n", encoding="utf-8", newline="\n")
    (repo / "README.md").write_text("Generated comparison fixture.\n" * 1100, encoding="utf-8", newline="\n")
    (repo / "large.txt").write_text("x" * 200_001, encoding="utf-8", newline="\n")
    (repo / "broken.ts").write_bytes(b"\0\xff")

    def respond(messages):
        content = messages[-1]["content"]
        if messages[0]["role"] == "user":
            assert "### main.ts\nexport const count = 42;" in content
            assert "### amount.py" in content and "### README.md" in content
            assert "### large.txt" not in content and "### broken.ts" not in content
            assert "Use this answer format: JSON" in content
            return '{"count": 42}'
        if "1: export const count = 42;" in content:
            return action("answer", value='{"count": 42}')
        return action("read_file", file="main.ts")

    with upstream(FakeClient(responder=respond)) as port:
        report = run_compare(CompareSpec(str(repo), "What is count?", "qa", ("C", "B0"),
                                         small_window=5000, big_window=big_window, answer_format="JSON"),
                             tmp_path / "job", runtime=CompareRuntime(TEST_TOKEN, f"http://127.0.0.1:{port}/v1"))
    c, b0 = report["groups"]
    assert c["answer"] == '{"count": 42}' and c["success"] is b0["success"] is None
    assert report["c_trace"]["actions"] == {"read_file": 1, "answer": 1}
    assert b0["skipped_files"] == ["broken.ts", "large.txt"]
    if fits:
        assert b0["status"] == "ungraded" and b0["answer"] == c["answer"] and b0["calls"] == 1
    else:
        assert b0["calls"] == 0 and "exceeds the 6,000-token big window" in b0["error"]
        assert "B0 未发起调用" in report["takeaway"] and "B0 失败" in report["takeaway"]


def test_job_budget_stops_scheduling(repo, upstream, tmp_path):
    fake = FakeClient()
    with upstream(fake) as port:
        report = run_compare(CompareSpec(str(repo), "What is VALUE?", "qa", ("C", "B0"),
                                         budget_usd=0.00001, concurrency=1),
                             tmp_path / "job", runtime=CompareRuntime(TEST_TOKEN, f"http://127.0.0.1:{port}/v1"))
    assert report["status"] == "budget_exhausted" and report["cost_usd"] == 0
    c, b0 = report["groups"]
    assert c["call_series"][0]["budget_scope"] == "job"
    assert b0["state"] == "budget_exhausted" and not b0["calls"]
    assert not fake.calls


def test_gateway_reserves_concurrent_spend(upstream, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "is_peak", lambda: True)
    entered, release = threading.Event(), threading.Event()

    def respond(messages):
        entered.set()
        assert release.wait(3)
        return "ok"

    fake = FakeClient(responder=respond)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    cap = .00175
    with upstream(fake, usage={"prompt_tokens": 300, "completion_tokens": 800}) as port:
        with make_server(0, TEST_TOKEN, ledger, cap, upstream_base_url=f"http://127.0.0.1:{port}/v1",
                         job_windows={"C-task-r0": 10_000, "B-task-r0": 10_000}) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
            thread.start()
            try:
                def call(run_id):
                    return ProxyClient(port=server.server_port).chat([{"role": "user", "content": "hello"}],
                                                                      run_id=run_id, window=10_000, max_tokens=800)

                with ThreadPoolExecutor(2) as pool:
                    first = pool.submit(call, "C-task-r0")
                    assert entered.wait(3)
                    second = pool.submit(call, "B-task-r0")
                    time.sleep(.05)
                    assert len(fake.calls) == 1
                    release.set()
                    assert first.result(3).text == "ok"
                    with pytest.raises(BudgetExhausted):
                        second.result(3)
            finally:
                release.set()
                server.shutdown()
                thread.join()
    assert len(fake.calls) == 1 and 0 < ledger.total_cost() <= cap


def test_cancel_kills_pi_and_stops_next_group(repo, fake_pi, tmp_path, loopback_http, local_workspace):
    marker = tmp_path / "pi-started"
    pi = fake_pi(f'''
        import os
        import time
        from pathlib import Path
        Path({str(marker)!r}).write_text(str(os.getpid()))
        time.sleep(60)
    ''')
    runtime = CompareRuntime(TEST_TOKEN, pi_factory=lambda group, port, state, stop:
                             LocalPiRunner(str(pi), runs_dir=state, port=port, cancelled=stop))
    job = ComparisonJob(CompareSpec(str(repo), "What is VALUE?", "qa", ("B", "C"), concurrency=1),
                        tmp_path / "job", runtime=runtime)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(job.run)
        deadline = time.monotonic() + 5
        while not marker.exists() and not future.done() and time.monotonic() < deadline:
            time.sleep(.01)
        assert marker.exists(), job.state
        assert job.cancel() == "cancelling"
        report = future.result(5)
    assert report["status"] == "cancelled"
    assert {run["state"] for run in report["groups"]} == {"cancelled"}
    assert job.state["groups"]["C"]["started_at"] is None


def test_docker_missing_is_infra_only_for_pi_controls(repo, upstream, monkeypatch, tmp_path):
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda bin, *a, **kw: None if bin == "docker" else which(bin, *a, **kw))
    with upstream(FakeClient([action("answer", value="1")])) as port:
        report = run_compare(CompareSpec(str(repo), "What is VALUE?", "qa"), tmp_path / "job",
                             runtime=CompareRuntime(TEST_TOKEN, f"http://127.0.0.1:{port}/v1"))
    c, b = report["groups"]
    assert c["answer"] == "1" and c["state"] == "completed"
    assert b["status"] == "infra" and "Install Pi" in b["error"]


def test_runtime_reads_key_from_env_file(tmp_path, monkeypatch):
    from ases.cli_compare import _runtime

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    env = tmp_path / "env"
    env.write_text('DEEPSEEK_API_KEY="sk-test-file"\n', encoding="utf-8", newline="\n")
    assert _runtime(env).api_key == "sk-test-file"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-env")
    assert _runtime(tmp_path / "missing").api_key == "sk-test-env"


def test_working_copies_keep_the_source_package_name(tmp_path):
    from ases.compare.source import RepoSource

    package = tmp_path / "index"
    package.mkdir()
    assert RepoSource(package, None, "").package_name == "index"
    assert RepoSource(None, "https://example.com/org/my-lib.git", "").package_name == "my_lib"
    assert RepoSource(None, "https://example.com/org/123", "").package_name == "repo"
