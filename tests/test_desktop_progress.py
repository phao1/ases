"""Offline checks for parallel reads of independent Portal job snapshots."""

import json
from threading import Barrier

import pytest

from scripts import desktop_progress as monitor

A, B = "1" * 32, "2" * 32
D = "d" * 64


def _job(job_id):
    return {
        "id": job_id, "status": "running", "finished_at": None, "can_download_logs": True, "can_sync": True,
        "experiment": {"digest": D, "formal": False, "batch": True, "repeats": [1, 2],
                       "tasks": ["PRIVATE", "PRIVATE"]},
        "progress": {"current": 1, "done": 1, "total": 8},
        "arms": [{"index": index, "rounds": [
            {"rep": rep, "evaluation_id": 100 + index * 4 + rep, "task": "PRIVATE",
             "state": "submitted", "phase": "active", "status": "running", "progress_at": 123.5,
             "attempts": [{"worker_host": "PRIVATE"}], "events": ["PRIVATE"],
             "live": {"change": "model_calls", "model_calls": 7, "tool_calls": 0, "checked_at": 124}}
            for rep in range(1, 5)]} for index in range(2)],
    }


@pytest.fixture
def portal(monkeypatch):
    replies, calls, closed = {}, [], []

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8765) and 0 < timeout <= 15

        def request(self, method, path):
            self.job = path.removeprefix("/api/jobs/")
            assert method == "GET" and path == "/api/jobs/" + self.job
            calls.append(self.job)

        def getresponse(self):
            reply = replies[self.job]
            if callable(reply):
                reply = reply()
            self.status = reply if type(reply) is int else 200
            self.data = reply
            return self

        def read(self, size):
            assert self.status == 200 and size == monitor._LIMIT + 1
            raw = self.data if isinstance(self.data, bytes) else json.dumps(self.data).encode()
            return raw[:size]

        def close(self):
            closed.append(self.job)

    monkeypatch.setattr(monitor, "HTTPConnection", Connection)
    return replies, calls, closed


def test_one_parallel_read_per_job_preserves_ids_and_all_rounds(portal):
    replies, calls, closed = portal
    barrier = Barrier(2, timeout=5)

    def read(job_id):
        barrier.wait()
        value = _job(job_id)
        if job_id == B:
            value.update(status="partial", finished_at=333, diagnosis={"status": "ready"})
            value["progress"]["done"] = 8
        return value

    replies.update({A: lambda: read(A), B: lambda: read(B)})
    results = monitor.snapshot([B, A, A])
    assert sorted(calls) == sorted(closed) == [A, B]
    assert list(results) == [B, A]
    assert results[A]["plan"] == results[B]["plan"] == D
    assert not results[A]["finished"] and results[A]["done"] == 1
    assert results[B]["finished"] and results[B]["analysis"] == "ready" and results[B]["status"] == "partial"
    assert len(results[A]["cells"]) == results[A]["total"] == 8
    cell = results[A]["cells"][-1]
    assert (cell["arm"], cell["task"], cell["rep"], cell["evaluation_id"]) == (1, 2, 2, 108)
    assert cell["change"] == "model_calls" and cell["progress_at"] == 123.5
    assert cell["model_calls"] == 7 and cell["tool_calls"] == 0 and cell["log_bytes"] is None
    assert "PRIVATE" not in json.dumps(results)


def test_non_batch_and_untrusted_fields(portal):
    job = _job(A)
    job["experiment"].update(batch=False, tasks=["PRIVATE"], repeats=[1])
    job.pop("progress")
    for arm in job["arms"]:
        arm["rounds"] = arm["rounds"][:1]
        row = arm["rounds"][0]
        row.update(status="PRIVATE", phase="PRIVATE", state="PRIVATE", evaluation_id=True)
        row["live"].update(change="PRIVATE", tool_calls="PRIVATE", tokens_total=-1)
    portal[0][A] = job
    view = monitor.snapshot([A])[A]
    assert view["total"] is None and view["done"] is None
    assert len(view["cells"]) == 2 and view["cells"][0]["task"] == 1
    assert view["cells"][1]["evaluation_id"] is None and view["cells"][1]["tokens_total"] is None
    assert "PRIVATE" not in json.dumps(view)


@pytest.mark.parametrize("bad", ["A" * 32, "../" + A, A + "\n", "x", 1, None])
def test_validate_all_before_opening_any_connection(portal, bad):
    with pytest.raises(ValueError, match="invalid_job"):
        monitor.snapshot([A, bad])
    assert not portal[1]


def test_errors_and_redirects_remain_local_to_one_job(portal, monkeypatch):
    replies, calls, closed = portal
    monkeypatch.setattr(monitor, "_LIMIT", 8192)

    def timeout():
        raise TimeoutError("PRIVATE")

    restricted = _job(A)
    restricted["experiment"]["formal"] = True
    for reply, error in [(timeout, "portal_unavailable"), (404, "job_not_visible"), (302, "portal_http_error"),
                         (b"PRIVATE", "invalid_snapshot"), (b"x" * 8193, "oversize_response"),
                         (restricted, "unsupported_job"), (_job(B), "job_mismatch")]:
        replies.update({A: reply, B: _job(B)})
        result = monitor.snapshot([A, B])
        assert result[A] == {"error": error} and result[B]["status"] == "running"
        assert "PRIVATE" not in json.dumps(result)
    assert sorted(calls) == sorted(closed) == [A] * 7 + [B] * 7
