"""Preview, dispatch and recover an experiment without network or real builds."""

import hashlib
import json
import sqlite3
from functools import partial
from unittest.mock import Mock

import pytest

from ases import abilities, agent_package, config, eval_bundle, eval_observability, eval_program, eval_tasks
from ases.agent_package import build as _real_build
from ases.eval_delivery import ArtifactAPI
from ases.eval_diagnosis import diagnose as _real_diagnose
from ases.eval_experiments import ACCEPTANCE, LARGE, SMALL, catalog, preview
from ases.eval_observability import trace as _real_trace
from ases.eval_platform import EvalContent, EvalPlatform, EvalPlatformError
from ases.eval_tasks import EvalTasks

PILOT = {"key": "pilot", "suite": "perf-acceptance", "model": "demo"}
QUICK = {**PILOT, "key": "quick"}
FORMAL = {**PILOT, "key": "formal", "suite": ACCEPTANCE[0]}


class Platform:
    base_url = "https://example.invalid/eval"
    submission = staticmethod(EvalPlatform.submission)

    def __init__(self):
        self.ids = [f"case-{n}" for n in range(29)] + ["expr-try-catch-errors"]
        self.task_count = len(self.ids)
        self.capacity = LARGE
        self.builds = {}
        self.payloads = []
        self.now = 1000
        self.logs_ready = True
        self.diagnose = Mock(return_value={"note": "analysis"})

    def model_windows(self):
        return {"demo": self.capacity}

    def tasks(self, suite):
        return [{"short_id": task} for task in self.ids]

    def suites(self):
        return [{"slug": suite, "task_count": self.task_count} for suite in ACCEPTANCE]

    def build(self, directory, *, abilities, window, opencode, time_limit_s=None):
        config = {"abilities": list(abilities), "window": window, "opencode": opencode}
        if time_limit_s:
            config["time_limit_s"] = time_limit_s
        content = json.dumps(config).encode()
        sha = hashlib.sha256(content).hexdigest()
        package = agent_package.AgentPackage(directory / f"ases-agent-{sha[:12]}", sha)
        directory.mkdir(exist_ok=True)
        package.path.write_bytes(content)
        self.builds[package.label] = config
        return package

    def _post_authorized_round(self, payload, *, authorized_suite):
        self.payloads.append(self.submission(payload))
        return {"evaluation_id": len(self.payloads)}

    def run(self, eid):
        spec = self.payloads[eid - 1]
        return {"status": "done", "version_label": spec["version"], "model": spec["model"]}

    def events(self, eid):
        return []

    def attempts(self, eid):
        spec = self.payloads[eid - 1]
        return [{"id": i, "task": {"short_id": task}, "status": "done", "resolved": spec["variant"] == "new"}
                for i, task in enumerate(spec["tasks"], 1)]

    def trace(self, client, eid, attempt, *, full, verify_patch=False):
        assert client is self and full
        if not self.logs_ready:
            raise EvalPlatformError("late logs", status=404)
        config = self.builds[self.payloads[eid - 1]["version"]]
        assert verify_patch == ("time_limit_s" in config)
        audit = {**config, "requested_window": config["window"], "unmetered": 0, "max_delivered_tokens": 99,
                 "opencode_version": eval_bundle.VERSION, "opencode_status": "succeeded", "opencode_steps": 1,
                 "calls": {"opencode": 1, "main": int(config["opencode"] == "scout")}}
        return {"summary": {"abilities": {}, "ases": audit, "failed": False, "patch": "nonempty"}, "events_total": 1}


@pytest.fixture
def platform(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
    stub = Platform()
    monkeypatch.setattr(eval_tasks, "time", lambda: stub.now)
    monkeypatch.setattr(agent_package, "build", stub.build)
    monkeypatch.setattr(eval_tasks, "ensure_version", lambda client, pkg, confirmed_ref, audit, paired=False: pkg.label)
    monkeypatch.setattr(eval_tasks.eval_observability, "trace", stub.trace)
    monkeypatch.setattr(eval_tasks.eval_diagnosis, "diagnose", stub.diagnose)
    return stub


def _submit(tasks, selection):
    plan = preview(tasks.client, selection)
    return tasks.submit({"experiment": selection, "digest": plan["digest"]})


def _sync(tasks):
    for _ in range(250):
        if not tasks.sync_once():
            return
    pytest.fail("Unexpected repeated work without clock advance")


def test_running_pair_refresh_tracks_activity_without_resubmission(tmp_path, platform):
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, {**PILOT, "key": "smoke"})
    sizes = {1: 1024, 2: 2000}
    platform.run = lambda eid: {"status": "running", "tool_calls": 0}
    platform.attempts = lambda eid: [{"id": eid, "model_calls": 5, "tool_calls": 3, "tokens_total": 123},
                                     {"id": 100, "historical": True, "tool_calls": 99}]
    platform.events = lambda eid: [{"event_type": "heartbeat", "message": str(platform.now)}]
    platform.artifacts = lambda eid, aid: [{"id": 1, "kind": "agent_log", "bytes": sizes[int(aid)]},
                                           {"id": 2, "kind": "agent_log", "bytes": platform.now, "historical": True}]
    def rounds():
        return [arm["rounds"][0] for arm in tasks.get(job)["arms"]]

    assert not tasks.refresh_progress(job)  # no accepted runs
    _sync(tasks)
    a, b = rounds()
    assert a["live"] == {"checked_at": 1000, "change": "initial", "pending": False, "incomplete": False,
                         "tokens_total": 123, "tool_calls": 3, "model_calls": 5, "log_bytes": 1024}
    assert "events" not in a and "attempts" not in a
    assert a["progress_at"] == b["progress_at"] == 1000
    platform.now += 15
    sizes[2] += 20
    _sync(tasks)
    a, b = rounds()
    assert a["progress_at"] == 1000 < a["synced_at"] == b["progress_at"] == 1015
    assert b["live"]["log_bytes"] == 2020 and b["live"]["change"] == "log"
    platform.now += 2
    assert tasks.refresh_progress(job) == 2 and not tasks.refresh_progress(job)
    assert all(r["live"]["pending"] for r in rounds())
    platform.artifacts = Mock(side_effect=EvalPlatformError("not published", status=404))
    _sync(tasks)
    assert all(r["synced_at"] == 1017 and not r["live"]["pending"] for r in rounds())
    assert rounds()[0]["progress_at"] == 1000
    platform.run = Mock(side_effect=EvalPlatformError("unavailable", status=503))
    platform.now += 20
    _sync(tasks)
    a, b = rounds()
    assert a["live"]["incomplete"] and a["live"]["checked_at"] == a["synced_at"] == 1017
    assert a["progress_at"] == 1000 and b["progress_at"] == 1015
    platform.run = lambda eid: {"status": "failed"}
    platform.attempts = lambda eid: []
    assert tasks.refresh_progress(job) == 2
    _sync(tasks)
    assert not tasks.refresh_progress(job) and all("live" not in r for r in rounds())
    assert len(platform.payloads) == 2
    with pytest.raises(FileNotFoundError):
        tasks.refresh_progress("unknown")


def test_progress_refresh_preserves_claims_and_endpoint(tmp_path, platform):
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, {**PILOT, "key": "smoke"})
    platform.run = lambda eid: {"status": "running"}
    _sync(tasks)
    with tasks._db() as db:
        db.execute("UPDATE rounds SET ticket='held', due=1100 WHERE evaluation=1")
    assert tasks.refresh_progress(job) == 1
    _sync(tasks)
    with tasks._db() as db:
        assert tuple(db.execute("SELECT ticket,due FROM rounds WHERE evaluation=1").fetchone()) == ("held", 1100)
    tasks.set_client(None, previous={})
    with pytest.raises(EvalPlatformError, match="平台地址"):
        tasks.refresh_progress(job)


def test_new_smoke_jobs_build_four_distinct_packages_but_request_replay_keeps_them(tmp_path, platform, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.write_bytes(b"\x7fELF-test")
    sources = tmp_path / "src" / "ases"
    sources.mkdir(parents=True)
    (sources / "__init__.py").write_bytes(b"")
    monkeypatch.setattr(eval_bundle, "bundle_opencode", lambda archive: archive.writestr("opencode", b"stub"))
    monkeypatch.setattr(agent_package, "build", partial(
        _real_build, runtime=runtime, runtime_sha256=hashlib.sha256(runtime.read_bytes()).hexdigest(), sources=sources,
    ))

    tasks = EvalTasks(tmp_path / "db", platform)
    selection = {**PILOT, "key": "smoke"}
    request = {"experiment": selection, "digest": preview(platform, selection)["digest"]}
    first, second = tasks.submit(request), tasks.submit(request)
    assert first != second
    resumed = EvalTasks(tasks.database, platform)
    assert resumed.submit(request, request_id=first) == first

    directory = tmp_path / "agent-packages"
    with sqlite3.connect(tasks.database) as db:
        rows = db.execute("SELECT package_file,package_sha256 FROM jobs").fetchall()
    assert len(rows) == len({sha for _, sha in rows}) == len(list(directory.iterdir())) == 4
    assert all(hashlib.sha256((directory / name).read_bytes()).hexdigest() == sha for name, sha in rows)
    versions = {arm["version"] for job in (first, second) for arm in resumed.get(job)["arms"]}
    assert versions == {f"ases-{sha[:12]}" for _, sha in rows}


@pytest.mark.parametrize("corrupt", [False, True])
def test_retry_pair_reuses_both_original_programs_or_neither(tmp_path, platform, monkeypatch, corrupt):
    def reject(client, package, *, confirmed_ref, audit, paired):
        assert paired
        audit.update(source="upload", receipt_hash=True, receipt_slot="unknown",
                     implicit_kind=True, slot="missing", hash_matches=True,
                     version_id=1 + list(client.builds).index(package.label),
                     inventory={"other_entries": [{"kind": "binary", "hash_matches": True,
                                                   "size_matches": True, "version_matches": None}]})
        raise EvalPlatformError("missing cli_package", status=422)

    monkeypatch.setattr(eval_tasks, "ensure_version", reject)
    tasks = EvalTasks(tmp_path / "db", platform)
    original = _submit(tasks, {**PILOT, "key": "smoke"})
    _sync(tasks)
    before = tasks.get(original)
    assert before["can_retry_delivery"]
    assert len(platform.builds) == 2 and not platform.payloads
    monkeypatch.setattr(agent_package, "build", Mock(side_effect=AssertionError("unexpected rebuild")))
    if corrupt:
        sorted((tmp_path / "agent-packages").iterdir())[-1].write_bytes(b"changed")
        with pytest.raises(EvalPlatformError, match="校验失败"):
            tasks.retry_pair(original)
        _sync(tasks)
        assert not platform.payloads
    else:
        new = tasks.retry_pair(original)
        assert new != original and tasks.get(new)["delivery_retry"]
        assert EvalTasks(tmp_path / "db", platform).retry_pair(original) == new
        assert [arm["version"] for arm in tasks.get(new)["arms"]] == list(platform.builds)
        with pytest.raises(EvalPlatformError, match="只支持"):
            tasks.retry_pair(new)
    assert tasks.get(original)["arms"] == before["arms"]


@pytest.mark.parametrize("case", ["legacy_retry", "fresh", "accepted", "timeout", "again", "other_422",
                                  "changed", "failed", "no_version_view"])
def test_pair_without_sync_field(tmp_path, platform, monkeypatch, case):
    """A web file match can trigger the run check, but never counts as a sync confirmation."""
    tasks = EvalTasks(tmp_path / "db", platform)
    versions, writes, posts = {}, [], []
    registered = set()
    accept = platform._post_authorized_round
    platform.artifact_contract = lambda: ArtifactAPI(documented=True, listing=True, implicit_kind=True)
    platform.versions = lambda: list(versions.values())

    def register(label, engine):
        ref = str(len(versions) + 1)
        versions[ref] = {"id": int(ref), "label": label, "engine": engine}
        return versions[ref]

    def listing(ref):
        version = versions[ref]
        item = {"kind": "binary", "sha256": version["file_sha256"], "size": version["file_size"]}
        if case == "no_version_view":
            return [item]
        return {"version_id": int(ref), "label": version["label"], "items": [item]}

    def upload(ref, path, *, contract):
        writes.append("file")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        versions[ref].update(file_size=path.stat().st_size, file_sha256=digest)
        receipt = {"sha256": digest, "bytes": path.stat().st_size}
        if case == "failed" and versions[ref]["label"] in registered:
            receipt["theseus_sync"] = "failed: 403"
        return receipt

    def submit(payload, *, authorized_suite):
        writes.append("run")
        posts.append(payload)
        if case == "other_422":
            raise EvalPlatformError("无效任务", status=422, http_status=422)
        if case == "timeout":
            raise EvalPlatformError("timeout", status=408, http_status=408)
        if case != "accepted" and (case == "again" or payload["version"] not in registered):
            registered.add(payload["version"])
            raise EvalPlatformError("缺包", status=422, http_status=422, code="missing_cli_package")
        return accept(payload, authorized_suite=authorized_suite)

    platform.register_version, platform.version_artifacts = register, listing
    platform.upload_binary, platform._post_authorized_round = upload, submit
    platform.runs = Mock(return_value=[])

    def old_upload(client, package, *, audit, confirmed_ref, paired, original_ref=None):
        # The previous release required a top-level sync field even before registration.
        return eval_program.ensure_version(client, package, audit=audit, resync_ref=original_ref)

    monkeypatch.setattr(eval_tasks, "ensure_version", old_upload if case in ("legacy_retry", "changed")
                        else eval_program.ensure_version)
    group = _submit(tasks, {**PILOT, "key": "smoke"})
    if case in ("legacy_retry", "changed"):
        _sync(tasks)
        blocked = tasks.retry_pair(group)
        _sync(tasks)
        before = tasks.get(blocked)
        assert before["delivery_retry"] and before["can_retry_delivery"] and not posts
        assert all(a["rounds"][0]["delivery"]["inventory"]["version_view"] for a in before["arms"])
        writes.clear()
        monkeypatch.setattr(eval_tasks, "ensure_version", eval_program.ensure_version)
        group = tasks.retry_pair(blocked)
        assert EvalTasks(tmp_path / "db", platform).retry_pair(blocked) == group
        if case == "changed":
            for row in versions.values():
                row["file_sha256"] = "0" * 64
    _sync(tasks)
    result = tasks.get(group)
    rounds = [arm["rounds"][0] for arm in result["arms"]]
    if case == "legacy_retry":
        assert writes == ["run", "file", "run"] * 2
        assert tasks.get(blocked)["arms"] == before["arms"]
    if case in ("legacy_retry", "fresh", "accepted"):
        assert len(platform.payloads) == 2 and not result["can_retry_delivery"]
        assert all(p["tasks"] == ["expr-try-catch-errors"] and p["repeats"] == [1] for p in posts)
        assert all(row["delivery"]["sync_status"] == "not_reported" and
                   "theseus_sync" not in row["delivery"] for row in rounds)
        assert posts == [p for p in platform.payloads for _ in range(1 if case == "accepted" else 2)]
    else:
        assert not platform.payloads
        if case == "timeout":
            platform.now += 31
            _sync(tasks)
            assert len(posts) == 1 and rounds[0]["phase"] == "confirm"
        else:
            assert all(row["phase"] == "rejected" for row in rounds)
            assert len(posts) == {"again": 4, "other_422": 2, "changed": 0, "failed": 2, "no_version_view": 0}[case]
            if case == "again":
                assert not result["can_retry_delivery"] and all(row["delivery"]["guard_rejected"] for row in rounds)
                assert result["needs_backend_repair"]
                with pytest.raises(EvalPlatformError):
                    tasks.retry_pair(group)
                # A server-side repair must never be overwritten, even when the
                # original local files are gone or the server still rejects.
                for path in (tmp_path / "agent-packages").iterdir():
                    path.unlink()
                manifest = tasks.repair_manifest(group)
                assert manifest == tuple((v["id"], v["file_size"], v["file_sha256"]) for v in versions.values())
                writes.clear()
                rejected = tasks.retry_pair(group, after_repair=True)
                _sync(tasks)
                assert writes == ["run", "run"] and tasks.get(rejected)["needs_backend_repair"]
                platform._post_authorized_round = accept
                repaired = tasks.retry_pair(rejected, after_repair=True)
                _sync(tasks)
                assert tasks.retry_pair(rejected, after_repair=True) == repaired
                assert len(platform.payloads) == 2 and writes == ["run", "run"]
                assert [a["version"] for a in result["arms"]] == [p["version"] for p in platform.payloads]
                assert not tasks.get(repaired)["needs_backend_repair"] and tasks.get(group)["arms"] == result["arms"]
                with pytest.raises(EvalPlatformError):
                    tasks.repair_manifest(repaired)


def test_default_pair_previews_one_task_without_dispatch(platform):
    platform.suites = Mock(return_value=[{"slug": "other"}, {"slug": PILOT["suite"]}])
    windows = {"embed-v1": LARGE, "tts-demo": LARGE, "short-coder": SMALL, "demo": LARGE,
               "myai/deepseek-v4.1-flash-codeagent": None, "demo-coder": LARGE}
    platform.model_windows = Mock(return_value=windows)
    result = catalog(platform)
    platform.model_windows.assert_called_once_with()
    assert result["model_source"] == "gateway"
    assert result["defaults"] == {**PILOT, "key": "smoke", "model": "demo-coder", "focus": "board", "confirmed_capacity": False,
                                  "inferhub": True, "analysis_model": ""}
    plan = result["default_plan"]
    assert plan == preview(platform, result["defaults"])
    assert plan["model"] == "myai/demo-coder" and plan["baseline_verified"]
    assert plan["attempts"] == 2 and plan["inferhub"] and not plan["blocked"]
    assert plan["tasks"] == ["expr-try-catch-errors"] and plan["repeats"] == [1]
    assert [(a["window"], a["opencode"]) for a in plan["arms"]] == [(SMALL, "scout"), (LARGE, "native")]
    assert all("time_limit_s" not in a for a in plan["arms"]) and len(plan["comparisons"]) == 1
    assert not platform.builds and not platform.payloads
    windows["myai/deepseek-v4.1-flash-codeagent"] = LARGE
    assert catalog(platform)["default_plan"]["model"] == "myai/deepseek-v4.1-flash-codeagent"


def test_pair_without_gateway_reuses_only_completed_opencode_routes(platform):
    platform.suites = Mock(return_value=[{"slug": PILOT["suite"]}])
    platform.model_windows = Mock(return_value={})
    platform.recent_runs = Mock(return_value=[
        {"agent_engine": "claude-code", "status": "done", "model": "other"},
        {"agent_engine": "opencode", "status": "failed", "model": "failed"},
        {"agent_engine": "opencode", "status": "done", "model": "myai/bad model"},
        {"agent_engine": "opencode", "status": "done", "model": "myai/myai/invalid"},
        {"agent_engine": "OpenCode", "status": "done", "model": "myai/demo"},
        {"status": "partial", "model": "myai/previous"},
    ])
    result = catalog(platform)
    assert result["model_source"] == "history"
    assert result["windows"] == {"myai/demo": None, "myai/previous": None}
    assert not platform.model_windows()
    assert result["default_plan"] == preview(platform, result["defaults"])
    assert result["default_plan"]["model"] == "myai/demo" and not result["default_plan"]["baseline_verified"]
    platform.recent_runs.side_effect = EvalPlatformError("unavailable")
    result = catalog(platform)
    assert "default_plan" not in result and result["issue"]


def test_pair_does_not_silently_substitute_another_suite_or_short_window(platform):
    platform.tasks = Mock()
    result = catalog(platform)
    assert "default_plan" not in result and "perf-acceptance" in result["issue"]
    platform.suites = Mock(return_value=[{"slug": PILOT["suite"]}])
    platform.model_windows = Mock(return_value={"short": SMALL - 1, "embedding": LARGE, "reranker": LARGE})
    result = catalog(platform)
    assert "default_plan" not in result and "1M" in result["issue"]
    platform.tasks.assert_not_called()


def test_pair_prefers_unconfirmed_capacity_over_known_ineligible_route(platform):
    platform.suites = Mock(return_value=[{"slug": PILOT["suite"]}])
    platform.model_windows = Mock(return_value={"short": SMALL, "unconfirmed": None})
    result = catalog(platform)
    assert result["defaults"]["model"] == "unconfirmed"
    assert not result["default_plan"]["baseline_verified"]


def test_default_dispatch_pairs_the_same_model_task_and_round(tmp_path, platform):
    platform.suites = Mock(return_value=[{"slug": PILOT["suite"]}])
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, catalog(platform)["defaults"])
    # After the platform accepts the first job, do not wait for it to finish.
    run = platform.run
    platform.run = lambda eid: {"status": "running"}
    _sync(tasks)
    assert len(platform.payloads) == 2
    platform.run = run
    platform.now += 15
    _sync(tasks)
    assert len(platform.builds) == len(platform.payloads) == 2
    assert [row["variant"] for row in platform.payloads] == ["new", "baseline"]
    assert [platform.builds[row["version"]]["window"] for row in platform.payloads] == [SMALL, LARGE]
    for row in platform.payloads:
        assert row["model"] == "myai/demo" and row["tasks"] == ["expr-try-catch-errors"]
        assert row["repeats"] == [1] and row["start_judge"]
    assert tasks.get(job)["experiment_metrics"]["comparisons"][0]["pairs"] == 1


def test_quick_one_submission_verifies_execution_and_accepts_a_200k_model(tmp_path, platform):
    platform.capacity = SMALL
    platform.suites = Mock(return_value=[{"slug": QUICK["suite"]}])
    result = catalog(platform)
    assert "default_plan" not in result and "1M" in result["issue"] and result["defaults"]["key"] == "smoke"
    defaults = {**result["defaults"], "key": "quick"}
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, defaults)
    assert not tasks.get(job)["experiment_metrics"]["check"]["submitted"]
    _sync(tasks)
    assert tasks.review_once() and not tasks.review_once()
    result = tasks.get(job)
    assert len(platform.builds) == len(platform.payloads) == 1
    spec = platform.payloads[0]
    assert spec["tasks"] == ["expr-try-catch-errors"] and spec["repeats"] == [1] and spec["start_judge"]
    assert platform.builds[spec["version"]] == {"window": SMALL, "abilities": list(abilities.ALL),
                                               "time_limit_s": 300, "opencode": "scout"}
    assert result["experiment_metrics"]["check"]["verified"]
    assert not result["experiment_metrics"]["comparisons"] and not result["experiment_metrics"]["metrics"]
    assert result["diagnosis"]["status"] == "ready" and platform.diagnose.call_args.kwargs["inferhub"]
    with pytest.raises(EvalPlatformError, match="1,000,000"):
        preview(platform, PILOT)


@pytest.mark.parametrize("mismatch", [{}, {"label": "other"}, {"version_label": "other"},
                                      {"evaluation_id": 999}, {"version_id": 999}])
def test_running_quick_detects_late_runner_fallback_and_quarantines_grade(tmp_path, platform, monkeypatch, mismatch):
    seen = []

    def uploaded(client, pkg, confirmed_ref, audit):
        seen.append(confirmed_ref)
        audit.update(source="upload", version_id=1, slot="unknown")
        return "1"

    monkeypatch.setattr(eval_tasks, "ensure_version", uploaded)
    platform.abort = Mock()
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, QUICK)
    state = {"status": "running"}
    platform.run = lambda eid: {"label": platform.payloads[0]["label"], **state, **mismatch}
    platform.events = lambda eid: [{"message": "取 cli_package 下载失败，正在重试", "ts": platform.now}]
    _sync(tasks)
    first, = tasks.get(job)["arms"][0]["rounds"]
    platform.now += 15
    _sync(tasks)
    second, = tasks.get(job)["arms"][0]["rounds"]
    assert second["progress_at"] == first["progress_at"] < second["synced_at"]
    assert not second["runner_fault"] and not platform.abort.called
    platform.events = lambda eid: [{"message": "run start bin=<本地 OPENCODE_BIN>"}, {"message": "agent start"}]
    platform.now += 15
    _sync(tasks)
    assert tasks.get(job)["runner_fault"] == "runner_fallback"
    assert platform.abort.call_count == int(not mismatch)
    if not mismatch:
        platform.abort.assert_called_once_with(1)
    platform.events = lambda eid: []
    platform.now += 15
    state["status"] = "done"
    _sync(tasks)
    result = tasks.get(job)
    check = result["experiment_metrics"]["check"]
    assert check["runner_fault"] and check["passed"] is None and not check["verified"] and not check["graded"]
    assert not result["arms"][0]["stats"]["runs"] and not result["arms"][0]["uses"]["traced"]
    assert len(platform.payloads) == 1 and platform.abort.call_count == int(not mismatch)
    _submit(tasks, QUICK)
    assert tasks.sync_once()
    assert seen == [None, ""]


def test_quick_delayed_logs_finish_with_explicit_gaps_in_two_minutes(tmp_path, platform):
    platform.logs_ready = False
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, {**QUICK, "inferhub": True})
    _sync(tasks)
    start = platform.now
    for delay in eval_tasks._QUICK_TRACE_RETRY:
        assert not tasks.review_once()
        platform.now += delay
        _sync(tasks)
    assert platform.now - start == 120 and tasks.review_once()
    check = tasks.get(job)["experiment_metrics"]["check"]
    assert check["passed"] and not check["trace"] and not check["verified"]
    platform.logs_ready = True
    tasks.retry_review(job)
    _sync(tasks)
    assert tasks.review_once() and tasks.get(job)["experiment_metrics"]["check"]["verified"]
    assert len(platform.payloads) == 1


def test_existing_fallback_can_recover_late_evidence_without_reattributing_the_grade(tmp_path, platform):
    path = tmp_path / "db"
    tasks = EvalTasks(path, platform)
    job = _submit(tasks, {**QUICK, "inferhub": True})
    _sync(tasks)
    assert tasks.review_once()
    member = tasks.get(job)["arms"][0]["id"]
    # Simulate evidence left by the old portal, including its overconfident report.
    with sqlite3.connect(path) as db:
        db.execute("UPDATE traces SET summary=NULL,failures=6,due=NULL")
        db.execute("UPDATE rounds SET events=?", (json.dumps([{"message": "run start bin=<本地 OPENCODE_BIN>"},
                   {"message": "version example has no cli_package artifact"}]),))
        db.execute("UPDATE experiment_reviews SET report=?", (json.dumps({"summary": "该次 ASES 已通过判题。"}),))
        db.execute("ALTER TABLE traces DROP COLUMN readback")
        db.execute("ALTER TABLE rounds DROP COLUMN runner_fault")
    restored = EvalTasks(path, platform)
    result = restored.get(job)
    first, = result["arms"][0]["rounds"][0]["reads"]
    assert first["code"] == "legacy_unknown" and first["failures"] == 6 and first["platform_passed"]
    assert "已排除" in result["diagnosis"]["summary"] and result["runner_fault"] == "missing_cli_package"
    assert not result["experiment_metrics"]["check"]["loop_verified"]
    assert result["arms"][0]["rounds"][0]["delivery"]["local_binary"]
    platform.diagnose.reset_mock()
    assert restored.refresh_traces(member, 1) == 1
    with pytest.raises(EvalPlatformError, match="正在收集"):
        restored.refresh_traces(member, 1)
    _sync(restored)
    assert not restored.review_once() and not platform.diagnose.called and len(platform.payloads) == 1
    result = restored.get(job)
    check = result["experiment_metrics"]["check"]
    assert not check["verified"] and not check["graded"] and not result["arms"][0]["stats"]["runs"]
    recovered, = result["arms"][0]["rounds"][0]["reads"]
    assert recovered["code"] == "parsed" and recovered["ases"]["calls"]["main"] == 1
    assert not recovered["pending"] and recovered["platform_passed"]
    assert restored.get(member)["rounds"][0]["reads"] == [recovered]


@pytest.mark.parametrize("source", ["rules", "inferhub"])
def test_recollect_missing_attempt_then_check_requested_analysis(tmp_path, platform, source):
    path = tmp_path / "db"
    tasks = EvalTasks(path, platform)
    job = _submit(tasks, {**QUICK, "inferhub": True})
    _sync(tasks)
    assert tasks.review_once()
    member = tasks.get(job)["arms"][0]["id"]
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM traces")
        db.execute("UPDATE rounds SET attempts='[]'")
    with pytest.raises(EvalPlatformError, match="标签"):
        tasks.refresh_traces(member, 1)
    platform.run = lambda eid: {"label": platform.payloads[0]["label"], "evaluation_id": eid}
    platform.diagnose.return_value = {"source": source}
    assert tasks.refresh_traces(member, 1) == 1
    assert not tasks.review_once()
    _sync(tasks)
    assert tasks.review_once()
    result = tasks.get(job)
    check = result["experiment_metrics"]["check"]
    assert check["verified"] and check["passed"]
    assert check["analysis_ok"] == check["loop_verified"] == (source == "inferhub")
    assert len(platform.payloads) == 1


def test_failed_download_persists_stage_and_patch_without_remote_errors(tmp_path, platform, monkeypatch):
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, QUICK)
    platform.artifacts = Mock(return_value=[{"id": 1, "kind": "agent_log"}, {"id": 2, "kind": "patch", "bytes": 9}])
    platform.artifact = Mock(side_effect=EvalPlatformError("private upstream error", status=403, http_status=403))
    monkeypatch.setattr(eval_observability, "trace", _real_trace)
    _sync(tasks)
    result = tasks.get(job)
    evidence, = result["arms"][0]["rounds"][0]["reads"]
    assert evidence["code"] == "download_error" and evidence["pending"] and evidence["failures"] == 1
    assert evidence["patch"] == result["experiment_metrics"]["check"]["patch"] == "listed"
    assert evidence["http_status"] == 403 and "private upstream error" not in json.dumps(result)
    assert not result["experiment_metrics"]["check"]["trace"]


def test_failed_manual_refresh_preserves_prior_capture_without_using_it_to_verify(tmp_path, platform):
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, QUICK)
    _sync(tasks)
    assert tasks.review_once()
    member = tasks.get(job)["arms"][0]["id"]
    assert tasks.get(job)["experiment_metrics"]["check"]["verified"]
    platform.logs_ready = False
    assert tasks.refresh_traces(member, 1) == 1
    _sync(tasks)
    assert tasks.review_once()
    result = tasks.get(job)
    record, = result["arms"][0]["rounds"][0]["reads"]
    assert record["previous_only"] and record["code"] == "read_error" and not record["pending"]
    assert not result["experiment_metrics"]["check"]["verified"]
    with sqlite3.connect(tasks.database) as db:
        assert json.loads(db.execute("SELECT summary FROM traces").fetchone()[0])["ases"]["opencode"] == "scout"


@pytest.mark.parametrize("size,data,expected", [
    (0, b"", "empty"), (12, b"", "empty"), (1, b"\n", "empty"), (10, b"diff --git", "nonempty"),
    (None, b"   ", "empty"), (None, b"diff --git", "nonempty"),
])
def test_check_patch_never_uses_historical_files_or_stores_contents(size, data, expected):
    client = Mock()
    client.artifacts.return_value = [{"id": 1, "kind": "agent_log"},
                                     {"id": 2, "kind": "patch", "historical": True, "size": 55},
                                     {"id": 3, "kind": "patch", "bytes": size}]
    client.artifact.side_effect = [EvalContent(b'{"type":"result","is_error":false}', 34, False),
                                   EvalContent(data, len(data), False)]
    trace = eval_observability.trace(client, 13, "2", full=True, verify_patch=True)
    assert trace["summary"]["patch"] == expected and "diff --git" not in json.dumps(trace)
    assert client.artifact.call_count == (1 if size == 0 else 2)
    if size != 0:
        assert client.artifact.call_args.args == (13, "2", 3)


def test_clipped_blank_preview_cannot_prove_patch_is_empty_or_nonempty():
    client = Mock()
    client.artifact.return_value = EvalContent(b"   ", 12, True)
    rows = [{"id": 1, "kind": "patch", "historical": False, "bytes": 12}]
    assert eval_observability._patch_status(client, 13, "2", rows) == "listed"
    client.artifact.assert_called_once_with(13, "2", 1)


def test_preview_is_stable_and_uses_same_tasks_for_single_switch_retests(platform):
    pilot = preview(platform, PILOT)
    assert pilot["attempts"] == 18 and pilot["tasks"][0] == "expr-try-catch-errors"
    assert [(a["opencode"], a["window"]) for a in pilot["arms"]] == [
        ("scout", SMALL), ("native", LARGE), ("native", SMALL)]
    platform.ids.reverse()
    assert preview(platform, {**PILOT, "model": "myai/demo"}) == pilot
    smoke = preview(platform, {**PILOT, "key": "smoke"})
    assert smoke["attempts"] == 2 and smoke["tasks"] == pilot["tasks"][:1]
    assert smoke["arms"] == pilot["arms"][:2] and len(smoke["comparisons"]) == 1
    full = preview(platform, {**PILOT, "key": "ablation"})
    assert full["tasks"][:6] == pilot["tasks"] and full["attempts"] == 108
    assert {c["ability"] for c in full["comparisons"]} == set(abilities.ALL)
    for comparison in full["comparisons"]:
        arms = [full["arms"][comparison[side]] for side in ("right", "left")]
        assert set(arms[1]["abilities"]) == set(arms[0]["abilities"]) | {comparison["ability"]}
        assert comparison["ability"] not in arms[0]["abilities"]
        focus = preview(platform, {**PILOT, "key": "focus", "focus": comparison["ability"]})
        assert focus["arms"] == arms and focus["tasks"] == full["tasks"]
        assert focus["repeats"] == [1, 2, 3] and focus["attempts"] == 72
    repeat = preview(platform, {**PILOT, "key": "repeat"})
    assert repeat["attempts"] == 270 and repeat["tasks"] == sorted(platform.ids)
    platform.ids.append(platform.ids[0])
    with pytest.raises(EvalPlatformError, match="重复"):
        preview(platform, PILOT)


def test_gateway_limit_cannot_be_overridden_by_operator(platform):
    platform.capacity = SMALL
    with pytest.raises(EvalPlatformError, match="1,000,000"):
        preview(platform, {**PILOT, "confirmed_capacity": True})
    assert preview(platform, {**PILOT, "key": "ablation"})["requested_window"] == SMALL
    platform.capacity = None
    assert not preview(platform, PILOT)["baseline_verified"]
    assert preview(platform, FORMAL)["blocked"]
    confirmed = preview(platform, {**FORMAL, "confirmed_capacity": True})
    assert not confirmed["blocked"] and confirmed["baseline_verified"] and confirmed["capacity"] is None


def test_formal_keeps_full_holdout_and_never_schedules_analysis(tmp_path, platform):
    tasks = EvalTasks(tmp_path / "db", platform)
    for suite in ACCEPTANCE:
        with pytest.raises(EvalPlatformError, match="验收"):
            preview(platform, {**PILOT, "suite": suite})
    with pytest.raises(EvalPlatformError, match="验收"):
        preview(platform, {**FORMAL, "suite": PILOT["suite"]})
    platform.task_count += 1
    with pytest.raises(EvalPlatformError, match="完整"):
        _submit(tasks, FORMAL)
    assert not platform.builds
    platform.task_count -= 1
    removed = platform.ids.pop()
    platform.task_count -= 1
    with pytest.raises(EvalPlatformError, match="30"):
        _submit(tasks, FORMAL)
    platform.ids.append(removed)
    platform.task_count += 1
    selection = {**FORMAL, "inferhub": True, "analysis_model": "ignored"}
    with pytest.raises(EvalPlatformError, match="保留集"):
        _submit(tasks, selection)
    assert not platform.builds
    job = tasks.submit({"experiment": selection, "digest": preview(platform, selection)["digest"],
                        "holdout": {"checked": True, "slug": selection["suite"], "reason": "独立验收"}})
    _sync(tasks)
    result = tasks.get(job)
    plan = result["experiment"]
    assert not plan["inferhub"] and not plan["analysis_model"] and "diagnosis" not in result
    assert plan["tasks"] == sorted(platform.ids) and plan["attempts"] == 180
    assert [p["repeats"] for p in platform.payloads] == [[1], [1], [2], [2], [3], [3]]
    assert result["experiment_metrics"]["comparisons"][0]["pairs"] == 90
    assert not tasks.review_once()
    with pytest.raises(EvalPlatformError, match="InferHub"):
        tasks.retry_review(job)
    with pytest.raises(EvalPlatformError, match="InferHub"):
        tasks.retry_review(job, analysis_model="analyst")
    platform.diagnose.assert_not_called()


def test_digest_blocks_drift_but_request_replay_recovers_committed_job(tmp_path, platform):
    tasks = EvalTasks(tmp_path / "db", platform)
    plan = preview(platform, PILOT)
    request = {"experiment": PILOT, "digest": plan["digest"]}
    ident = "a" * 32
    assert tasks.submit(request, request_id=ident) == ident
    platform.ids.remove(plan["tasks"][0])
    restarted = EvalTasks(tasks.database, platform)
    assert restarted.submit(request, request_id=ident) == ident
    assert restarted.get(ident)["experiment"] == plan
    with pytest.raises(EvalPlatformError, match="预览") as drift:
        restarted.submit(request, request_id="b" * 32)
    assert drift.value.status == 409
    with pytest.raises(EvalPlatformError, match="编号") as conflict:
        restarted.submit({**request, "digest": preview(platform, PILOT)["digest"]}, request_id=ident)
    assert conflict.value.status == 409
    assert len(tasks.history()) == 1 and not platform.payloads


def test_restart_collects_late_logs_then_reviews_persisted_metrics_once(tmp_path, platform):
    tasks = EvalTasks(tmp_path / "db", platform)
    platform.logs_ready = False
    job = _submit(tasks, {**PILOT, "inferhub": True, "analysis_model": "review-model"})
    assert not tasks.review_once()
    _sync(tasks)
    waiting = tasks.get(job)
    assert waiting["status"] == "done" and waiting["diagnosis"]["status"] == "waiting"
    assert not tasks.review_once() and waiting["experiment_metrics"]["comparisons"][0]["window_checked"] == 0
    assert [p["variant"] for p in platform.payloads] == ["new", "baseline", "baseline"]
    for spec, arm in zip(platform.payloads, waiting["experiment"]["arms"], strict=True):
        assert spec["tasks"] == waiting["experiment"]["tasks"] and spec["model"] == "myai/demo"
        assert spec["agent_engine"] == "opencode" and spec["start_judge"]
        assert platform.builds[spec["version"]] == {k: arm[k] for k in ("window", "abilities", "opencode")}
    platform.now += 60
    platform.logs_ready = True
    resumed = EvalTasks(tasks.database, platform)
    _sync(resumed)
    assert resumed.review_once() and not resumed.review_once()
    platform.diagnose.assert_called_once()
    options = platform.diagnose.call_args.kwargs
    assert options["client"] is platform and options["model"] == "review-model" and options["inferhub"]
    offline = EvalTasks(tasks.database, None).get(job)
    assert offline["diagnosis"] == {"status": "ready", "note": "analysis"}
    assert offline["experiment_metrics"] == options["metrics"]
    north = offline["experiment_metrics"]["comparisons"][0]
    assert north["wins"] == 6 and north["window_checked"] == 12 and north["baseline_verified"]
    assert len(offline["experiment_metrics"]["metrics"]) == 6
    resumed.retry_review(job)
    assert resumed.review_once() and platform.diagnose.call_count == 2
    assert not resumed.sync_once() and len(platform.payloads) == 3


def test_analysis_never_uses_an_old_log_when_current_log_is_late():
    platform = Mock()
    platform.artifacts.return_value = [{"id": 5, "kind": "agent_log", "historical": True}]
    with pytest.raises(EvalPlatformError) as error:
        eval_observability.trace(platform, 23, "1", full=True)
    assert error.value.status == 404
    platform.artifact.assert_not_called()


def test_exhausted_trace_retries_allow_analysis_and_stopped_jobs_skip_it(tmp_path, platform):
    tasks = EvalTasks(tmp_path / "db", platform)
    platform.ids = ["single"]
    platform.logs_ready = False
    skipped = _submit(tasks, PILOT)
    assert tasks.stop(skipped) == "aborted"
    assert tasks.get(skipped)["diagnosis"]["status"] == "skipped"
    job = _submit(tasks, PILOT)
    _sync(tasks)
    for delay in eval_tasks._TRACE_RETRY:
        assert not tasks.review_once()
        platform.now += delay
        _sync(tasks)
    assert tasks.review_once() and not tasks.review_once()
    assert not platform.diagnose.call_args.kwargs["inferhub"]
    result = tasks.get(job)
    assert result["diagnosis"]["status"] == "ready"
    assert not result["experiment_metrics"]["comparisons"][0]["baseline_verified"]


def test_smoke_exit_124_checks_rounds_only_until_the_current_log_arrives(tmp_path, platform, monkeypatch):
    monkeypatch.setattr(eval_tasks.eval_diagnosis, "diagnose", _real_diagnose)
    monkeypatch.setattr(eval_tasks.eval_observability, "trace", _real_trace)
    monkeypatch.setattr(eval_tasks, "_TRACE_RETRY", ())
    attempts = platform.attempts

    def outcome(eid):
        rows = attempts(eid)
        if eid == 1:
            rows[0].update(status="failed", agent_exit=124, tool_calls=0, resolved=False)
        else:
            rows[0].update(agent_exit=0, resolved=True)
        return rows

    platform.attempts = outcome
    platform.artifacts = lambda eid, aid: [] if eid == 1 else [{"id": 9, "kind": "agent_log"}]
    platform.artifact = Mock(return_value=EvalContent(b'{"type":"result","is_error":false}', None, False))
    platform.rounds = Mock(return_value=EvalContent(b'[{"request":{"messages":["private-sample"]}}]', None, False))
    platform.run_log = Mock(return_value=EvalContent(b"(no log)", None, False))
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, {**PILOT, "key": "smoke", "inferhub": False})
    _sync(tasks)
    assert tasks.review_once()
    first = tasks.get(job)
    assert "1/2 组轨迹摘要" in first["diagnosis"]["summary"]
    assert "1 条请求记录" in str(first["diagnosis"]) and "private-sample" not in str(first)
    assert first["experiment_metrics"]["comparisons"][0]["single_task"]["arms"][0]["missing_log"]
    platform.artifacts = lambda eid, aid: [{"id": 9, "kind": "agent_log"}]
    tasks.retry_review(job)
    _sync(tasks)
    assert tasks.review_once()
    updated = tasks.get(job)
    assert "2/2 组轨迹摘要" in updated["diagnosis"]["summary"]
    assert "1 条请求记录" not in str(updated["diagnosis"])
    assert not updated["experiment_metrics"]["comparisons"][0]["single_task"]["arms"][0]["missing_log"]
    platform.rounds.assert_called_once_with(1, "1")
    platform.run_log.assert_called_once_with(1)
    assert len(platform.payloads) == len(platform.builds) == 2


def test_retry_selects_an_analysis_model_across_restart_without_changing_the_pair(tmp_path, platform):
    db = tmp_path / "db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE experiment_reviews (
            group_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'waiting', ticket TEXT, report TEXT)""")
    tasks = EvalTasks(db, platform)
    job = _submit(tasks, {**PILOT, "key": "smoke", "inferhub": False})
    _sync(tasks)
    assert tasks.review_once() and not platform.diagnose.call_args.kwargs["inferhub"]
    original = tasks.get(job)["experiment"]
    # The local analyst may be reachable even when the original Eval platform is offline.
    tasks = EvalTasks(db, None)
    for invalid in ("bad id", "https://example.org", "#manual", "rerank", "x" * 257):
        with pytest.raises(EvalPlatformError, match="分析模型"):
            tasks.retry_review(job, analysis_model=invalid)
    tasks.retry_review(job, analysis_model="team/review-v2")
    assert tasks.get(job)["diagnosis"] == {"status": "waiting", "requested_model": "team/review-v2"}
    with pytest.raises(EvalPlatformError, match="尚未结束"):
        tasks.retry_review(job, analysis_model="duplicate")
    resumed = EvalTasks(db, None)
    assert resumed.review_once() and not resumed.review_once()
    options = platform.diagnose.call_args.kwargs
    assert options["inferhub"] and options["model"] == "team/review-v2"
    assert resumed.get(job)["diagnosis"]["requested_model"] == "team/review-v2"
    resumed.retry_review(job, analysis_model="")
    assert resumed.review_once() and platform.diagnose.call_args.kwargs["inferhub"]
    assert platform.diagnose.call_args.kwargs["model"] == ""
    assert resumed.get(job)["experiment"] == original and len(platform.payloads) == 2


def test_smoke_reanalysis_refreshes_both_legacy_logs_without_resubmission(tmp_path, platform, monkeypatch):
    tasks = EvalTasks(tmp_path / "db", platform)
    job = _submit(tasks, {**PILOT, "key": "smoke", "inferhub": False})
    _sync(tasks)
    assert tasks.review_once() and len(platform.payloads) == 2
    data = json.dumps({"type": "result", "is_error": True, "num_turns": 0, "duration_ms": 1,
                       "duration_api_ms": 0, "subtype": "error_during_execution",
                       "result": "Supply OPENAI_BASE_URL, ANTHROPIC_BASE_URL or provider.options.baseURL",
                       "ases": {"calls": {"main": 0, "expert": 0, "consult": 0}}}).encode()
    platform.artifacts = Mock(return_value=[{"id": 1, "kind": "agent_log"}])
    platform.artifact = Mock(return_value=EvalContent(data, len(data), False))
    refresh = Mock(wraps=_real_trace)
    monkeypatch.setattr(eval_tasks.eval_diagnosis, "diagnose", _real_diagnose)
    monkeypatch.setattr(eval_tasks.eval_observability, "trace", refresh)
    tasks.retry_review(job)
    assert not tasks.review_once()
    _sync(tasks)
    assert tasks.review_once() and not tasks.review_once()
    assert {call.args[1] for call in refresh.call_args_list} == {1, 2}
    assert refresh.call_count == 2 and all(call.kwargs["verify_patch"] for call in refresh.call_args_list)
    result = tasks.get(job)
    assert platform.artifact.call_count == 2 and result["diagnosis"]["status"] == "ready"
    assert "同一启动错误" in result["diagnosis"]["summary"]
    pair = result["experiment_metrics"]["comparisons"][0]
    assert pair["pairs"] == 0 and all(row["startup_code"] == "missing_base_url" for row in pair["single_task"]["arms"])
    assert len(platform.payloads) == len(platform.builds) == 2


@pytest.mark.parametrize("case", ["fresh", "already", "lost", "conflict", "forbidden", "stop", "stale",
                                  "rejected", "original", "timeout", "interrupted"])
def test_controller_pair_verifies_both_before_any_run(tmp_path, platform, monkeypatch, case):
    from ases import eval_controller

    monkeypatch.setattr(eval_tasks, "ensure_version", eval_program.ensure_version)
    platform.artifact_contract = lambda: ArtifactAPI(documented=True, listing=True, implicit_kind=True)
    versions, uploads, requests, submitted = {}, [], [], []
    platform.versions = lambda: list(versions.values())
    tasks = EvalTasks(tmp_path / "db", platform)
    accept = platform._post_authorized_round

    def register(label, engine):
        ref = len(versions) + 443
        versions[str(ref)] = {"id": ref, "label": label, "engine": engine}
        return versions[str(ref)]

    def upload(ref, path, *, contract):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        versions[ref].update(file_sha256=digest, file_size=path.stat().st_size)
        uploads.append(ref)
        if case == "original":
            return {"sha256": digest}
        sync = "already" if case == "already" else "failed: 404 version not found"
        if case == "forbidden" and ref == "444":
            sync = "failed: 403 private"
        return {"sha256": digest, "theseus_sync": sync}

    def listing(ref):
        row = versions[ref]
        digest = "0" * 64 if case == "conflict" and ref == "444" else row["file_sha256"]
        return {"version_id": int(ref), "label": row["label"],
                "items": [{"kind": "binary", "size": row["file_size"], "sha256": digest}]}

    def submit(payload, *, authorized_suite):
        submitted.append(payload["version"])
        if case == "rejected" or case == "original" and not requests:
            raise EvalPlatformError("缺包", status=422, http_status=422, code="missing_cli_package")
        if case == "timeout":
            raise EvalPlatformError("timeout", status=408, http_status=408)
        assert requests
        return accept(payload, authorized_suite=authorized_suite)

    def controller(endpoint, packages):
        assert endpoint == platform.base_url
        assert packages == [(v["id"], v["file_size"], v["file_sha256"]) for v in versions.values()]
        assert len(packages) == 2 and not submitted
        assert not EvalTasks(tasks.database, platform).sync_once()
        requests.append(packages)
        if case == "lost" and len(requests) == 1:
            raise EvalPlatformError("控制机核验超时", status=422)
        if case == "stop":
            tasks.stop(group)
        if case == "interrupted" and len(requests) == 1:
            raise KeyboardInterrupt
        return ["verified", "repaired"]

    platform.register_version, platform.version_artifacts = register, listing
    platform.upload_binary, platform._post_authorized_round = upload, submit
    platform.runs = Mock(return_value=[])
    monkeypatch.setattr(eval_controller, "verify", controller)
    selection = {**PILOT, "key": "smoke"}
    if case == "original":
        original = _submit(tasks, selection)
        _sync(tasks)
        assert len(submitted) == len(uploads) == 4 and not platform.payloads
        assert tasks.get(original)["needs_backend_repair"]
        submitted.clear()
        uploads.clear()
        for path in (tmp_path / "agent-packages").iterdir():
            path.unlink()

    monkeypatch.setenv("ASES_EVAL_REPAIR_URL", platform.base_url)
    monkeypatch.setenv("ASES_EVAL_REPAIR_SSH", "eval-controller")
    if case == "original":
        assert tasks.get(original)["auto_repair"] and not requests
        group = tasks.retry_pair(original, after_repair=True)
        assert tasks.retry_pair(original, after_repair=True) == group
    else:
        group = _submit(tasks, selection)
    if case == "stale":
        monkeypatch.delenv("ASES_EVAL_REPAIR_SSH")
        monkeypatch.delenv("ASES_EVAL_REPAIR_URL")
    tasks = EvalTasks(tasks.database, platform)
    if case == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            tasks.sync_once()
        platform.now += 901
    _sync(tasks)
    job = tasks.get(group)
    if case in ("conflict", "forbidden", "stale"):
        assert not requests and not submitted and "private" not in json.dumps(job)
        assert all(a["rounds"][0]["delivery"]["controller_status"] == "not_checked" for a in job["arms"])
        return
    if case == "stop":
        assert job["status"] == "aborted" and not submitted
        return
    if case == "lost":
        assert not submitted and job["auto_repair"] and job["needs_backend_repair"]
        assert tasks.repair_manifest(group) == tuple(requests[0])
        retry = tasks.retry_pair(group, after_repair=True)
        _sync(tasks)
        job = tasks.get(retry)
    assert len(uploads) == (0 if case == "original" else 2)
    assert len(requests) == (2 if case in ("lost", "interrupted") else 1)
    if case == "timeout":
        platform.now += 31
        _sync(tasks)
        assert len(submitted) == 1 and not platform.payloads
        return
    assert submitted == [row["label"] for row in versions.values()]
    if case == "rejected":
        assert not platform.payloads and job["needs_backend_repair"]
        assert all(a["rounds"][0]["delivery"]["guard_rejected"] for a in job["arms"])
    else:
        assert len(platform.payloads) == 2
        assert [a["rounds"][0]["delivery"]["controller_status"] for a in job["arms"]] == ["verified", "repaired"]
        assert all(p["tasks"] == ["expr-try-catch-errors"] for p in platform.payloads)
