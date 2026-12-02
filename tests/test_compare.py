import http.server
import json
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ases import config
from ases.agents.pi import LocalPiRunner
from ases.bench.real import tree_sha256
from ases.bench.schema import Task, read_results
from ases.bench.synth.tasks import prepare_workdir
from ases.cli import main
from ases.compare import CompareRuntime, CompareSpec, ComparisonJob, run_compare
from ases.compare.artifacts import DIFF_LIMIT, changes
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
    (path / "amount.py").write_text("VALUE = 1\n", encoding="utf-8")
    return path


def rows(job_dir):
    return {row.group: row for row in read_results(job_dir / "results.jsonl")}


def test_copy_and_verify_local_snapshot(repo, tmp_path, monkeypatch):
    for name in (".git", "node_modules", ".venv", "__pycache__", ".env"):
        (repo / name).mkdir()
    (repo / "alias.py").symlink_to("amount.py")
    source = RepoSource.parse(str(repo))
    pristine = tmp_path / "pristine"
    digest = source.stage(pristine)
    assert digest == tree_sha256(pristine)
    assert {path.name for path in pristine.iterdir()} == {"amount.py", "alias.py"}
    task = Task("task", "U1", 0, 0, "Change the value", repo={
        "kind": "path", "path": str(pristine), "tree_sha256": digest,
    })
    (repo / "amount.py").write_text("VALUE = 99\n", encoding="utf-8")
    work = prepare_workdir(task, tmp_path / "work")
    assert (work / "amount.py").read_text() == "VALUE = 1\n"
    assert (work / "alias.py").is_symlink()
    (pristine / "amount.py").write_text("VALUE = 2\n", encoding="utf-8")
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
    (repo / "external.py").symlink_to(tmp_path / "outside.py")
    with pytest.raises(ValueError, match="link leaves"):
        source.stage(tmp_path / "bad-source")


def test_file_url_shallow_git_checkout_at_ref(repo, tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], env=git_env(), text=True).strip()

    git("init", "-q", "-b", "main")
    git("add", "amount.py")
    git("-c", "user.name=ASES", "-c", "user.email=ases@local", "commit", "-qm", "one")
    revision = git("rev-parse", "HEAD")
    (repo / "amount.py").write_text("VALUE = 2\n", encoding="utf-8")
    git("-c", "user.name=ASES", "-c", "user.email=ases@local", "commit", "-qam", "two")
    bare = tmp_path / "upstream.git"
    git("clone", "-q", "--bare", str(repo), str(bare))
    for ref, expected in ((revision, 1), ("main", 2), ("", 2)):
        path = tmp_path / f"snapshot-{ref or 'head'}"
        digest = RepoSource.parse(bare.as_uri(), ref).stage(path)
        assert (path / "amount.py").read_text() == f"VALUE = {expected}\n"
        assert not (path / ".git").exists() and tree_sha256(path) == digest


def test_unified_diff_uses_relative_names_and_caps_large_patches(repo, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "large.txt").write_text("abcd\n" * 50_000)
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


def test_edit_compares_fake_local_pi_and_ases_through_proxy(repo, upstream, fake_pi, tmp_path):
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
    spec = CompareSpec(str(repo), "Set VALUE to 2.", test_command="python -c 'from amount import VALUE; assert VALUE == 2; print(\"ok\")'")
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
    assert "## C step trace" in (job / "report.md").read_text()
    events = [json.loads(line) for line in (job / "events.jsonl").read_text().splitlines()]
    assert {event["type"] for event in events if event["group"] == "C"} == {"started", "activity", "call", "finished"}
    assert (repo / "amount.py").read_text() == (job / "pristine/amount.py").read_text() == "VALUE = 1\n"


@pytest.mark.parametrize("big_window,fits", [(6000, False), (40_000, True)])
def test_qa_whole_repo_window_and_generic_source_tools(repo, upstream, tmp_path, big_window, fits):
    (repo / "main.ts").write_text("export const count = 42;\n", encoding="utf-8")
    (repo / "README.md").write_text("Generated comparison fixture.\n" * 1100, encoding="utf-8")
    (repo / "large.txt").write_text("x" * 200_001, encoding="utf-8")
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


def test_cancel_kills_pi_and_stops_next_group(repo, fake_pi, tmp_path, loopback_http):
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
    assert b["status"] == "infra" and b["error"].startswith("infra: Docker")


def test_runtime_reads_key_from_env_file(tmp_path, monkeypatch):
    from ases.cli_compare import _runtime

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    env = tmp_path / "env"
    env.write_text('DEEPSEEK_API_KEY="sk-test-file"\n', encoding="utf-8")
    assert _runtime(env).api_key == "sk-test-file"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-env")
    assert _runtime(tmp_path / "missing").api_key == "sk-test-env"
