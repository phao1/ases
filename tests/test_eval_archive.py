import json
from io import BytesIO
from unittest.mock import Mock
from zipfile import ZipFile

from ases import eval_archive
from ases.eval_platform import EvalPlatformError


def test_paired_archive_keeps_partial_files_and_continues_with_other_groups():
    calls = []

    def stream(eid, record, *, aid, item):
        calls.append((eid, record, aid, item))
        if record == "attempts":
            yield b'{"items":[{"id":1,"historical":true},{"id":2}]}'
        elif record == "artifacts" and item is None:
            yield json.dumps([{"id": 3, "name": "../../bad", "kind": "agent_log"},
                              {"id": 4, "kind": "patch", "historical": True},
                              {"id": 5, "kind": "binary"}, {"id": 6, "name": ".env"}]).encode()
        elif record == "artifacts":
            yield b"\xff\x00\n"
            if eid == 111:
                raise EvalPlatformError("interrupted")
            yield b"end"
        elif record == "model-io" and item is None:
            yield b'["../../bad", ".env.local", "turns.json", "turns.json"]'
        elif record == "tests" and eid == 111:
            raise EvalPlatformError("not found", http_status=404)
        else:
            yield b"[]"

    client, tasks = Mock(), Mock()
    client.archive_chunks.side_effect = stream
    tasks.get.side_effect = lambda ident: {
        "id": ident, "experiment_arm": {"opencode": "scout" if ident == "a" else "native"},
        "rounds": [{"rep": 1, "evaluation_id": 111 if ident == "a" else 222}]}
    tasks.round_connection.side_effect = lambda ident, rep: (client, 111 if ident == "a" else 222)
    target = BytesIO()
    eval_archive.write_archive(target, tasks, {"id": "pair", "arms": [{"id": "a"}, {"id": "b"}]})
    with ZipFile(target) as archive:
        assert archive.testzip() is None
        manifest = json.loads(archive.read("manifest.json"))
        assert "大文件" in archive.read("DSH-ANALYSIS.md").decode()
        assert "反证" in archive.read("DSH-RETURN.md").decode()
        assert "DSH-EVIDENCE.txt" not in archive.namelist()
        first, second = [row["attempts"][0]["path"] for row in manifest["runs"]]
        assert all(row["attempts"][0]["trace"] == [] for row in manifest["runs"])
        assert first == "group-01-ases/round-1-run-111/attempt-2/"
        assert second == "group-02-opencode/round-1-run-222/attempt-2/"
        assert archive.read(first + "001-agent_log.log") == b"\xff\x00\n"
        assert archive.read(second + "001-agent_log.log") == b"\xff\x00\nend"
        assert first + "tests.json" not in archive.namelist()
        assert archive.read(second + "tests.json") == b"[]"
        assert {i["reason"] for i in manifest["issues"]} == {"partial", "unavailable", "invalid_or_duplicate_filename"}
        assert any(i["http_status"] == 404 for i in manifest["issues"])
        assert not any(".." in p for p in archive.namelist())
    assert [item for _, _, _, item in calls if item is not None] == [3, "turns.json"] * 2


def test_archive_without_platform_still_contains_local_evidence():
    tasks = Mock()
    tasks.round_connection.side_effect = EvalPlatformError("disconnected")
    job = {"id": "a", "rounds": [{"rep": 1, "evaluation_id": 123}, {"rep": 2, "evaluation_id": None}]}
    target = BytesIO()
    eval_archive.write_archive(target, tasks, job)
    with ZipFile(target) as archive:
        assert json.loads(archive.read("report.json")) == job
        manifest = json.loads(archive.read("manifest.json"))
        assert [i["reason"] for i in manifest["issues"]] == ["platform_unavailable", "not_submitted"]
        assert not manifest["files"]


def test_raw_logs_not_offered_for_formal_experiments_or_holdout():
    job = {"spec": {"eval_set": "perf-acceptance"}}
    assert eval_archive.allowed(job)
    assert not eval_archive.allowed({**job, "formal": True})
    assert not eval_archive.allowed({**job, "experiment": {"formal": True}})
    assert not eval_archive.allowed({"spec": {"eval_set": "swe-bench-verified"}})


def test_attempt_archives_trace_artifacts_with_suffixes():
    def stream(eid, record, *, aid, item):
        if record == "attempts":
            yield b'{"items":[{"id":10}]}'
        elif record == "artifacts" and item is None:
            yield json.dumps([
                {"id": 1, "name": "agent.log", "kind": "agent_log"},
                {"id": 2, "name": "C1-run.jsonl", "kind": "trace"},
                {"id": 3, "name": "C1-run.spans.json", "kind": "trace"},
            ]).encode()
        elif record == "artifacts":
            yield {2: b"{}\n", 3: b'{"steps":[]}'}.get(item, b"log")
        else:
            yield b"[]"

    client, tasks = Mock(), Mock()
    client.archive_chunks.side_effect = stream
    tasks.get.side_effect = lambda ident: {
        "id": ident, "experiment_arm": {}, "rounds": [{"rep": 1, "evaluation_id": 500}]}
    tasks.round_connection.side_effect = lambda ident, rep: (client, 500)
    target = BytesIO()
    eval_archive.write_archive(target, tasks, {"id": "job", "arms": [{"id": "a"}]})
    with ZipFile(target) as archive:
        assert archive.testzip() is None
        first = json.loads(archive.read("manifest.json"))["runs"][0]["attempts"][0]["path"]
        assert archive.read(first + "001-agent_log.log") == b"log"
        # Trace artifacts go to a dedicated top-level ``trace/`` tree mirroring the attempt path.
        assert archive.read("trace/" + first + "002-trace.jsonl") == b"{}\n"
        assert archive.read("trace/" + first + "003-trace.spans.json") == b'{"steps":[]}'
        assert first + "002-trace.jsonl" not in archive.namelist()
        assert not any("artifact.txt" in name for name in archive.namelist())


def test_raw_zip_trace_index_is_per_attempt_and_keeps_unavailable_rows():
    stem = "C-eval-" + "a" * 32 + "-r0"

    def stream(eid, record, *, aid, item):
        if record == "attempts":
            yield b'[{"id":1},{"id":2}]'
        elif record == "artifacts" and item is None:
            yield json.dumps([
                {"id": 1, "kind": "agent_log", "name": "trace.jsonl"},
                {"id": 2, "filename": "traces/" + stem + ".jsonl"},
                {"id": 3, "kind": "trace", "name": "older.jsonl", "historical": True},
                {"id": 4, "kind": "binary", "name": "trace.spans.json"},
            ]).encode()
        elif record == "model-io" and item is None:
            yield json.dumps([stem + ".spans.json", "turns.json", "events.jsonl"]).encode()
        elif record == "model-io" and item.endswith(".spans.json") and aid == "2":
            raise EvalPlatformError("unavailable", http_status=404)
        elif item is not None:
            assert item not in (3, 4)
            yield f"{eid}-{aid}-{item}".encode()
        else:
            yield b"[]"

    client, tasks = Mock(), Mock()
    client.archive_chunks.side_effect = stream
    tasks.get.side_effect = lambda name: dict(id=name, rounds=[
        dict(rep=i, evaluation_id=int(name) * 10 + i) for i in (1, 2)])
    tasks.round_connection.side_effect = lambda name, rep: (client, int(name) * 10 + rep)
    target = BytesIO()
    eval_archive.write_archive(target, tasks, {"id": "pair", "arms": [{"id": "1"}, {"id": "2"}]})
    with ZipFile(target) as archive:
        assert archive.testzip() is None
        paths = archive.namelist()
        assert len(paths) == len(set(paths))
        manifest = json.loads(archive.read("manifest.json"))
        assert len(manifest["runs"]) == 4 and len(manifest["issues"]) == 4
        for run in manifest["runs"]:
            assert len(run["attempts"]) == 2
            for attempt in run["attempts"]:
                folder, aid = attempt["path"], attempt["attempt_id"]
                prefix = f'{run["evaluation_id"]}-{aid}-'.encode()
                assert archive.read(folder + "001-agent_log.log") == prefix + b"1"
                assert archive.read(folder + "model-io/003.jsonl") == prefix + b"events.jsonl"
                events, spans = attempt["trace"]
                assert events["path"] == f"trace/{folder}002-trace.jsonl"
                assert archive.read(events["path"]) == prefix + b"2"
                assert spans["path"] == f"trace/{folder}004-trace.spans.json"
                if aid == "2":
                    assert spans["status"] == "unavailable" and spans["path"] not in paths
                else:
                    assert spans["status"] == "ok"
                    assert archive.read(spans["path"]) == prefix + (stem + ".spans.json").encode()
