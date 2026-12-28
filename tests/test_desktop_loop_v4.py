"""Offline v3 → v4 replay, receipt identity and restart tests."""

from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from scripts import desktop_loop_v4 as cli
from scripts.desktop_route import PREDECESSOR


D, R3, R4, BASE = "d" * 64, "3" * 40, "4" * 40, "b" * 40
N, A, B = "0" * 32, "1" * 32, "2" * 32


def rows():
    return [dict(id=f"T{i}", f2p=[1, 4], p2p=[4, 4], passed=False, verified=True,
                 timeout=False, paired=True, chain=False) for i in range(1, 6)]


@pytest.fixture
def handoff(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    path = tmp_path / "v3/journal.json"
    path.parent.mkdir()
    launch = dict(plan=D, head=PREDECESSOR, loaded=PREDECESSOR, tested=True, exclusive=True)
    current = dict(plan=D, head=PREDECESSOR)
    events = [
        dict(event="start", rules=R3, head=R3, base=BASE, parallel=2, commits=1, batches=2,
             plans=[dict(plan=D, reference=rows())] * 2, authorized=True, idle=True),
        dict(event="develop", nonce=N, parent=R3, technique="T8", target="completion"),
        dict(event="code", remote=PREDECESSOR, parents=[R3], scope_verified=True,
             receipt=dict(nonce=N, base=R3, state="READY_FOR_RETEST", commit=PREDECESSOR)),
        dict(event="launch", slot=1, job=A, **launch), dict(event="launch", slot=2, job=B, **launch),
        dict(event="received", job=A, **current), dict(event="received", job=B, **current),
        dict(event="report", job=B, rows=rows(), evidence=False, comparable=True, audited=True, **current),
        dict(event="report", job=A, rows=rows(), evidence=False, comparable=True, audited=True, **current),
    ]

    def stage(size=None):
        path.write_text(json.dumps(dict(version=3, events=[dict(e, at=i) for i, e in enumerate(events[:size])])))
        return path

    return stage


def record(event):
    path = cli.ROOT / "input.json"
    path.write_text(json.dumps(event), encoding="utf-8-sig")
    return cli._run(["record", str(path)])


def start():
    draft = cli._run(["draft", R4])["draft"]
    assert draft["authorized"] is draft["idle"] is False
    return dict(draft, authorized=True, idle=True)


def test_old_slots_can_be_watched_but_cannot_be_adopted_early(handoff, monkeypatch):
    with pytest.raises(cli._Error, match="missing_v3"):
        cli._run(["draft", R4])
    path = handoff(6)
    before = path.read_bytes()
    monkeypatch.setattr(cli.v3, "snapshot", lambda jobs: {job: {"plan": D if job == A else "f"*64} for job in jobs})
    view = cli._run(["watch"])
    assert not view["recorded"] and view["phase"] == "EMPTY"
    assert view["v3"]["phase"] == "TRACK" and view["v3"]["active"] == [A, B]
    assert view["snapshots"] == {A: {"plan": D}, B: {"error": "plan_mismatch"}}
    with pytest.raises(cli._Error, match="v3_in_progress"):
        cli._run(["draft", R4])
    with pytest.raises(cli._Error, match="v3_in_progress"):
        record(dict(event="start", at=0))
    assert path.read_bytes() == before and not (cli.ROOT / "v4/journal.json").exists()


def test_restart_preserves_old_identifiers_and_new_slots(handoff, monkeypatch):
    path = handoff()
    before = path.read_bytes()
    initial = record(start())
    assert initial["recorded"] and initial["base"] == BASE and initial["head"] == R4
    assert initial["v3"]["phase"] == "FINALIZE" and initial["v3"]["head"] == PREDECESSOR
    assert initial["next_technique"] == "T3" and initial["remaining"]["attempts"] == 60
    dev = dict(event="develop", at=1, parent=R4, technique="T3", target="completion")
    for old in (A, N):
        with pytest.raises(cli._Error, match="duplicate_nonce"):
            record(dict(dev, nonce=old))
    nonce, candidate, job = "7" * 32, "5" * 40, "9" * 32
    record(dict(dev, nonce=nonce))
    ack = dict(nonce=nonce, base=R4, commit=candidate, state="READY_FOR_RETEST")
    record(dict(event="code", at=2, remote=candidate, parents=[R4], receipt=ack, scope_verified=True))
    launch = dict(event="launch", at=3, slot=1, plan=D, head=candidate, loaded=candidate, tested=True, exclusive=True)
    with pytest.raises(cli._Error, match="duplicate_job"):
        record(dict(launch, job=B))
    active = record(dict(launch, job=job))
    assert active["active"] == [job] and active["remaining"]["attempts"] == 50
    assert cli._run(["status"]) == {**active, "recorded": False}
    monkeypatch.setattr(cli.v3, "snapshot", lambda jobs: {key: {"plan": D} for key in jobs})
    assert cli._run(["watch"])["snapshots"] == {job: {"plan": D}}
    assert path.read_bytes() == before
    with pytest.raises(cli._Error, match="cycle_exists"):
        cli._run(["draft", R4])


def test_history_identity_includes_jobs_even_with_same_revision_and_head(handoff):
    old = handoff()
    record(start())
    journal = cli.ROOT / "v4/journal.json"
    saved = journal.read_bytes()
    old.write_text(old.read_text().replace(A, "c" * 32))
    with pytest.raises(cli._Error, match="history_changed"):
        record(dict(event="develop", at=1, nonce="7"*32, parent=R4, technique="T3", target="completion"))
    assert saved == journal.read_bytes()


def test_handoff_prompt_is_read_only_and_uses_pending_state(handoff, monkeypatch):
    handoff()
    record(start())
    with pytest.raises(cli._Error, match="prompt_unavailable"):
        cli._run(["prompt"])
    nonce = "9"*32
    state = record(dict(event="develop", at=1, nonce=nonce, parent=R4, technique="T3", target="completion"))
    monkeypatch.setattr(cli, "render", lambda s: s["phase"] + " " + s["nonce"])
    assert cli._run(["prompt"]) == {"recorded": False, "prompt": "WAIT_CODE " + nonce}
    assert cli._run(["status"]) == {**state, "recorded": False}


def test_v2_inflight_and_consumed_ids_are_protected(handoff, monkeypatch):
    handoff()
    old = {"phase": "TRACK", "jobs": ["e"*32], "nonces": ["f"*32]}
    monkeypatch.setattr(cli.v2, "_replay", lambda *_: (dict(old), old))
    with pytest.raises(cli._Error, match="v2_in_progress"):
        cli._run(["draft", R4])
    old["phase"] = "FINALIZE"
    record(start())
    for nonce in old["jobs"] + old["nonces"]:
        with pytest.raises(cli._Error, match="legacy_id_reused"):
            record(dict(event="develop", at=1, nonce=nonce, parent=R4, technique="T3", target="completion"))
    assert cli._run(["status"])["revision"] == 1


def test_one_writer_corruption_does_not_reset_credit(handoff, capsys):
    handoff()
    path = cli.ROOT / "request.json"
    path.write_text(json.dumps(start()))

    def contend():
        try:
            return cli._run(["record", str(path)])["recorded"]
        except cli._Error as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert set(workers.map(lambda _: contend(), range(2))) == {True, "cycle_exists"}
    journal = cli.ROOT / "v4/journal.json"
    log = json.loads(journal.read_text())
    assert len(log["events"]) == 1
    log["events"][0]["idle"] = False
    journal.write_text(json.dumps(log))
    before = journal.read_bytes()
    assert cli.main(["record", str(path)]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_journal", "recorded": False}
    assert journal.read_bytes() == before
