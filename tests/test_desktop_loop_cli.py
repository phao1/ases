"""The DSH journal is local, replayable, and admits only one writer per revision."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scripts import desktop_loop as loop

V1 = ["--cycle", "quality-v1"]
V2 = ["--cycle", "quality-v2"]
JOURNAL = Path("runs/desktop-loop/v2/quality-v1/journal.json")


@pytest.fixture(autouse=True)
def fake_policy(tmp_path, monkeypatch):
    def step(state, event):
        if event["event"] == "bad":
            raise ValueError("policy_rejected")
        count = state["count"] if state else 0
        return {"count": count + event.get("add", 0), "revision": event["at"] + 1}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(loop, "ROOT", tmp_path / "runs/desktop-loop/v2")
    monkeypatch.setattr(loop, "advance", step)
    monkeypatch.setattr(loop, "summary", lambda state: state or {"revision": 0})


def record(at=0, kind="adopt", cycle=V1):
    path = Path("event.json")
    path.write_text(json.dumps({"event": kind, "at": at, "add": 3}), encoding="utf-8-sig")
    return [*cycle, "record", str(path)]


def run(capsys, args, expected=0):
    assert loop.main(args) == expected
    out, err = capsys.readouterr()
    assert not err and len(out.splitlines()) == 1
    return json.loads(out)


def test_status_replays_bom_events_without_writing(capsys):
    assert run(capsys, [*V1, "status"]) == {"revision": 0, "recorded": False}
    assert not loop.ROOT.exists()
    assert run(capsys, record()) == {"revision": 1, "count": 3, "recorded": True}
    assert run(capsys, record(1, "review"))["revision"] == 2
    before = JOURNAL.read_bytes()
    assert run(capsys, [*V1, "status"]) == {"revision": 2, "count": 6, "recorded": False}
    for at, kind, reason in [(1, "review", "stale_revision"), (2, "bad", "policy_rejected"),
                             (2, "adopt", "invalid_cycle_start")]:
        assert run(capsys, record(at, kind), 2) == {"error": reason, "recorded": False}
    assert JOURNAL.read_bytes() == before
    assert run(capsys, record(kind="start", cycle=V2))["revision"] == 1


@pytest.mark.parametrize("args", [
    [], ["--cycle", "../quality-v1", "status"], ["--cycle", "quality-v01", "status"],
    [*V1, "record", "private.json"], [*V1, "status", "private"],
])
def test_bad_arguments_are_not_echoed(capsys, args):
    result = run(capsys, args, 2)
    assert result["recorded"] is False and "private" not in str(result)
    assert not loop.ROOT.exists()


def test_strict_event_and_migration(capsys):
    for kind, cycle in [("start", V1), ("adopt", V2)]:
        assert run(capsys, record(kind=kind, cycle=cycle), 2)["error"] == "invalid_cycle_start"
    for text in ['{"at":0,"at":0,"event":"adopt"}', '{"at":false,"event":"adopt"}', '[]', '{', '{"at":NaN}']:
        Path("event.json").write_text(text, encoding="utf-8")
        assert run(capsys, [*V1, "record", "event.json"], 2)["error"] == "invalid_event"
    assert not JOURNAL.exists()


@pytest.mark.parametrize("damage", [
    None, {"cycle": "quality-v2"}, {"version": 1}, {"version": 2.0}, {"unexpected": True},
    {"events": []}, {"events": [{"event": "adopt", "at": 3}]}, {"events": [None]},
])
def test_corrupted_journal_cannot_be_reinitialized(capsys, damage):
    run(capsys, record())
    data = json.loads(JOURNAL.read_bytes())
    corrupted = json.dumps({**data, **damage}) if damage else '{"private":'
    JOURNAL.write_text(corrupted, encoding="utf-8")
    for args in [[*V1, "status"], record()]:
        assert run(capsys, args, 2) == {"error": "invalid_journal", "recorded": False}
    assert JOURNAL.read_text(encoding="utf-8") == corrupted


def test_failed_write_keeps_last_revision(monkeypatch, capsys):
    run(capsys, record())

    def fail(*args, **kwargs):
        raise OSError("private path")

    monkeypatch.setattr(loop.platform, "atomic_write_text", fail)
    assert run(capsys, record(1, "review"), 2) == {"error": "storage_error", "recorded": False}
    assert run(capsys, [*V1, "status"])["revision"] == 1


def test_concurrent_requests_cannot_both_record():
    args = record()

    def attempt():
        try:
            return loop._run(args)["recorded"]
        except loop._Error as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt) for _ in range(2)]
        assert {f.result() for f in results} == {True, "stale_revision"}
    assert len(json.loads(JOURNAL.read_bytes())["events"]) == 1
