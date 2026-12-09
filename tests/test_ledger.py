import errno
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from ases import platform
from ases.ledger import Ledger


def test_record_filter_summary_and_total_cost(tmp_path):
    ledger = Ledger(tmp_path / "runs" / "ledger.jsonl")
    assert ledger.entries() == []
    assert ledger.total_cost() == 0.0
    assert ledger.summary("missing") == {
        "n_calls": 0,
        "rejected": 0,
        "max_prompt_tokens": 0,
        "max_delivered_tokens": 0,
        "unmetered": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cache_hit": 0,
        "cache_miss": 0,
        "cost_usd": 0,
        "secs": 0,
    }

    first = dict(run_id="run-a", prompt_tokens=5, completion_tokens=2,
                 cache_hit=3, cache_miss=2, cost_usd=0.1, secs=0.5)
    second = dict(run_id="run-a", rejected=True, prompt_tokens=11, completion_tokens=4,
                  cache_hit=2, cache_miss=9, cost_usd=0.2, secs=0.25)
    other = dict(run_id="run-b", cost_usd=0.3, prompt_tokens=100)
    for entry in (first, second, other):
        ledger.record(entry)

    assert ledger.entries() == [first, second, other]
    assert ledger.entries("run-a") == [first, second]
    assert ledger.summary("run-a") == {
        "n_calls": 2,
        "rejected": 1,
        "max_prompt_tokens": 11,
        "max_delivered_tokens": 7,
        "unmetered": 0,
        "prompt_tokens": 16,
        "completion_tokens": 6,
        "cache_hit": 5,
        "cache_miss": 11,
        "cost_usd": pytest.approx(0.3),
        "secs": 0.75,
    }
    assert ledger.total_cost() == pytest.approx(0.6)
    sub = dict(run_id="run-a.w1", cost_usd=0.05)
    ledger.record(sub)
    assert ledger.entries("run-a") == [first, second]
    assert ledger.entries("run-a", family=True) == [first, second, sub]
    assert ledger.summary("run-a", family=True)["cost_usd"] == pytest.approx(0.35)
    assert ledger.entries("run", family=True) == []


def test_concurrent_appends_from_threads(tmp_path):
    path = tmp_path / "ledger.jsonl"
    payload = "测" * 8192

    def append_calls(worker: int) -> None:
        ledger = Ledger(path)
        for call in range(10):
            ledger.record({"run_id": str(worker), "call": call, "payload": payload})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append_calls, range(8)))

    entries = Ledger(path).entries()
    assert len(entries) == 80
    assert {(entry["run_id"], entry["call"]) for entry in entries} == {
        (str(worker), call) for worker in range(8) for call in range(10)
    }
    assert all(entry["payload"] == payload for entry in entries)


def test_windows_ledger_uses_shared_sidecar_for_read_and_write(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    calls = []

    def locking(fd, mode, length):
        assert mode == 2 and length == 1 and os.lseek(fd, 0, os.SEEK_CUR) == 0
        calls.append(os.fstat(fd).st_ino)

    monkeypatch.setattr(platform, "WINDOWS", True)
    backend = SimpleNamespace(LK_NBLCK=2, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", backend)
    ledger = Ledger(path)
    entry = {"run_id": "new", "prompt_tokens": 17}
    ledger.record(entry)

    assert ledger.entries() == [entry]
    sidecar = tmp_path / "ledger.jsonl.lock"
    assert sidecar.stat().st_size == 0
    assert calls == [sidecar.stat().st_ino] * 2

    def busy(fd, mode, length):
        raise OSError(errno.EACCES, "simulated lock contention")

    monkeypatch.setattr(backend, "locking", busy)
    with sidecar.open("a+b") as guard, pytest.raises(BlockingIOError):
        platform.lock_file(guard, blocking=False)


def test_resumed_attempt_ignores_earlier_entries(tmp_path):
    from ases.ledger import Ledger
    ledger = Ledger(tmp_path / "ledger.jsonl")
    ledger.record({"ts": 100.0, "run_id": "B-t-r0", "status": 402, "cost_usd": 0.0})
    ledger.record({"ts": 100.5, "run_id": "B-t-r0.w1", "status": 200, "cost_usd": 0.5})
    ledger.set_attempt_start("B-t-r0", 200.0)
    ledger.record({"ts": 201.0, "run_id": "B-t-r0", "status": 200, "cost_usd": 0.1})
    since = ledger.attempt_start("B-t-r0")
    assert since == 200.0 and ledger.attempt_start("other") == 0.0
    assert [e["status"] for e in ledger.entries("B-t-r0", family=True, since=since)] == [200]
    summary = ledger.summary("B-t-r0", family=True, since=since)
    assert summary["n_calls"] == 1 and abs(summary["cost_usd"] - 0.1) < 1e-9
    assert ledger.summary("B-t-r0", family=True)["n_calls"] == 3  # unfiltered view unchanged
