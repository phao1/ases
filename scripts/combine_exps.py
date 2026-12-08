"""Combine groups from several experiment dirs (same task file) into one dir for a joint report.

usage: combine_exps.py OUT SRC:GROUP[=NEWNAME][,GROUP...] [SRC:...]
e.g.   combine_exps.py runs/s0-900k/r2-final runs/s0-900k/r2:B0,A,B,C=Cv1,C1=C1v1 runs/s0-900k/r2-v2:C,C1
"""
import json
import shutil
import sys
from pathlib import Path

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
results, ledger, manifest = [], [], None
for spec in sys.argv[2:]:
    src, groups = spec.split(":", 1)
    src = Path(src)
    names = dict((g.split("=") + [g])[:2] for g in groups.split(","))
    meta = json.loads((src / "exp.json").read_text(encoding="utf-8"))
    if manifest is None:
        manifest = meta
    elif meta["tasks_sha256"] != manifest["tasks_sha256"]:
        # Allowed when one task file extends the other (e.g. 24 tasks, then 36 with T6 appended).
        a = Path(manifest["tasks"]).read_bytes() if Path(manifest["tasks"]).exists() else b""
        b = Path(meta["tasks"]).read_bytes() if Path(meta["tasks"]).exists() else b""
        if not (a.startswith(b) or b.startswith(a)) or not a or not b:
            sys.exit(f"{src} uses an incompatible task file")
        if len(b) > len(a):
            manifest = {**manifest, "tasks": meta["tasks"], "tasks_sha256": meta["tasks_sha256"]}
    for line in (src / "results.jsonl").open():
        row = json.loads(line)
        if row["group"] in names:
            new = names[row["group"]]
            row["meta"]["source_exp"] = str(src)
            row["run_id"] = new + row["run_id"][len(row["group"]):]
            row["group"] = new
            results.append(row)
    for line in (src / "ledger.jsonl").open():
        entry = json.loads(line)
        root = entry.get("run_id", "").split(".", 1)[0]
        group = root.split("-", 1)[0]
        if group in names:
            entry["run_id"] = names[group] + entry["run_id"][len(group):]
            ledger.append(entry)
manifest["combined_from"] = sys.argv[2:]
(out / "exp.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
(out / "results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results), encoding="utf-8", newline="\n")
(out / "ledger.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ledger), encoding="utf-8", newline="\n")
print(f"{len(results)} results, {len(ledger)} ledger entries -> {out}")
