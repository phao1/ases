"""Exercise the local v2/v3 handover with real journals and no network calls."""

from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from scripts import desktop_loop_v3 as cli

R, C, D = "a" * 40, "c" * 40, "d" * 64
OLD, A, B = "0" * 32, "1" * 32, "2" * 32


def rows():
    return [dict(id=f"T{i}", passed=False, verified=True, timeout=False, paired=True,
                 chain=False, f2p=[1, 5], p2p=[5, 5]) for i in range(1, 6)]


@pytest.fixture
def legacy(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    path = tmp_path / "v2/quality-v1/journal.json"
    path.parent.mkdir(parents=True)
    base = "67bd6d1faf9a90d2c1e3b38c02e6cf5a832a311d"
    regressed = rows()
    regressed[1]["p2p"][0] = 4
    events = [
        dict(event="adopt", previous="fa0f853aa870168cf0742493fa665352368eb3e8", rules=R, base=base,
             plan=D, jobs=["a"*32, "b"*32], history_verified=True, reference=rows(), rows=regressed),
        dict(event="ask", parent=R, nonce="d"*32),
        dict(event="advice", receipt=dict(nonce="d"*32, state="DIAGNOSED", base=R, action="CORRECT", commit=None)),
        dict(event="develop", parent=R, nonce="e"*32, technique="T6", target="T6"),
        dict(event="code", remote=C, parents=[R], scope_verified=True,
             receipt=dict(nonce="e"*32, base=R, commit=C, state="READY_FOR_RETEST")),
        dict(event="launch", job=OLD, head=C, loaded=C, plan=D, tested=True, idle=True),
        dict(event="report", job=OLD, head=C, plan=D, audited=True, comparable=True, evidence=True, rows=rows()),
    ]

    def stage(count):
        path.write_text(json.dumps({"version": 2, "cycle": "quality-v1",
                                    "events": [dict(e, at=i) for i, e in enumerate(events[:count])]}))
        return path

    return stage


def record(event):
    path = cli.ROOT / "input.json"
    path.write_text(json.dumps(event), encoding="utf-8-sig")
    return cli._run(["record", str(path)])


@pytest.mark.parametrize("stage", [4, 5, 6])
def test_legacy_execution_blocks_writes_but_allows_read_only_tracking(legacy, monkeypatch, stage):
    path = legacy(stage)
    before = path.read_bytes()
    monkeypatch.setattr(cli, "snapshot", lambda jobs: {job: {"plan": D} for job in jobs})
    assert cli._run(["status"])["v2"]["head"] == (R if stage == 4 else C)
    assert list(cli._run(["watch"])["snapshots"]) == ([OLD] if stage == 6 else [])
    assert list(cli._run(["watch", OLD, A])["snapshots"]) == [OLD, A]
    with pytest.raises(cli._Error, match="v2_in_progress"):
        record({"event": "start", "at": 0})
    with pytest.raises(cli._Error, match="draft_unavailable"):
        cli._run(["draft", R, "2", "3"])
    assert path.read_bytes() == before and not (cli.ROOT / "v3").exists()


def test_two_jobs_share_one_code_revision_and_survive_restart(legacy, monkeypatch):
    path = legacy(7)
    before = path.read_bytes()
    head, nonce, candidate = "4"*40, "5"*32, "6"*40
    draft = cli._run(["draft", head, "2", "3"])["draft"]
    assert not draft["idle"] and not draft["authorized"] and draft["batches"] == 6
    assert draft["base"] != C and draft["head"] == head
    with pytest.raises(cli._Error, match="cycle_not_authorized"):
        record(draft)
    draft.update(idle=True, authorized=True)
    with pytest.raises(cli._Error, match="base_drift"):
        record(dict(draft, base=C))
    assert record(draft)["remaining"] == {"batches": 6, "attempts": 60, "commits": 3}
    record(dict(event="develop", at=1, parent=head, nonce=nonce, technique="T6", target="T6"))
    ack = dict(nonce=nonce, base=head, commit=candidate, state="READY_FOR_RETEST")
    record(dict(event="code", at=2, remote=candidate, parents=[head], receipt=ack, scope_verified=True))
    launch = dict(event="launch", head=candidate, loaded=candidate, plan=D, tested=True, exclusive=True)
    with pytest.raises(cli._Error, match="legacy_id_reused"):
        record(dict(launch, slot=1, job=OLD, at=3))
    record(dict(launch, slot=1, job=A, at=3))
    state = record(dict(launch, slot=2, job=B, at=4))
    assert state["active"] == [A, B] and state["remaining"]["attempts"] == 40
    monkeypatch.setattr(cli, "snapshot", lambda jobs: {job: {"plan": D if job == A else "0"*64} for job in jobs})
    assert cli._run(["watch"])["snapshots"] == {A: {"plan": D}, B: {"error": "plan_mismatch"}}
    journal = cli.ROOT / "v3/journal.json"
    frozen = journal.read_bytes()
    assert cli._run(["status"]) == {**state, "recorded": False}
    with pytest.raises(cli._Error, match="unexpected_event"):
        record(dict(event="develop", at=5))
    assert frozen == journal.read_bytes() and path.read_bytes() == before


def test_single_writer_and_invalid_journal_never_resets_credit(legacy):
    legacy(7)
    event = cli._run(["draft", "c"*40, "2", "1"])["draft"]
    event.update(idle=True, authorized=True)
    path = cli.ROOT / "start.json"
    path.write_text(json.dumps(event))

    def contender():
        try:
            return cli._run(["record", str(path)])["recorded"]
        except cli._Error as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(contender) for _ in range(2)]
        assert {future.result() for future in pending} == {True, "stale_revision"}
    journal = cli.ROOT / "v3/journal.json"
    journal.write_text('{"version":3,"events":[]}')
    with pytest.raises(cli._Error, match="invalid_journal"):
        record(event)
    assert journal.read_text() == '{"version":3,"events":[]}'
