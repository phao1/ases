"""Desktop polling and two-run acceptance, with no network, paid submissions or system Git."""

import json
import sys
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from ases import eval_loop, eval_share
from test_eval_performance import Platform, pair, review

A, B, PLAN = "1" * 32, "2" * 32, "a" * 64


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_loop, "ROOT", tmp_path)
    plan, arms, traces = pair()
    arms[0]["rounds"][0]["attempts"][0]["agent_exit"] = 0
    trace = traces["full"][(1, "20")]
    trace.update(failed=False, subtype="success")
    trace.pop("stop_code", None)
    report = review(plan, arms, traces, client=Platform())
    report.update(status="ready", source="inferhub", model="private-name", summary="private-data")
    plan.update(formal=False, attempts=2, digest=PLAN)
    job = dict(id=A, can_download_logs=True, status="done", finished_at=1, diagnosis=report, experiment=plan)

    def fetch(path):
        if path.startswith("/api/jobs/"):
            return json.dumps(job).encode()
        assert path == f'/api/eval/jobs/{job["id"]}/diagnostics.zip'
        return eval_share.archive(report)

    monkeypatch.setattr(eval_loop, "_get", fetch)
    return job


def test_probe_verifies_zip_and_never_promotes_old_job(job, tmp_path, capsys):
    job["diagnosis"].update(source="rules", model_error="private-failure")
    result = eval_loop.collect(A, probe=True)
    assert result["state"] == "PROBE_OK" and result["source"] == "fallback"
    expected = result["expected"]
    assert len(expected.pop("nonce")) == 24
    assert expected == {"scores": {"f2p": [79, 79], "p2p": [1000, 1000]}, "program_s": 4435.209,
                        "uncached": 2611360}
    folder = tmp_path / "probe" / A
    assert {p.name for p in folder.iterdir()} == {eval_loop.ZIP, eval_loop.TEXT}
    text = (folder / eval_loop.TEXT).read_bytes()
    assert result["text_bytes"] == len(text) <= 2048
    assert result["zip_bytes"] == (folder / eval_loop.ZIP).stat().st_size
    assert text == eval_share.brief(job["diagnosis"])
    assert "使用本机规则" in text.decode() and "4435.209 秒" in text.decode()
    assert b"private" not in text and A.encode() not in text
    with ZipFile(folder / eval_loop.ZIP) as z:
        assert all(b"private-" not in z.read(k) and A.encode() not in z.read(k) for k in z.namelist())
    assert "private" not in capsys.readouterr().out
    with pytest.raises(eval_loop.Blocked, match="model_analysis"):
        eval_loop.collect(A, plan=PLAN)


def test_desktop_wait_for_review_after_grading(job, monkeypatch, capsys):
    job.update(status="running", finished_at=None)
    job["diagnosis"].update(status="waiting")
    stages = iter(["waiting", "running", "ready"])

    def advance(seconds):
        assert seconds == 30
        job.update(status="done", finished_at=1)
        job["diagnosis"].update(status=next(stages))

    monkeypatch.setattr(eval_loop.time, "sleep", advance)
    result = eval_loop.collect(A, plan=PLAN, wait=3600)
    assert result["state"] == "READY"
    assert [json.loads(s)["phase"] for s in capsys.readouterr().out.splitlines()] == [
        "running", "analysis_waiting", "analysis_running"]


def test_poll_handles_lost_response_without_relaunch_and_logs_only_counters(job, monkeypatch, capsys):
    job["arms"] = [{"index": 1, "rounds": [{"live": {
        "tool_calls": 9, "model_calls": "private", "log_bytes": 23456, "extra": "private"}}]}]
    poll = Mock(side_effect=[eval_loop.PendingRequest(), TimeoutError(), json.dumps({**job, "finished_at": None}),
                             json.dumps(job)])
    monkeypatch.setattr(eval_loop, "_get", poll)
    monkeypatch.setattr(eval_loop.time, "sleep", lambda _: None)
    assert eval_loop._poll(A, PLAN, 3600)["id"] == A
    assert all(call.args == ("/api/jobs/" + A,) for call in poll.call_args_list)
    output = capsys.readouterr().out
    assert "private" not in output and "reconnecting" in output and "awaiting_submission" in output
    assert json.loads(output.splitlines()[-1])["live"] == {"opencode": {"tool_calls": 9, "log_bytes": 23456}}
    monkeypatch.setattr(eval_loop, "_get", Mock(side_effect=ConnectionError()))
    with pytest.raises(eval_loop.Blocked, match="resume_same_id"):
        eval_loop._poll(A, PLAN, 3600)
    assert eval_loop._get.call_count == 4


@pytest.mark.parametrize("seconds,tokens,state", [(85, 90, "TARGET_MET"), (86, 90, "TARGET_MISSED"),
                                                (70, 101, "TARGET_MISSED")])
def test_compare_same_ases_role_and_settings(job, seconds, tokens, state):
    rows = job["diagnosis"]["performance"]["panels"][0]["rows"]
    rows[0].update(program_s=100, uncached=100)
    eval_loop.collect(A, plan=PLAN)
    job["id"] = B
    rows.reverse()
    rows[1].update(program_s=seconds, uncached=tokens)
    result = eval_loop.collect(B, plan=PLAN, baseline=A)
    assert result["state"] == state
    assert 0 < result["text_bytes"] <= 2048
    assert result["program_ratio"] == seconds / 100 and result["uncached_ratio"] == tokens / 100


def test_refuse_wrong_job_or_plan_and_stale_zip(job, monkeypatch, tmp_path):
    for key, plan, baseline in ((A, None, None), ("../" + A, PLAN, None), (B, PLAN, None), (A, PLAN, A),
                                (A, "b" * 64, None)):
        with pytest.raises(eval_loop.Blocked):
            eval_loop.collect(key, plan=plan, baseline=baseline)
    eval_loop.collect(A, plan=PLAN)
    job["id"] = B
    job["experiment"]["digest"] = "c" * 64
    with pytest.raises(eval_loop.Blocked, match="plan_changed"):
        eval_loop.collect(B, plan="c" * 64, baseline=A)
    job["experiment"]["digest"] = PLAN
    (tmp_path / "runs" / A / eval_loop.ZIP).write_bytes(b"replaced")
    with pytest.raises(eval_loop.Blocked, match="plan_changed"):
        eval_loop.collect(B, plan=PLAN, baseline=A)
    original = eval_loop._get
    monkeypatch.setattr(eval_loop, "_get", lambda p: b"raw" if p.endswith(".zip") else original(p))
    with pytest.raises(eval_loop.Blocked, match="archive_mismatch"):
        eval_loop.collect(B, probe=True)
    assert not (tmp_path / "probe").exists()


@pytest.mark.parametrize("override", [dict(verified=False), dict(failed=True), dict(simulated=True),
                                     dict(exit=1), dict(grades_conflict=True), dict(verdict_conflict=True),
                                     dict(unmetered=1), dict(rejected=1), dict(passed=False),
                                     dict(scores={}), dict(uncached=None), dict(exhausted=True)])
def test_incomplete_evidence_does_not_qualify(job, override):
    job["diagnosis"]["performance"]["panels"][0]["rows"][0].update(override)
    with pytest.raises(eval_loop.Blocked):
        eval_loop.collect(A, plan=PLAN)


def test_block_formal_and_unfinished_jobs(job, monkeypatch, capsys):
    for state in ("failed", "skipped"):
        job["diagnosis"]["status"] = state
        with pytest.raises(eval_loop.Blocked, match="completed_diagnosis"):
            eval_loop.collect(A, probe=True)
    job.update(finished_at=None)
    with pytest.raises(eval_loop.Blocked, match="resume_same_id"):
        eval_loop.collect(A, probe=True)
    job["experiment"]["formal"] = True
    monkeypatch.setattr(sys, "argv", ["eval_loop", A, "--probe"])
    assert eval_loop.main() == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "BLOCKED"


def test_http_is_get_only_and_does_not_follow_redirect(monkeypatch):
    conn = Mock()
    connection = Mock(return_value=conn)
    monkeypatch.setattr(eval_loop, "HTTPConnection", connection)
    conn.getresponse.return_value.status = 302
    with pytest.raises(eval_loop.Blocked, match="302"):
        eval_loop._get("/api/jobs/" + A)
    connection.assert_called_once_with("127.0.0.1", 8765, timeout=15)
    conn.request.assert_called_once_with("GET", "/api/jobs/" + A)
    conn.close.assert_called_once()
