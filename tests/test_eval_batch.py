"""Durable platform batches using the mock handlers in-process, without sockets."""

import hashlib
import json
from functools import partial
from urllib.parse import parse_qs, urlsplit

import pytest

from ases import agent_package, cli, cli_eval_batch, config, eval_bundle, eval_experiments, eval_holdout, eval_tasks
from ases.eval_mock import MockEvalPlatform
from ases.eval_platform import DOWNLOAD_BYTES, EvalContent, EvalPlatform, EvalPlatformError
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
                    raise EvalPlatformError("missing_cli_package", status=422, http_status=422)
            body = b"".join(file) if file is not None else json.dumps(payload).encode()
            status, data = self.mock._post(path, body, (headers or {}).get("Content-Type", ""))
            if path == "/api/runs" and self.fault in ("lost", "accepted_429"):
                code = 429 if self.fault == "accepted_429" else 503
                self.fault = ""
                raise EvalPlatformError("unavailable", status=code, http_status=code)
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
            if content and kwargs.get("max_bytes") == DOWNLOAD_BYTES:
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
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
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


def test_batch_cli_gates_before_upload_and_audits_formal_once(platform, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(EvalPlatform, "from_env", lambda _: platform)
    base = ["eval", "batch", "--jobs-dir", str(tmp_path), "--model", "gateway-demo-model"]
    slug = "swe-bench-verified"
    history = tmp_path / "eval-holdout/dispatched.json"
    for recipe, suite, hint in (("paired", "deepswe", "保留集"), ("paired", eval_holdout.PRO_V2, "eval split"),
                                ("formal", slug, "--unlock-holdout")):
        with pytest.raises(SystemExit):
            cli.main([*base, "--recipe", recipe, "--suite", suite])
        assert hint in capsys.readouterr().err
    assert not platform.requests and not platform.mock.upload_posts and not history.exists()

    # Stop the foreground driver after the first real dispatch of the frozen plan.
    post = platform._post_authorized_round

    def interrupt(data, *, authorized_suite):
        entry, = json.loads(history.read_bytes())
        assert entry["suite"] == slug and entry["reason"] == "冻结后验收"
        post(data, authorized_suite=authorized_suite)
        raise KeyboardInterrupt

    monkeypatch.setattr(platform, "_post_authorized_round", interrupt)
    assert cli.main([*base, "--recipe", "formal", "--suite", slug, "--unlock-holdout", slug,
                     "--reason", "冻结后验收"]) == 130
    assert len(platform.requests) == 1 and platform.requests[0]["eval_set"] == slug
    assert "holdout" not in platform.requests[0]
    assert len(json.loads(history.read_bytes())) == 1


def test_accepted_then_rate_limited_reconciles_on_resume(platform, tmp_path):
    platform.fault = "accepted_429"
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    assert tasks.get(job)["arms"][0]["rounds"][0]["phase"] == "confirm"
    tasks = EvalTasks(tasks.database, platform)
    assert tasks.resume_batch({"key": "quick"}) == job
    platform.now += 30
    drain(tasks)
    assert tasks.get(job)["progress"]["verified"] == 1
    assert len(platform.requests) == 1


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
    if fault == "runner_fallback":
        member = tasks.get(result["arms"][0]["id"])
        messages = [event["message"] for event in member["rounds"][0]["events"]]
        assert any("has no cli_package artifact" in message for message in messages)
        assert all(member["spec"]["version"] not in message for message in messages)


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
    post = platform._post_authorized_round

    def interrupt(data, *, authorized_suite):
        post(data, authorized_suite=authorized_suite)
        raise KeyboardInterrupt

    monkeypatch.setattr(platform, "_post_authorized_round", interrupt)
    with pytest.raises(KeyboardInterrupt):
        drain(tasks)
    tasks = EvalTasks(tasks.database, platform)
    assert tasks.resume_batch({"key": "quick"}) == job
    platform.now += eval_tasks._CLAIM_LEASE
    drain(tasks)
    assert tasks.get(job)["progress"]["verified"] == 1
    assert len(platform.requests) == 1


@pytest.mark.parametrize("separate_pages", [False, True])
def test_duplicate_label_never_picks_an_evaluation(platform, tmp_path, separate_pages):
    platform.fault = "lost"
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    label = platform.requests[0]["label"]
    first, second = ({"label": label, "evaluation_id": eid} for eid in (55, 56))
    pages = [[first, *[{"label": "other"}] * 49], [second]] if separate_pages else [[first, second]]
    platform.runs = lambda *, suite, page: pages[page - 1]
    platform.now += 30
    assert tasks.sync_once()
    if separate_pages:
        assert tasks.get(job)["arms"][0]["rounds"][0]["phase"] == "confirm"
        tasks = EvalTasks(tasks.database, platform)
        platform.now += 1
        assert tasks.sync_once()
    result = tasks.get(job)
    assert result["finished_at"] and result["progress"]["reasons"] == {"ambiguous": 1}
    assert "多条" in result["arms"][0]["errors"][0]
    assert result["arms"][0]["rounds"][0]["evaluation_id"] is None
    assert not tasks.sync_once() and len(platform.requests) == 1


def test_list_registration_is_not_an_evaluation_id(platform, tmp_path):
    platform.fault = "lost"
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    platform.runs = lambda **kw: [{"label": platform.requests[0]["label"], "id": 55}]
    platform.run = lambda eid: pytest.fail("a list registration is not a run lookup")
    platform.now += 30
    drain(tasks)
    platform.now += eval_tasks._CONFIRM_TIMEOUT
    drain(tasks)
    result = tasks.get(job)
    assert result["finished_at"] and result["progress"]["reasons"] == {"unconfirmed": 1}
    assert result["arms"][0]["rounds"][0]["evaluation_id"] is None
    assert len(platform.requests) == 1


def test_persistent_attempts_404_ends_unverified(platform, tmp_path):
    def unavailable(eid):
        raise EvalPlatformError("missing", status=404, http_status=404)

    platform.attempts = unavailable
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    assert tasks.get(job)["finished_at"] is None
    platform.now += 90
    drain(tasks)
    result = tasks.get(job)
    assert result["finished_at"] and result["progress"]["reasons"] == {"run_incomplete": 1}
    assert "答题记录" in result["arms"][0]["errors"][0]
    assert not result["experiment_metrics"]["check"]["verified"] and len(platform.requests) == 1


def test_resume_rechecks_late_label_once_without_post(platform, tmp_path):
    platform.fault = "lost"
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    runs = platform.runs
    scans = []
    platform.runs = lambda **kw: scans.append(kw["page"]) or []
    platform.now += 30
    drain(tasks)
    platform.now += eval_tasks._CONFIRM_TIMEOUT
    drain(tasks)
    assert tasks.get(job)["progress"]["reasons"] == {"unconfirmed": 1}
    assert tasks.review_once(job)
    tasks = EvalTasks(tasks.database, platform)
    assert tasks.resume_batch({"key": "quick"}) == job
    drain(tasks)
    assert scans == [1, 1, 1] and tasks.get(job)["finished_at"] is not None
    platform.runs = runs
    assert tasks.resume_batch({"key": "quick"}) == job
    drain(tasks)
    assert tasks.get(job)["progress"]["verified"] == 1 and tasks.review_once(job)
    assert len(platform.requests) == platform.mock.upload_posts == 1


def test_unrelated_422_never_rebuilds_or_reposts(platform, tmp_path):
    tasks, job = start(tmp_path, platform, key="quick")
    calls = []

    def reject(data, *, authorized_suite):
        calls.append(data)
        raise EvalPlatformError("invalid model missing_cli_package", status=422, http_status=422)

    platform._post_authorized_round = reject
    drain(tasks)
    assert tasks.get(job)["progress"]["reasons"] == {"rejected": 1}
    assert len(calls) == platform.mock.upload_posts == 1
    assert tasks.get(job)["arms"][0]["rounds"][0]["retries"] == 0


def test_download_503_keeps_entire_arm_pending_then_reuses_upload(platform, tmp_path):
    from test_eval_program import PlatformStub

    # Use the real download client with the in-memory HTTP handler.
    stub = PlatformStub()
    downloads = []

    def download(path, query, request):
        ident = int(path.split("/")[-2])
        downloads.append(ident)
        if len(downloads) == 1:
            return 503, {}
        return 200, platform.mock.uploads[ident]

    stub.respond = download
    platform.verify_cli_download = stub.client.verify_cli_download
    versions = platform.versions
    platform.versions = lambda: [{**v, "cli_package": {"artifact_id": v["id"], "sha256": v["file_sha256"]}}
                                 for v in versions()]
    tasks, job = start(tmp_path, platform)
    drain(tasks)
    result = tasks.get(job)
    assert result["progress"]["states"] == {"pending": 6}
    assert not platform.requests and downloads == [1, 2]
    tasks = EvalTasks(tasks.database, platform)
    platform.now += 30
    drain(tasks)
    platform.now += 15
    drain(tasks)
    assert downloads == [1, 2, 1] and platform.mock.upload_posts == 2
    assert len(platform.requests) == tasks.get(job)["progress"]["verified"] == 6


@pytest.mark.parametrize("envelope", [False, True])
def test_hidden_runner_fallback_in_saturated_event_tail_prevents_verification(platform, tmp_path, envelope):
    history = [{"message": "version example has no cli_package artifact"}] + [{"event_type": "step"}] * 50
    get = platform.mock._get

    def truncated(path, query, *, empty):
        if path.endswith("/events"):
            if envelope:
                return 200, {"items": history[-10:], "total": len(history)}
            return 200, history[-int(query["limit"][0]):]
        return get(path, query, empty=empty)

    platform.mock._get = truncated
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    platform.now += 15
    drain(tasks)
    platform.now += 90
    drain(tasks)
    result = tasks.get(job)
    assert result["progress"]["platform_passed"] == 1
    assert result["progress"]["reasons"] == {"events_unavailable": 1}
    assert result["arms"][0]["rounds"][0]["events_error"]
    assert not result["experiment_metrics"]["check"]["verified"]


def test_cli_resume_recovers_only_selected_interrupted_review(platform, tmp_path, monkeypatch, capsys):
    tasks, other = start(tmp_path, platform, key="smoke")
    tasks, job = start(tmp_path, platform, key="quick")
    drain(tasks)
    platform.now += 15
    drain(tasks)
    with tasks._db() as db:
        db.execute("UPDATE experiment_reviews SET state='running',ticket='interrupted'")
    monkeypatch.setattr(EvalPlatform, "from_env", lambda _: platform)
    assert cli.main(["eval", "batch", "--recipe", "quick", "--jobs-dir", str(tmp_path), "--resume"]) == 0
    assert json.loads(capsys.readouterr().out)["check"]["analysis_ok"]
    assert tasks.get(job)["diagnosis"]["status"] == "ready"
    assert tasks.get(other)["diagnosis"]["status"] == "running"
    assert len(platform.requests) == 3
