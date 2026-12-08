import io
import json
import os
import stat
import tarfile
import zipfile
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from ases import __version__, cli, platform, result_archive
from ases.result_archive.privacy import Redactions
from ases.bench.schema import RunResult, Task, read_results, read_tasks, write_jsonl
from ases.result_archive import privacy


@pytest.fixture(autouse=True)
def key_environment(monkeypatch):
    env = {}
    monkeypatch.setattr(privacy, "os", SimpleNamespace(environ=env))
    monkeypatch.setattr(result_archive, "_commit", lambda: "f" * 40)
    monkeypatch.delenv("ASES_RUNS_DIR", raising=False)
    return env


def json_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8", newline="\n")


def read_json(path):
    return json.loads(path.read_bytes())


def add_log(tar, name, payload):
    member = tarfile.TarInfo(name)
    member.size = len(payload)
    member.mtime = 100
    member.uname = "local-archive-user"
    member.pax_headers = {"comment": "local-archive-comment"}
    tar.addfile(member, io.BytesIO(payload))


@pytest.fixture
def experiment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    exp = Path("runs/team/experiment")
    exp.mkdir(parents=True)
    tasks = tmp_path / "source-tasks.txt"
    write_jsonl(tasks, [Task("task-01", "T2", 1, 23_000, "PROPRIETARY_PROMPT", answer=7731,
                             hidden_tests={"audit.py": "PROPRIETARY_TEST"})])
    json_file(exp / "exp.json", {"tasks": str(tasks), "groups": "B,C", "small_window": 12_000, "big_window": 24_000})
    write_jsonl(exp / "results.jsonl", [
        RunResult("task-01", "C", "C-task-01-r0", True, "PROPRIETARY_ANSWER", secs=3.5, cost_usd=.004,
                  n_calls=2, max_prompt_tokens=30,
                  meta={"trace": [{"step": 1, "detail": "PROPRIETARY_TRACE", "value": 31337}],
                        "diff": "PROPRIETARY_DIFF", "window": 12_000,
                        "test": {"exit_code": 0, "output": "PROPRIETARY_TEST_LOG"},
                        "max_delivered_tokens": 40, "unmetered_calls": 0}),
        RunResult("task-01", "B", "B-task-01-r0", False, error="ValueError('PROPRIETARY_ERROR')"),
        RunResult("task-01", "C", "C-task-01-r1", False, error="infra: upstream 502 PROPRIETARY_PROVIDER"),
    ])
    write_jsonl(exp / "ledger.jsonl", [
        {"run_id": "C-task-01-r0", "cost_usd": .004, "prompt_tokens": 30, "completion_tokens": 10, "status": 200},
    ])
    write_jsonl(exp / "events.jsonl", [
        {"type": "activity", "group": "C", "ts": 1.0, "detail": "PROPRIETARY_ACTIVITY"},
    ])
    write_jsonl(exp / "handoffs/C-task-01-r0.jsonl", [
        {"run_id": "C-task-01-r0", "ts": 1.0, "step": 1, "kind": "claim",
         "claims": [{"item": "PROPRIETARY_HANDOFF"}], "addresses": ["proprietary_module.py"]},
    ])
    json_file(exp / "fidelity.json", {
        "runs": {"C-task-01-r0": {"task_id": "task-01", "truth_items": 1, "items": ["PROPRIETARY_TRUTH"],
                                 "funnel": {"s1": 1, "s2": 1, "s3": 1, "s4": 1}}},
    })
    (exp / "report.md").write_text("Original report\nPROPRIETARY_SUMMARY_PROSE\n", encoding="utf-8", newline="\n")
    return exp, tasks


def test_deterministic_archive_and_portable_report(experiment, capsys):
    exp, tasks = experiment
    for folder in ("work", "workdirs", "pristine", "repo-snapshots", "cache", "models", ".env"):
        (exp / folder).mkdir()
        (exp / folder / "results.jsonl").touch()
    for name in ("models.json", "model.gguf", "report.safetensors", "debug.log"):
        (exp / name).touch()
    with tarfile.open(exp / "pi-logs.tgz", "w:gz") as archive:
        add_log(archive, "agent.log", b"log line")

    assert cli.main(["export", "--out", "first.zip"]) == 0
    os.utime(exp / "exp.json", (42, 42))
    assert cli.main(["export", "--out", "second.zip", str(exp / "results.jsonl"), str(exp)]) == 0
    assert Path("first.zip").read_bytes() == Path("second.zip").read_bytes()
    with zipfile.ZipFile("first.zip") as archive:
        manifest = json.loads(archive.read("manifest.json"))
        prefix = "team/experiment/"
        expected = {prefix + name for name in (
            "exp.json", "results.jsonl", "ledger.jsonl", "events.jsonl", "report.md",
            "fidelity.json", "handoffs/C-task-01-r0.jsonl", "tasks.jsonl",
        )}
        assert archive.namelist() == sorted(expected | {"manifest.json"})
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}
        assert manifest["tool"] == {"version": __version__, "commit": "f" * 40}
        assert manifest["experiments"] == {
            prefix.rstrip("/"): {"files": 8, "results": 3, "tasks": 1, "ledger": 1, "events": 1, "handoffs": 1},
        }
        assert set(manifest["files"]) == expected
        for name, info in manifest["files"].items():
            content = archive.read(name)
            assert info == {"size": len(content), "sha256": sha256(content).hexdigest()}

    tasks.unlink()
    assert cli.main(["import", "first.zip"]) == 0
    imported = Path("runs/imported/first/team/experiment")
    assert read_json(imported / "exp.json")["tasks"] == "tasks.jsonl"
    assert (imported / "report.md").read_text(encoding="utf-8").startswith("Original report")
    assert cli.main(["report", "--exp", str(imported)]) == 0
    assert "| C | T2 | 1 | 100.0%" in (imported / "report.md").read_text(encoding="utf-8")
    assert cli.main(["import", "first.zip", "--into", "backup"]) == 0
    before = (Path("backup") / "manifest.json").read_bytes()
    with pytest.raises(SystemExit, match="2"):
        cli.main(["import", "first.zip", "--into", "backup"])
    assert "already exists" in capsys.readouterr().err
    assert (Path("backup") / "manifest.json").read_bytes() == before


def test_export_skips_file_and_directory_links(experiment, tmp_path, symlink):
    exp, _ = experiment
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "exp.json").touch()
    symlink(exp / "report.txt", elsewhere / "exp.json")
    symlink(exp / "report.broken", elsewhere / "missing")
    symlink(Path("runs") / "linked", elsewhere, target_is_directory=True)
    assert cli.main(["export", "--out", "result.zip"]) == 0
    with zipfile.ZipFile("result.zip") as archive:
        assert not any(name.endswith(("report.txt", "report.broken")) or name.startswith("linked/")
                       for name in archive.namelist())


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Requires a POSIX FIFO")
def test_export_skips_fifos(experiment):
    exp, _ = experiment
    os.mkfifo(exp / "report.fifo")
    assert cli.main(["export", "--out", "result.zip"]) == 0
    with zipfile.ZipFile("result.zip") as archive:
        assert not any(name.endswith("report.fifo") for name in archive.namelist())


def test_redacts_secrets_and_machine_identifiers_in_text_json_and_logs(tmp_path, monkeypatch, key_environment, capsys):
    monkeypatch.chdir(tmp_path)
    fake = {
        "sk": "sk-" + "fake-synthetic-credential",
        "bearer": "Bearer\t" + "fabricated/short-value==",
        "token": "A1b2C3d4E5f6G7h8I9j0K1l2M3n4",
        "assignment": "PRIVATE_API_KEY='assignment value'",
        "configured": r'custom "fake" key\value',
        "environment": "short:fixture!",
        "key_field": "structured-value",
        "email": "alice+export@contoso.invalid",
        "linux": "/home/test-account/corp/run",
        "mac": "/Users/test-account/corp",
        "windows": r"C:\Users\test-account\corp",
        "url": "https://machine.private.test:44/work?access=code",
        "hostname": "buildbox.intranet",
        "ip4": "192.168.23.55",
        "ip6": "2001:db8::dead",
        "barehost": "worker-node",
    }
    key_environment.update(ASES_TRANSFER_FIXTURE=fake["configured"], SERVICE_API_KEY=fake["environment"])
    public = ["127.0.0.1", "localhost:8080", "https://github.com/org/project",
              "https://huggingface.co/models", "https://repo.maven.apache.org/maven2", "https://api.deepseek.com/v1"]
    messages = " 中文 ".join(value for name, value in fake.items() if name not in {"key_field", "barehost"})
    exp = Path("runs") / fake["hostname"]
    job_id = "1234567890abcdef" * 2
    job = Path("runs/compare") / job_id
    json_file(exp / "exp.json", {"api_key_env": "ASES_TRANSFER_FIXTURE"})
    json_file(job / "job.json", {"id": job_id, "api_key": fake["key_field"], "hostname": fake["barehost"]})
    write_jsonl(exp / "results.jsonl", [{"text": messages, "public": public, fake["sk"]: fake["assignment"]}])
    (exp / "report.md").write_text(messages + "\n", encoding="utf-8", newline="\n")
    with tarfile.open(exp / "pi-logs.tgz", "w:gz") as archive:
        add_log(archive, f"pi/{fake['hostname']}/agent.log", json.dumps({"detail": messages}).encode())
        add_log(archive, "pi/home/pi/models.json", b"local-model-file")
        add_log(archive, "pi/pristine/output.log", b"local-snapshot-file")
        link = tarfile.TarInfo("pi/symlink.log")
        link.type, link.linkname = tarfile.SYMTYPE, "../.env"
        archive.addfile(link)

    assert cli.main(["export", "--check", "--out", "not-written.zip", "--with-logs"]) == 1
    report = capsys.readouterr().out
    for key in ("credentials", "long tokens", "hosts", "email addresses", "home paths"):
        assert key in report
    assert not any(value in report for value in fake.values())
    assert not Path("not-written.zip").exists()
    assert cli.main(["export", "--out", "sanitized.zip", "--with-logs"]) == 0
    assert cli.main(["export", "--out", "repeat.zip", "--with-logs"]) == 0
    assert Path("sanitized.zip").read_bytes() == Path("repeat.zip").read_bytes()
    with zipfile.ZipFile("sanitized.zip") as archive:
        assert f"compare/{job_id}/job.json" in archive.namelist()
        json_contents = []
        for name in archive.namelist():
            assert fake["hostname"] not in name
            raw = archive.read(name)
            if name.endswith(".tgz"):
                with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as logs:
                    [member] = logs.getmembers()
                    assert member.name.endswith("/agent.log") and fake["hostname"] not in member.name
                    assert not member.uname and not member.pax_headers
                    json_contents.append(json.loads(logs.extractfile(member).read()))
            elif name.endswith((".json", ".jsonl")):
                json_contents.append(json.loads(raw))
            else:
                assert not any(value.encode() in raw for value in fake.values())
        decoded = json.dumps(json_contents, ensure_ascii=False)
        assert not any(value in decoded for value in fake.values())
        assert not any(value in str(json_contents) for value in fake.values())
        for marker in ("<host>", "<email>", "~", "[redacted]", *public, "中文"):
            assert marker in decoded
    assert cli.main(["import", "sanitized.zip", "--into", "restored"]) == 0
    assert cli.main(["export", "--check", "--with-logs", "restored"]) == 0
    assert cli.main(["export", "--no-sanitize", "--out", "private-backup.zip", str(exp)]) == 0
    with zipfile.ZipFile("private-backup.zip") as archive:
        assert fake["sk"] in json.loads(archive.read(f"{fake['hostname']}/results.jsonl"))["text"]


def test_summary_preserves_outcomes_and_series(experiment):
    exp, _ = experiment
    json_file(exp / "report.json", {
        "id": "comparison", "spec": {"mode": "qa", "prompt": "PROPRIETARY_REPORT_PROMPT", "small_window": 12000},
        "groups": [{"group": "C", "status": "pass", "answer": "PROPRIETARY_REPORT_ANSWER",
                    "series": [[1, 40, "delivered"]], "call_series": [
                        {"run_id": "C-task-01-r0", "prompt_tokens": 30, "ts": 1.5, "cost_usd": .004,
                         "opaque_text": "PROPRIETARY_CALL"},
                    ]}],
    })
    (exp / "pi-logs.tgz").touch()
    assert cli.main(["export", "--out", "summary.zip", "--summary-only", "--with-logs", str(exp)]) == 0
    with zipfile.ZipFile("summary.zip") as archive:
        assert not any(name.endswith((".md", ".tgz")) for name in archive.namelist())
        assert all(b"PROPRIETARY" not in archive.read(name) for name in archive.namelist())
    assert cli.main(["import", "summary.zip"]) == 0
    restored = Path("runs/imported/summary/team/experiment")
    c, b, infra = read_results(restored / "results.jsonl")
    assert (c.success, c.secs, c.cost_usd, c.answer_text) == (True, 3.5, .004, "")
    assert (b.error, infra.error) == ("ValueError", "infra: upstream")
    assert c.meta["max_delivered_tokens"] == 40 and "trace" not in c.meta
    [task] = read_tasks(restored / "tasks.jsonl")
    assert (task.id, task.type, task.prompt, task.answer) == ("task-01", "T2", "", None)
    view = read_json(restored / "report.json")["groups"][0]
    assert view["series"] == [[1, 40, "delivered"]]
    assert view["call_series"] == [{"run_id": "C-task-01-r0", "prompt_tokens": 30, "ts": 1.5, "cost_usd": .004}]
    assert read_json(restored / "handoffs/C-task-01-r0.jsonl") == {
        "run_id": "C-task-01-r0", "ts": 1.0, "step": 1, "kind": "claim",
    }
    assert cli.main(["report", "--exp", str(restored)]) == 0
    assert "| C | T2 | 1 | 100.0%" in (restored / "report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(("name", "error"), [
    ("../results.jsonl", "Unsafe archive path"),
    ("/results.jsonl", "Unsafe archive path"),
    ("run/../results.jsonl", "Unsafe archive path"),
    ("C:results.jsonl", "Unsafe archive path"),
    ("C:/run/results.jsonl", "Unsafe archive path"),
    (r"run\results.jsonl", "Unsafe archive path"),
    ("run//results.jsonl", "Unsafe archive path"),
    ("run/.env/tasks.jsonl", "Unsafe archive path"),
    ("pristine/results.jsonl", "Unsafe archive path"),
    ("run/models.json", "Unexpected file name"),
    ("handoffs/extra/more.jsonl", "Unexpected file name"),
])
def test_import_refuses_unsafe_members(tmp_path, name, error):
    if platform.WINDOWS and "\\" in name:
        pytest.skip("zipfile turns backslashes into slashes on Windows")
    bundle, destination = tmp_path / "invalid.zip", tmp_path / "restored"
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("manifest.json", b"{}")
        archive.writestr(name, b"secret placeholder")
    with pytest.raises(ValueError, match=error):
        result_archive.import_results(bundle, destination)
    assert not destination.exists()


def test_import_does_not_use_parent_directory_as_default_destination(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["export", "--out", "...zip"]) == 0
    with pytest.raises(SystemExit, match="2"):
        cli.main(["import", "...zip"])
    assert "Use --into" in capsys.readouterr().err
    assert not Path("runs").exists()
    assert cli.main(["import", "...zip", "--into", "restored"]) == 0


@pytest.mark.parametrize("anomaly", ["duplicate", "case", "file-as-directory", "symlink", "ratio", "size"])
def test_import_rejects_conflicts_links_and_zip_bombs(tmp_path, monkeypatch, anomaly):
    bundle, destination = tmp_path / "invalid.zip", tmp_path / "restored"
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", b"{}")
        archive.writestr("exp/results.jsonl", b"{}")
        if anomaly == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate"):
                archive.writestr("exp/results.jsonl", b"{}")
        elif anomaly == "case":
            archive.writestr("EXP/ledger.jsonl", b"{}")
        elif anomaly == "file-as-directory":
            archive.writestr("exp/results.jsonl/report.md", b"{}")
        elif anomaly == "symlink":
            info = zipfile.ZipInfo("exp/report.md")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "../.env")
        elif anomaly == "ratio":
            archive.writestr("exp/report.md", b"A" * 3_000_000)
        else:
            monkeypatch.setattr(result_archive, "MAX_TOTAL_SIZE", 8)
            archive.writestr("exp/report.md", b"size limit fixture")
    match = {"symlink": "regular files", "ratio": "compression ratio", "size": "size limit"}.get(
        anomaly, "Duplicate or conflicting",
    )
    with pytest.raises(ValueError, match=match):
        result_archive.import_results(bundle, destination)
    assert not destination.exists()


@pytest.mark.parametrize("anomaly", ["missing", "unlisted", "digest", "size", "counts", "nested-symlink", "task-path"])
def test_import_verifies_integrity_before_publishing(experiment, anomaly):
    exp, _ = experiment
    assert cli.main(["export", "--out", "valid.zip", str(exp)]) == 0
    with zipfile.ZipFile("valid.zip") as archive:
        manifest = json.loads(archive.read("manifest.json"))
        content = {name: archive.read(name) for name in manifest["files"]}
    ledger = "team/experiment/ledger.jsonl"
    if anomaly == "missing":
        del content[ledger]
    elif anomaly == "unlisted":
        del manifest["files"][ledger]
    elif anomaly == "digest":
        content[ledger] = content[ledger].replace(b"0.004", b"0.005")
    elif anomaly == "size":
        manifest["files"][ledger]["size"] += 1
    elif anomaly == "counts":
        manifest["experiments"]["team/experiment"]["ledger"] += 1
    elif anomaly == "nested-symlink":
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as archive:
            link = tarfile.TarInfo("external.log")
            link.type, link.linkname = tarfile.SYMTYPE, "../../external.log"
            archive.addfile(link)
        name, data = "team/experiment/pi-logs.tgz", raw.getvalue()
        content[name] = data
        manifest["files"][name] = {"size": len(data), "sha256": sha256(data).hexdigest()}
        manifest["experiments"]["team/experiment"]["files"] += 1
    else:
        name, data = "team/experiment/exp.json", b'{"tasks":"../../.env"}'
        content[name] = data
        manifest["files"][name] = {"size": len(data), "sha256": sha256(data).hexdigest()}

    with zipfile.ZipFile("tampered.zip", "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for name, data in content.items():
            archive.writestr(name, data)
    with pytest.raises(SystemExit, match="2"):
        cli.main(["import", "tampered.zip"])
    assert not Path("runs/imported/tampered").exists()
    assert not list(Path("runs/imported").glob(".ases-import-*"))


@pytest.mark.parametrize("text", [
    "shop.audit.format_daily_audit_record_line", "collect_quarterly_market_quantities_2024", "AnySetterForCreator562Test",
    "givenDirectFlushInvocationUTF8EncodingIsApplied", "config.py:11, reports.py:12-14 amount*RATE(89)//PERCENT(100) = 3462",
    "synthdocs-cross-t8-seed-2020-21",
])
def test_redaction_keeps_source_identifiers(text):
    assert Redactions().text(text) == text


@pytest.mark.parametrize("text", [
    "q7Zx81LmNo42PwRsTu93VaBc", "9f8e7d6c5b4a39281706f5e4d3c2b1a0", "//models.corp.internal/v1", "https://models/v1",
])
def test_redaction_hides_opaque_tokens_and_hosts(text):
    assert text not in Redactions().text(text)
