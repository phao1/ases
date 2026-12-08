"""Re-grade stored QA answers with the current grader and mark provider-side failures as infra.

usage: reconcile.py EXP [EXP...]   (writes results.jsonl in place, keeps results.jsonl.bak)
Edit tasks (T1/T3/T4) keep their recorded grade: re-running hidden tests needs the workdir.
"""
import json
import shutil
import sys
from pathlib import Path

from ases.bench.grade import grade
from ases.bench.runners import infra_error
from ases.bench.schema import QA_TYPES, read_tasks
from ases.ledger import Ledger

for exp in map(Path, sys.argv[1:]):
    tasks = {t.id: t for t in read_tasks(Path(json.loads((exp / "exp.json").read_text(encoding="utf-8"))["tasks"]))}
    ledger = Ledger(exp / "ledger.jsonl")
    rows = [json.loads(line) for line in (exp / "results.jsonl").open() if line.strip()]
    changed = infra = cleared = 0
    last = {row["run_id"]: i for i, row in enumerate(rows)}
    for i, row in enumerate(rows):
        task = tasks[row["task_id"]]
        if task.type in QA_TYPES and not str(row.get("error", "")).startswith(("infra:", "Pi ")):
            ok, detail = grade(task, row.get("answer_text", ""), exp)
            if ok != row["success"]:
                changed += 1
                row["meta"]["regraded_from"] = row["success"]
            row["success"], row["meta"]["grade_detail"] = ok, detail[-500:]
        # The latest row of a re-run only owns the entries of its own attempt (see Ledger.attempt_start).
        since = ledger.attempt_start(row["run_id"]) if last[row["run_id"]] == i else 0.0
        bad = infra_error(ledger.entries(row["run_id"], family=True, since=since))
        if bad and not row["success"] and not str(row.get("error", "")).startswith("infra:"):
            row["error"], infra = bad, infra + 1
        elif since and not bad and str(row.get("error", "")).startswith("infra:"):
            row["error"], cleared = "", cleared + 1  # an earlier attempt's provider error, not this run's
    shutil.copyfile(exp / "results.jsonl", exp / "results.jsonl.bak")
    (exp / "results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8", newline="\n")
    print(f"{exp}: {len(rows)} rows, {changed} regraded, {infra} marked infra, {cleared} infra cleared")
