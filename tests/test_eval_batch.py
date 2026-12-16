"""Durable platform batches using the mock handlers in-process, without sockets."""

import hashlib
import json
from functools import partial
from urllib.parse import parse_qs, urlsplit

import pytest

from ases import agent_package, cli, cli_eval_batch, eval_bundle, eval_experiments, eval_tasks
from ases.eval_mock import MockEvalPlatform
from ases.eval_platform import EvalContent, EvalPlatform, EvalPlatformError
from ases.eval_tasks import EvalTasks


class Platform(EvalPlatform):
    """Route the real client, including multipart uploads, straight to the in-memory mock."""

    def __init__(self):
        self.base_url = "mock"
        self.timeout_s = 1
        self._artifact_api = None
        self.now = 1000
        self.mock = MockEvalPlatform(clock=lambda: self.now, faults="no-versions")
        self.requests = []
        self.downloads = []
        self.reject = 0
        self.fault = ""
        # MockRun drops a patch when the task needs more than four enabled abilities.
        self.ids = [f"t{i}" for i in range(100) if hashlib.sha256(f"t{i}".encode()).digest()[0] % 8 < 4][:3]
        self.mock.tasks[eval_experiments.PAIR_SUITE] = [{"short_id": task} for task in self.ids]

    def _request(self, path, *, payload=None, file=None, headers=None, content=False, **kwargs):
        url = urlsplit(path)
        if payload is not None or file is not None:
            if path == "/api/runs":
                self.requests.append(payload)
                if self.reject:
                    self.reject -= 1
                    raise EvalPlatformError("执行侧缺少 cli_package", status=422, http_status=422)
            body = b"".join(file) if file is not None else json.dumps(payload).encode()
            status, data = self.mock._post(path, body, (headers or {}).get("Content-Type", ""))
            if path == "/api/runs" and self.fault == "lost":
                self.fault = ""
                raise EvalPlatformError("unavailable", status=503, http_status=503)
        else:
            if self.fault == "503" and path.startswith("/api/runs/"):
                raise EvalPlatformError("unavailable", status=503, http_status=503)
            status, data = self.mock._get(url.path, parse_qs(url.query), empty=False)
            if self.fault == "missing_status" and isinstance(data, dict):
                data = {k: v for k, v in data.items() if k != "status"}
            if path.endswith("/attempts") and self.fault == "missing_id":
                data = [{k: v for k, v in a.items() if k != "id"} for a in data]
            if path.endswith("/artifacts"):
                if self.fault == "empty_patch":
                    for item in data:
                        if item["kind"] == "patch":
                            item["bytes"] = 0
                if self.fault == "missing_log":
                    data = [item for item in data if item["kind"] != "agent_log"]
            if content:
                self.downloads.append(self.now)
                if self.fault == "download_error":
                    raise EvalPlatformError("unavailable", status=503, http_status=503)
                if status == 200 and self.fault != "simulated":
                    # Synthetic terminal counters exercise the production parser and checks.
                    eid = int(path.split("/")[3])
                    spec = self.mock.runs[eid].spec
                    native = spec["variant"] == "baseline"
                    window = 1_000_000 if native else 200_000
                    data = json.dumps({"type": "result", "is_error": False, "ases": {
                        "window": window, "requested_window": 1 if self.fault == "window_mismatch" else window,
                        "max_delivered_tokens": 100, "unmetered": int(self.fault == "unmetered"),
                        "opencode": "native" if native else "scout", "opencode_version": eval_bundle.VERSION,
                        "opencode_status": "succeeded", "opencode_steps": 1, "time_limit_s": 300,
                        "abilities": list(self.mock.runs[eid].abilities or []),
                        "calls": {"main": int(not native), "opencode": 1}}})
            if self.fault != "simulated":
                for item in data if isinstance(data, list) else [data]:
                    if isinstance(item, dict):
                        item.pop("simulated", None)
        if status >= 400:
            raise EvalPlatformError("mock", status=status, http_status=status)
        if content:
            return EvalContent(data.encode(), len(data), False)
        return data


@pytest.fixture
def platform(tmp_path, monkeypatch):
    platform = Platform()
    monkeypatch.delenv("ASES_EVAL_REPAIR_SSH", raising=False)
    monkeypatch.delenv("ASES_EVAL_REPAIR_URL", raising=False)
    monkeypatch.setattr(eval_tasks, "time", lambda: platform.now)
    runtime = tmp_path / "runtime"
    runtime.write_bytes(b"fixture")
    sources = tmp_path / "ases"
    sources.mkdir()
    monkeypatch.setattr(eval_bundle, "bundle_opencode", lambda archive: None)
    monkeypatch.setattr(agent_package, "build", partial(agent_package.build, runtime=runtime,
                        runtime_sha256=hashlib.sha256(runtime.read_bytes()).hexdigest(), sources=sources))
    return platform


def start(tmp_path, platform, **override):
    tasks = EvalTasks(tmp_path / "eval-tasks.sqlite3", platform)
    selection = {"key": "paired", "model": "gateway-demo-model", "suite": eval_experiments.PAIR_SUITE,
                 "batch": True, **override}
    plan = eval_experiments.preview(platform, selection)
    job = tasks.submit({"experiment": selection, "digest": plan["digest"]})
    return tasks, job


def drain(tasks):
    for _ in range(200):
        if not tasks.sync_once():
            return
    pytest.fail("worker did not wait for its next deadline")


def test_batch_per_task_lifecycle_then_resume_twice(platform, tmp_path):
    tasks, job = start(tmp_path, platform)
    assert tasks.get(job)["progress"]["states"] == {"pending": 6}
    drain(tasks)
    assert tasks.get(job)["progress"]["states"] == {"submitted": 6}
    assert [(r["tasks"], r["variant"]) for r in platform.requests] == [
        ([task], arm) for task in sorted(platform.ids) for arm in ("new", "baseline")]
    assert platform.mock.upload_posts == 2
    platform.now += 15
    for _ in range(6):
        assert tasks.sync_once()
    waiting = tasks.get(job)
    assert waiting["progress"]["states"] == {"collecting": 6}
    assert waiting["finished_at"] is None and tasks.history()[0]["status"] == "collecting"
    for count in range(1, 4):
        assert tasks.sync_once()
        p = tasks.get(job)["progress"]
        assert p["done"] == count
        assert p["eta_s"] == (None if count < 3 else 105)
    tasks = EvalTasks(tasks.database, platform)
    drain(tasks)
    assert tasks.review_once()
    complete = tasks.get(job)
    assert complete["progress"]["states"] == {"collected": 6}
    assert complete["progress"]["verified"] == complete["progress"]["platform_passed"] == 6
    assert complete["experiment_metrics"]["comparisons"][0]["pairs"] == 3
    for _ in range(2):
        resumed = EvalTasks(tasks.database, platform)
        assert resumed.resume_batch({"key": "paired"}) == job
        assert not resumed.sync_once() and not resumed.review_once()
        assert resumed.get(job) == complete
    assert len(platform.requests) == len(platform.downloads) == 6


@pytest.mark.parametrize("limit,rejections,expected", [(2, 1, "collected"), (2, 3, "engineering_failed"),
                                                       (0, 1, "engineering_failed")])
def test_missing_package_fresh_id_frozen_bytes_and_bounded_retries(platform, tmp_path, limit, rejections, expected):
    platform.reject = rejections
    tasks, job = start(tmp_path, platform, key="quick", max_retries=limit)
    assert tasks.sync_once() and tasks.sync_once()
    original = next((tmp_path / "agent-packages").iterdir())
    saved = original.read_bytes()
    (tmp_path / "ases" / "changed.py").write_text("changed")
    tasks = EvalTasks(tasks.database, platform)
    drain(tasks)
    platform.now += 15
    drain(tasks)
    p = tasks.get(job)["progress"]
    assert p["states"] == {expected: 1}
    assert original.read_bytes() == saved
    uploads = list(platform.mock.uploads.values())
    assert len(set(uploads)) == len(platform.requests) == min(rejections, limit) + 1
    assert all(binary[:-32] == saved[:-32] for binary in uploads)
    assert len({r["version"] for r in platform.requests}) == len(uploads)
    if expected == "engineering_failed":
        assert p["reasons"] == {"missing_cli_package": 1}
        assert p["excluded"][0]["retries"] == limit
    else:
        assert tasks.get(job)["experiment_metrics"]["check"]["verified"]


@pytest.mark.parametrize("fault", ["download_error", "missing_log", "unmetered", "empty_patch",
                                   "window_mismatch", "simulated", "runner_fallback"])
def test_batch_exclusion_is_hard_even_if_platform_passed(platform, tmp_path, fault):
    platform.fault = fault
    if fault == "runner_fallback":
        platform.mock.faults.add("finished-fallback")
    tasks, job = start(tmp_path, platform, key="smoke")
    drain(tasks)
    platform.now += 15
    drain(tasks)
    if fault in ("download_error", "missing_log"):
        for delay in (15, 25, 35, 45):
            platform.now += delay - 1
            assert not tasks.sync_once()
            platform.now += 1
            tasks = EvalTasks(tasks.database, platform)
            drain(tasks)
        read = tasks.get(job)["arms"][0]["rounds"][0]["reads"][0]
        assert read["failures"] == 5 and not read["pending"] and read["code"] == fault
        if fault == "download_error":
            assert platform.downloads[::2] == [1015, 1030, 1055, 1090, 1135]
    result = tasks.get(job)
    assert result["progress"]["platform_passed"] == 2
    assert result["progress"]["reasons"] == {fault: 2}
    assert result["progress"]["verified"] == 0
    assert result["experiment_metrics"]["comparisons"][0]["pairs"] == 0
    assert all(a["stats"]["graded"] == 0 for a in result["arms"])
    assert all(c["graded"] == 0 for c in result["tasks"][0]["cells"])


@pytest.mark.parametrize("fault", ["lost", "503", "missing_status", "missing_id"])
def test_recover_after_transient_missing_data_or_lost_receipt(platform, tmp_path, fault):
    platform.fault = fault
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    platform.now += 15
    drain(tasks)
    assert not tasks.get(job)["progress"]["verified"]
    platform.fault = ""
    tasks = EvalTasks(tasks.database, platform)
    for _ in range(4):
        platform.now += 30
        drain(tasks)
    assert tasks.get(job)["progress"]["verified"] == 1
    assert len(platform.requests) == len(platform.downloads) == 1


def test_cli_resumes_without_catalog_or_replays(platform, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(EvalPlatform, "from_env", lambda base_url: platform)
    monkeypatch.setattr(cli_eval_batch.time, "sleep", lambda delay: setattr(platform, "now", platform.now + delay))
    args = ["eval", "batch", "--recipe", "paired", "--jobs-dir", str(tmp_path)]
    assert cli.main(args) == 0
    out = capsys.readouterr()
    assert "估算" in out.err and len(out.err.splitlines()) <= 4
    assert json.loads(out.out)["comparisons"][0]["pairs"] == 3
    assert not any(r["version"] in out.out + out.err for r in platform.requests)
    platform.mock.tasks.clear()
    for _ in range(2):
        assert cli.main([*args, "--resume"]) == 0
        assert capsys.readouterr().out == out.out
    assert len(platform.requests) == len(platform.downloads) == 6


def test_twenty_questions_use_two_uploads_and_forty_distinct_runs(platform, tmp_path):
    platform.mock.tasks[eval_experiments.PAIR_SUITE] = [{"short_id": f"q{i:02d}"} for i in range(20)]
    platform.fault = "simulated"
    tasks, job = start(tmp_path, platform)
    drain(tasks)
    assert len(platform.requests) == len({r["label"] for r in platform.requests}) == 40
    assert platform.mock.upload_posts == 2
    platform.now += 15
    drain(tasks)
    for delay in (15, 25, 35, 45):
        platform.now += delay
        drain(tasks)
    result = tasks.get(job)
    assert result["progress"]["done"] == len(result["progress"]["excluded"]) == 40
    assert result["experiment_metrics"]["comparisons"][0]["pairs"] == 0


def test_logical_repeats_and_task_ordinals_do_not_collide(platform, tmp_path):
    platform.mock.tasks[eval_experiments.PAIR_SUITE] = [{"short_id": task} for task in platform.ids[:2]]
    tasks, job = start(tmp_path, platform, key="focus")
    drain(tasks)
    platform.now += 15
    drain(tasks)
    job = tasks.get(job)
    assert job["progress"]["done"] == 12
    assert [r["repeats"][0] for r in platform.requests] == [1, 1, 2, 2, 3, 3] * 2
    assert job["experiment_metrics"]["comparisons"][0]["pairs"] == 4
    member = tasks.get(job["arms"][0]["id"])
    assert [r["repeat_index"] for r in member["rounds"]] == [1, 2, 3] * 2
    assert sum(r["check"]["verified"] for r in member["rounds"]) == 4


def test_incomplete_fields_eventually_excluded_without_submission_replay(platform, tmp_path):
    platform.fault = "missing_id"
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    platform.now += 15
    drain(tasks)
    platform.now += 90
    drain(tasks)
    p = tasks.get(job)["progress"]
    assert p["reasons"] == {"invalid_id": 1} and p["platform_passed"] == 1
    assert len(platform.requests) == 1 and not platform.downloads


def test_broken_original_stops_before_retry(platform, tmp_path):
    platform.reject = 1
    tasks, job = start(tmp_path, platform, key="quick")
    assert tasks.sync_once() and tasks.sync_once()
    next((tmp_path / "agent-packages").iterdir()).write_bytes(b"broken")
    drain(tasks)
    assert tasks.get(job)["progress"]["reasons"] == {"upload_failed": 1}
    assert platform.mock.upload_posts == len(platform.requests) == 1


def test_controller_rechecks_new_build_after_explicit_rejection(platform, tmp_path, monkeypatch):
    from ases import eval_controller
    from ases.eval_delivery import ArtifactAPI

    checks = []
    platform.reject = 1
    platform.artifact_contract = lambda: ArtifactAPI(documented=True, listing=True, implicit_kind=True)

    def inventory(ref):
        version = platform.mock._version(ref)
        item = {"kind": "binary", "sha256": version["file_sha256"], "bytes": version["file_size"]}
        return {"version_id": version["id"], "label": version["label"], "items": [item]}

    def verify(endpoint, packages):
        assert endpoint == platform.base_url
        (version, size, digest), = packages
        binary = platform.mock.uploads[version]
        assert size == len(binary) and digest == hashlib.sha256(binary).hexdigest()
        checks.append(digest)
        return ["repaired"]

    platform.version_artifacts = inventory
    monkeypatch.setattr(eval_controller, "enabled", lambda endpoint: True)
    monkeypatch.setattr(eval_controller, "verify", verify)
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    platform.now += 15
    drain(tasks)
    assert len(set(checks)) == len(platform.requests) == 2
    row = tasks.get(job)["arms"][0]["rounds"][0]
    assert row["delivery"]["controller_status"] == "repaired" and row["check"]["verified"]


def test_interrupt_after_acceptance_reconciles_without_second_post(platform, tmp_path, monkeypatch):
    tasks, job = start(tmp_path, platform, key="quick")
    post = platform.post_authorized

    def interrupt(data):
        post(data)
        raise KeyboardInterrupt

    monkeypatch.setattr(platform, "post_authorized", interrupt)
    with pytest.raises(KeyboardInterrupt):
        drain(tasks)
    tasks = EvalTasks(tasks.database, platform)
    assert tasks.resume_batch({"key": "quick"}) == job
    platform.now += eval_tasks._CLAIM_LEASE
    drain(tasks)
    assert tasks.get(job)["progress"]["verified"] == 1
    assert len(platform.requests) == 1
