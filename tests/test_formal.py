import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from pathlib import Path

import pytest

from ases import cli
from ases.bench.formal import formal_report
from ases.bench.protocol import Protocol, exp_dir, load_protocol
from ases.bench.schema import RunResult, Task, TaskType, read_results, write_jsonl

REPO = Path(__file__).resolve().parents[1]
PROTOCOL = REPO / "bench/protocols/ecc-v1.json"
COMMIT = "0123456789abcdef" * 2 + "01234567"
DECISION = "ECC (protocol ecc-v1, 200000 → 1000000): "


def _write_protocol(path: Path, **changes: object) -> Path:
    settings = json.loads(PROTOCOL.read_bytes()) | changes
    path.write_text(json.dumps(settings), encoding="utf-8", newline="\n")
    return path


def test_load_protocol():
    protocol = load_protocol(PROTOCOL)
    assert protocol.name == "ecc-v1"
    assert protocol.seeds == (4004, 5005, 6006)
    assert protocol.task_types == ("T2", "T6")
    assert protocol.groups == ("C", "B", "B0", "C1")
    assert protocol.primary == (("C", "B"), ("C", "B0"))
    assert protocol.secondary == (("C", "C1"), ("C1", "B"))
    assert set(protocol.task_sha256) == {str(seed) for seed in protocol.seeds}
    assert all(re.fullmatch("[0-9a-f]{64}", digest) for digest in protocol.task_sha256.values())
    assert re.fullmatch("[0-9a-f]{40}", protocol.code_commit)
    assert protocol.path == PROTOCOL
    assert protocol.sha256 == sha256(PROTOCOL.read_bytes()).hexdigest()
    with pytest.raises(FrozenInstanceError):
        protocol.reps = 1


@pytest.mark.parametrize(("field", "value"), [
    ("small_window", 0), ("big_window", 200000), ("seeds", [1, 1, 2]), ("seeds", [1, 2, 3, 3]),
    ("reps", 0), ("reps", True), ("primary", [["C", "A"]]), ("secondary", [["A", "B"]]),
    ("primary", [["C"]]), ("epsilon", 0), ("epsilon", 0.5), ("confidence", 0.5), ("confidence", 1),
    ("n_boot", 999), ("min_pairs", 9), ("max_infra_fraction", -0.01), ("max_infra_fraction", 1),
    ("task_types", ["T2", "T5"]), ("task_sha256", {"4004": 123}),
])
def test_invalid_protocol(tmp_path, field, value):
    path = _write_protocol(tmp_path / "protocol.json", **{field: value})
    with pytest.raises(ValueError, match=field):
        load_protocol(path)


def _experiment(
    tmp_path: Path, kinds: tuple[TaskType, ...] = ("T2",) * 5 + ("T6",) * 5,
) -> tuple[Protocol, Path]:
    root = tmp_path / "formal runs"
    base = load_protocol(PROTOCOL)
    hashes = {}
    costs = {"C": 0.02, "B": 0.04, "B0": 0.08, "C1": 0.01}
    for seed in base.seeds:
        directory = exp_dir(root, seed)
        task_path = directory / "tasks.jsonl"
        tasks = [Task(f"q{i:02}", kind, seed, 1000, "Synthetic prompt") for i, kind in enumerate(kinds)]
        write_jsonl(task_path, tasks)
        hashes[str(seed)] = sha256(task_path.read_bytes()).hexdigest()
        rows = []
        for i, task in enumerate(tasks):
            for group in base.groups:
                prompt = 900000 if group == "B0" else 1000
                for rep in range(base.reps):
                    rows.append(RunResult(
                        task.id, group, f"{group}-{task.id}-r{rep}", i % 2 == 0 and group != "C1",
                        cost_usd=costs[group], max_prompt_tokens=prompt,
                        meta={"max_delivered_tokens": prompt + 512, "unmetered_calls": 0, "git_commit": COMMIT},
                    ))
        write_jsonl(directory / "results.jsonl", rows)
        write_jsonl(directory / "ledger.jsonl", [{"cost_usd": 2.25}])
    path = _write_protocol(tmp_path / "protocol.json", n_boot=1000, task_sha256=hashes, code_commit=COMMIT)
    return load_protocol(path), root


@pytest.fixture
def experiment(tmp_path):
    return _experiment(tmp_path)


def _results(root: Path, seed: int = 4004) -> Path:
    return exp_dir(root, seed) / "results.jsonl"


def test_acceptance_uses_both_primary_comparisons(experiment):
    protocol, root = experiment
    report = formal_report(protocol, root)
    assert DECISION + "ACCEPTED\n" in report
    assert report.count("| PASS |") == 5
    assert protocol.sha256 in report and str(root) in report
    assert "| C vs B | 30 | 50.0% / 50.0% | 0 | 0 | +0.00 | [+0.00, +0.00] | 1 | non-inferior |" in report
    assert "| C vs B0 | 30 | 50.0% / 50.0% |" in report
    assert "| C1 vs B | 30 | 0.0% / 50.0% |" in report and "| inferior |" in report
    assert "| C | 4004 | T2 | 5 | 60.0% |" in report
    assert "| C | 30 | $1.200000 | $0.040000 |" in report
    assert "Median per-unit cost ratio C/B is 0.500 over 30 paired units" in report
    assert "Median per-unit cost ratio C/B0 is 0.250 over 30 paired units" in report
    assert "$6.750000" in report


def test_inferior_primary_comparison_rejects(experiment):
    protocol, root = experiment
    for seed in protocol.seeds:
        path = _results(root, seed)
        write_jsonl(path, [replace(row, success=True) if row.group == "B" else row for row in read_results(path)])
    report = formal_report(protocol, root)
    assert report.count("| PASS |") == 5
    assert DECISION + "REJECTED\n" in report
    assert "| C vs B | 30 | 50.0% / 100.0% |" in report
    assert "| C vs B0 | 30 | 50.0% / 50.0% | 0 | 0 | +0.00 | [+0.00, +0.00] | 1 | non-inferior |" in report


@pytest.mark.parametrize("success", [False, True])
def test_floor_and_ceiling_leave_the_decision_open(experiment, success):
    protocol, root = experiment
    for seed in protocol.seeds:
        path = _results(root, seed)
        write_jsonl(path, [replace(row, success=success) for row in read_results(path)])
    report = formal_report(protocol, root)
    assert report.count("| PASS |") == 5
    assert DECISION + "NOT DECIDED\n" in report
    assert "- C vs B — uninformative." in report


def test_interval_crossing_the_margin_leaves_the_decision_open(experiment):
    protocol, root = experiment
    path = _results(root)
    rows = read_results(path)
    for row in rows:
        if row.group == "B" and row.task_id in {"q00", "q01"}:
            row.success = not row.success
    write_jsonl(path, rows)
    report = formal_report(protocol, root)
    assert report.count("| PASS |") == 5
    assert DECISION + "NOT DECIDED\n" in report
    assert "- C vs B — inconclusive." in report


def test_tasks_outside_the_protocol_are_excluded(tmp_path):
    protocol, root = _experiment(tmp_path, ("T2",) * 5 + ("T6",) * 5 + ("T1",))
    path = _results(root)
    rows = read_results(path)
    for row in rows:
        if row.task_id == "q10":
            row.error = "infra: synthetic out-of-scope row"
            row.meta["unmetered_calls"] = 1
    write_jsonl(path, rows)
    report = formal_report(protocol, root)
    assert DECISION + "ACCEPTED\n" in report
    assert "| Completeness | PASS | 240/240" in report
    assert "| Window compliance | PASS | 240 rows checked" in report
    assert "| C vs B | 30 |" in report
    assert "| T1 |" not in report and "synthetic out-of-scope row" not in report


@pytest.mark.parametrize(("fault", "gate", "details"), [
    ("missing", "Completeness", "239/240 expected cells present, 1 missing"),
    ("infra", "Infra fraction", "13/240 (5.4167%)"),
    ("window", "Window compliance", "C 200001/200000"),
    ("unmetered", "Window compliance", "Unmetered calls (1)"),
    ("cross-window", "Cross-window", "seed-4004 200000–900000 tokens (FAIL)"),
    ("no B0 usage", "Cross-window", "seed-4004 no metered B0 prompt (FAIL)"),
    ("sha", "Protocol integrity", "SHA-256 mismatch for seed-4004"),
    ("dirty", "Protocol integrity", "0 with src/ differing from code_commit, 1 dirty"),
    ("commit", "Protocol integrity", "1 with src/ differing from code_commit, 0 dirty"),
])
def test_gate_failures(experiment, fault, gate, details):
    protocol, root = experiment
    path = _results(root)
    rows = read_results(path)
    if fault == "missing":
        rows.pop(0)
    elif fault == "infra":
        c1 = [row for row in rows if row.group == "C1"]
        for row in c1[:13]:
            row.error = "infra: upstream 402"
    elif fault == "window":
        rows[0].meta.update(window=1000000, max_delivered_tokens=200001)
    elif fault == "unmetered":
        rows[0].meta["unmetered_calls"] = 1
        rows[0].error = "infra: upstream 402"
    elif fault == "cross-window":
        next(row for row in rows if row.group == "B0").max_prompt_tokens = 200000
    elif fault == "no B0 usage":
        for row in rows:
            if row.group == "B0":
                row.max_prompt_tokens = 0
                row.meta["max_delivered_tokens"] = 0
    elif fault == "sha":
        with (path.parent / "tasks.jsonl").open("ab") as stream:
            stream.write(b"\n")
    elif fault == "dirty":
        rows[0].meta["git_commit"] += "+dirty"
    elif fault == "commit":
        del rows[0].meta["git_commit"]
    write_jsonl(path, rows)
    report = formal_report(protocol, root)
    assert DECISION + "NOT DECIDED\n" in report
    assert f"- {gate} failed." in report
    assert f"| {gate} | FAIL |" in report and report.count("| PASS |") == 4
    assert details in report
    if fault == "missing":
        assert "- `seed-4004/C-q00-r0`" in report


def test_missing_list_is_capped(experiment):
    protocol, root = experiment
    _results(root).unlink()
    report = formal_report(protocol, root)
    assert "Missing cells (80 total, showing 20)." in report
    assert report.count("- `seed-4004/") == 20


def test_latest_infra_rows_are_excluded_from_scores_and_cost(experiment):
    protocol, root = experiment
    path = _results(root)
    rows = read_results(path)
    current_infra = replace(rows[0], success=False, cost_usd=1, error="infra: upstream 402", meta={})
    superseded_infra = replace(rows[2], success=False, error="infra: upstream 503")
    write_jsonl(path, [*rows, current_infra, superseded_infra, rows[2]])
    report = formal_report(protocol, root)
    assert DECISION + "ACCEPTED\n" in report
    assert "| Completeness | PASS | 240/240" in report
    assert "| Infra fraction | PASS | 1/240" in report
    assert "| C vs B | 30 | 50.0% / 50.0% |" in report
    assert "| C | 30 | $1.180000 | $0.040000 |" in report
    assert "Excluded rows (1)." in report and "seed-4004/C-q00-r0` (infra: upstream 402)" in report
    assert "upstream 503" not in report


def test_stratified_bootstrap_and_breakdowns_are_deterministic(tmp_path):
    protocol, root = _experiment(tmp_path, ("T2", "T2", "T6"))
    path = _results(root)
    rows = read_results(path)
    for row in rows:
        if row.group == "B" and row.task_id == "q02":
            row.success = False
    write_jsonl(path, rows)
    other = _results(root, 5005)
    other_rows = read_results(other)
    for row in other_rows:
        if row.group == "B" and row.task_id == "q00":
            row.success = False
    write_jsonl(other, other_rows)

    report = formal_report(protocol, root)
    # Seed 4004 has T2 deltas [0, 0] and a singleton T6 delta of 1 in every draw.
    assert "| seed-4004 | C vs B | 3 | +33.33 | [+33.33, +33.33] |" in report
    assert "| T6 | C vs B | 3 | +33.33 | [+33.33, +33.33] |" in report
    assert "| seed-5005 | C vs B | 3 | +33.33 | [+0.00, +66.67] |" in report
    assert "- C vs B — insufficient pairs." in report
    assert report == formal_report(protocol, root)
    write_jsonl(path, reversed(rows))
    write_jsonl(other, reversed(other_rows))
    assert report == formal_report(protocol, root)


def test_sign_test_uses_unit_success_at_half(experiment):
    protocol, root = experiment
    for seed in protocol.seeds:
        path = _results(root, seed)
        rows = read_results(path)
        next(row for row in rows if row.run_id == "C-q01-r0").success = True
        write_jsonl(path, rows)
    report = formal_report(protocol, root)
    comparison = next(line for line in report.splitlines() if line.startswith("| C vs B |"))
    assert "| 30 | 55.0% / 50.0% | 3 | 0 | +5.00 |" in comparison
    assert "| 0.25 | non-inferior |" in comparison


def test_formal_report_cli_prints_and_writes(experiment, capsys):
    protocol, root = experiment
    assert cli.main(["formal-report", "--protocol", str(protocol.path), "--root", str(root)]) == 0
    assert capsys.readouterr().out == (root / "formal-report.md").read_text(encoding="utf-8")


@pytest.fixture
def runner_checkout(tmp_path):
    if sys.platform == "win32":
        pytest.skip("The legacy Bash runner uses POSIX shebangs and executable modes")
    checkout = tmp_path / "checkout"
    script = checkout / "scripts/formal_ecc.sh"
    script.parent.mkdir(parents=True)
    shutil.copyfile(REPO / "scripts/formal_ecc.sh", script)
    protocol_path = checkout / "bench/protocols/ecc-v1.json"
    protocol_path.parent.mkdir(parents=True)
    _write_protocol(protocol_path, code_commit="", task_sha256={})

    bench = checkout / "src/ases/bench"
    bench.mkdir(parents=True)
    (bench.parent / "__init__.py").touch()
    for name in ("protocol.py", "schema.py"):
        shutil.copyfile(REPO / "src/ases/bench" / name, bench / name)
    (bench.parent / "__main__.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "keys = ('ASES_SMALL_WINDOW', 'ASES_BIG_WINDOW', 'ASES_C_RUN_USD', 'ASES_C_RUN_CALLS')\n"
        "with Path('commands.jsonl').open('a') as log:\n"
        "    print(json.dumps([args, [os.environ.get(key) for key in keys]]), file=log)\n"
        "if args[0] == 'gen-tasks':\n"
        "    out = Path(args[args.index('--out') + 1])\n"
        "    out.parent.mkdir(parents=True, exist_ok=True)\n"
        "    out.write_text('synthetic script test fixture for seed ' + args[2] + '\\n')\n",
        encoding="utf-8", newline="\n",
    )
    bin_dir = checkout / "bin"
    bin_dir.mkdir()
    git = bin_dir / "git"
    git.write_text(
        "#!/usr/bin/env bash\n"
        "case \"$1\" in\n"
        f"  rev-parse) echo {COMMIT} ;;\n"
        '  diff) exit "${FORMAL_TEST_GIT_DIFF:-0}" ;;\n'
        '  status) printf "%s" "${FORMAL_TEST_GIT_STATUS:-}" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8", newline="\n",
    )
    git.chmod(0o755)
    env = os.environ | {"ASES_PYTHON": sys.executable, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    return checkout, script, protocol_path, env


def test_script_syntax_and_unset_commit(runner_checkout):
    checkout, script, _, env = runner_checkout
    subprocess.run(["bash", "-n", script], check=True)
    result = subprocess.run(["bash", script, "--dry-run"], env=env, text=True, capture_output=True, encoding="utf-8")
    assert result.returncode != 0 and "code_commit is empty" in result.stderr
    assert not (checkout / "runs").exists()


@pytest.mark.parametrize(("settings", "message"), [
    ({"FORMAL_TEST_GIT_DIFF": "1"}, "differs from the frozen code_commit"),
    ({"FORMAL_TEST_GIT_STATUS": "?? src/extra.py"}, "src/ has uncommitted changes"),
])
def test_script_rejects_changed_source(runner_checkout, settings, message):
    checkout, script, protocol_path, env = runner_checkout
    _write_protocol(protocol_path, code_commit=COMMIT)
    result = subprocess.run(["bash", script, "--dry-run"], env=env | settings, text=True, capture_output=True, encoding="utf-8")
    assert result.returncode != 0 and message in result.stderr
    assert not (checkout / "commands.jsonl").exists()


def test_script_verifies_all_seeds_before_running(runner_checkout):
    checkout, script, _, env = runner_checkout
    protocol_path = _write_protocol(checkout / "custom protocol.json", code_commit=COMMIT, task_sha256={})
    root = "custom run root"
    cmd = ["bash", script, "--protocol", protocol_path, "--root", root]
    log = checkout / "commands.jsonl"
    result = subprocess.run([*cmd, "--dry-run"], env=env, text=True, capture_output=True, encoding="utf-8")
    assert result.returncode != 0
    hashes = {}
    for seed in (4004, 5005, 6006):
        tasks = exp_dir(checkout / root, seed) / "tasks.jsonl"
        digest = sha256(tasks.read_bytes()).hexdigest()
        hashes[str(seed)] = digest
        assert f"Seed {seed} has no task_sha256 entry. Freeze SHA-256 {digest}." in result.stderr
    assert [json.loads(line)[0][0] for line in log.read_text(encoding="utf-8").splitlines()] == ["gen-tasks"] * 3

    _write_protocol(protocol_path, code_commit=COMMIT, task_sha256=hashes | {"6006": "wrong"})
    result = subprocess.run(cmd, env=env, text=True, capture_output=True, encoding="utf-8")
    assert result.returncode != 0 and "Seed 6006 SHA-256 mismatch" in result.stderr
    assert len(log.read_text(encoding="utf-8").splitlines()) == 3

    _write_protocol(protocol_path, code_commit=COMMIT, task_sha256=hashes)
    subprocess.run([*cmd, "--dry-run"], env=env, check=True, capture_output=True)
    assert len(log.read_text(encoding="utf-8").splitlines()) == 3

    subprocess.run(cmd, env=env, check=True, capture_output=True)
    gen1, gen2, gen3, *runs, report = map(json.loads, log.read_text(encoding="utf-8").splitlines())
    for seed, (gen_args, _), (run_args, run_env) in zip((4004, 5005, 6006), (gen1, gen2, gen3), runs, strict=True):
        directory = exp_dir(Path(root), seed)
        tasks = str(directory / "tasks.jsonl")
        assert gen_args == ["gen-tasks", "--seed", str(seed), "--tokens", "900000", "--out", tasks,
                            "--work", str(directory / "gen")]
        assert run_args == ["run", "--tasks", tasks, "--groups", "C,B,B0,C1", "--only-types", "T2,T6",
                            "--reps", "2", "--exp", str(directory), "--budget", "6.0", "--concurrency", "2",
                            "--allow-code-change"]
        assert run_env == ["200000", "1000000", "0.6", "100"]
    assert report[0] == ["formal-report", "--protocol", str(protocol_path), "--root", root]


def test_integrity_accepts_later_commit_with_identical_src():
    from ases.bench.formal import git_same_src
    assert git_same_src("abc", "abc")
    assert not git_same_src("0" * 40, "1" * 40)  # unknown commits never count as identical
