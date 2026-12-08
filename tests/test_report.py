import json

from ases.bench.report import build_report, write_report
from ases.bench.schema import RunResult, Task, write_jsonl
from ases.ledger import Ledger


def _task(task_id, kind="T2"):
    return Task(task_id, kind, 7, 8000, "prompt")


def _row(group, task_id, rep, success, **extra):
    return RunResult(task_id, group, f"{group}-{task_id}-r{rep}", success, **extra)


def test_report_pairs_tasks_then_bootstraps(tmp_path):
    tasks = [_task("q"), _task("p"), _task("edit", "T3"), _task("unpaired")]
    rows = [
        _row("B", "q", 0, False), _row("B", "p", 0, True), _row("B", "edit", 0, True),
        _row("C", "q", 0, True, cost_usd=.02, secs=4, n_calls=6, max_prompt_tokens=98),
        _row("C", "q", 1, False, cost_usd=.01, secs=2, n_calls=3, max_prompt_tokens=120,
             rejected_calls=1, meta={"accepted_max_prompt_tokens": 80}),
        _row("C", "p", 0, False), _row("C", "edit", 0, True),
        _row("B0", "p", 0, False), _row("A", "unpaired", 0, True),
    ]
    ledger = Ledger(tmp_path / "ledger.jsonl")
    ledger.record({"cost_usd": .045})
    options = dict(ledger=ledger, seed=99, small_window=100, n_boot=200)
    report = build_report(tasks, rows, **options)
    assert build_report(tasks, list(reversed(rows)), **options) == report
    assert "| C | T2 | 3 | 33.3% | 0.010000 | 2.00 | 3.00 | 120 | 1 |" in report
    # q: C mean 0.5 (counts as success), B fail; p: C fail, B success.
    assert "| T2 | C vs B | 2 | 25% / 50% | 0 | 0 | 1 | 1 | -25.0 | [-100.0, +50.0] | 1.00 | pilot (n<10): no verdict |" in report
    # A tie on a single task must never be reported as ECC.
    assert "| T3 | C vs B | 1 | 100% / 100% | 1 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |" in report
    assert "| Overall | C vs B0 | 1 | 0% / 0% " in report and "| T3 | C vs B0" not in report
    assert "| T2 | C vs A |" not in report
    assert "| C | 100 | 98 | 0 | Within window |" in report
    assert "$0.030000" in report and "$0.045000" in report


def test_window_compliance_and_legacy_rows():
    tasks = [_task("q")]
    rows = [
        _row("C", "q", 0, True, max_prompt_tokens=103, meta={"window": 100}),
        _row("B", "q", 0, True, max_prompt_tokens=700, rejected_calls=1, meta={"window": 600}),
        _row("B0", "q", 0, True, max_prompt_tokens=802, rejected_calls=1,
             meta={"window": 600, "accepted_max_prompt_tokens": 510}),
    ]
    report = build_report(tasks, rows, n_boot=10)
    assert "| C | 100 | 103 | 0 | **EXCEEDS WINDOW** |" in report
    assert "| B | 600 | — | 0 | Incomplete accepted usage |" in report
    assert "| B0 | 600 | 510 | 0 | Within window |" in report


def test_report_pairs_b0_for_both_question_types():
    tasks = [_task("q"), _task("audit", "T6"), _task("edit", "T1")]
    rows = [_row(group, task.id, 0, group == "C") for group in ("C", "B0") for task in tasks]
    report = build_report(tasks, rows, n_boot=10)
    assert "| T2 | C vs B0 | 1 | 100% / 0% |" in report
    assert "| T6 | C vs B0 | 1 | 100% / 0% |" in report
    assert "| Overall | C vs B0 | 2 | 100% / 0% |" in report
    assert "| T1 | C vs B0 |" not in report


def test_verdict_rules_need_sample_and_signal():
    from ases.bench.report import _sign_test, _verdict
    assert _verdict("C", "B", 12, 0.0, 0.0, 0.03, 0.0, 0.0) == "uninformative: both at floor"
    assert _verdict("C", "B", 12, -0.02, 0.1, 0.03, 0.6, 0.6).startswith("non-inferior (ECC holds")
    assert _verdict("C", "B", 12, -0.3, -0.05, 0.03, 0.2, 0.5) == "inferior"
    assert _verdict("C", "B", 12, -0.3, 0.1, 0.03, 0.4, 0.5).startswith("inconclusive")
    assert _sign_test(0, 0) == 1.0 and abs(_sign_test(0, 6) - 2 / 64) < 1e-12


def test_write_report_reads_experiment_manifest(tmp_path):
    write_jsonl(tmp_path / "tasks.jsonl", [_task("q")])
    write_jsonl(tmp_path / "results.jsonl", [_row("A", "q", 0, False)])
    Ledger(tmp_path / "ledger.jsonl").record({"cost_usd": 1.25})
    (tmp_path / "exp.json").write_text(json.dumps({"tasks": "tasks.jsonl", "small_window": 5000}), encoding="utf-8", newline="\n")
    path = write_report(tmp_path)
    assert path == tmp_path / "report.md"
    report = path.read_text(encoding="utf-8")
    assert "| A | 5000 |" in report and "$1.250000" in report


def test_infra_rows_are_excluded_and_superseded():
    tasks = [_task("q")]
    rows = [
        _row("C", "q", 0, False, error="infra: upstream 402"),
        _row("B", "q", 0, False, error="infra: upstream 402"),
        _row("B", "q", 0, True),                     # re-run after top-up supersedes
    ]
    report = build_report(tasks, rows, n_boot=10)
    assert "1 runs failed for provider-side reasons" in report and "C-q-r0 (upstream 402)" in report
    assert "| B | T2 | 1 | 100.0% |" in report and "| C | T2 |" not in report


def test_resume_uses_latest_attempt_and_can_count_infra_as_done():
    import io
    from ases.bench.runners import _completed

    stream = io.BytesIO(
        b'{"run_id": "A-q-r0", "error": "infra: upstream 402"}\n'
        b'{"run_id": "B-q-r0", "error": ""}\n'
        b'{"run_id": "A-q-r0", "error": ""}\n'
        b'{"run_id": "B-q-r0", "error": "infra: upstream 402"}'
    )
    assert _completed(stream) == {"A-q-r0"}
    assert stream.getvalue().endswith(b"\n")
    assert _completed(stream, retry_infra=False) == {"A-q-r0", "B-q-r0"}


def test_infra_error_distinguishes_upstream_429s_from_budget_refusals():
    from ases.bench.runners import infra_error

    assert infra_error([{"status": 200}, {"status": 402}]) == "infra: upstream 402"
    assert infra_error([{"status": 200}, {"status": 400}, {"status": 429}]) == ""
    assert infra_error([{"status": 429, "rate_limited": True}]) == "infra: upstream 429"
    assert infra_error([{"status": 429}], rate_limits=True) == "infra: upstream 429"
    refusal = {"status": 429, "budget_exhausted": True}
    assert infra_error([refusal], rate_limits=True) == ""
    assert infra_error([refusal | {"rate_limited": True}]) == ""
