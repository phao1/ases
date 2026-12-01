"""Print per-run ledger totals and graded results of an experiment directory."""
import json
import sys
from collections import defaultdict
from pathlib import Path

exp = Path(sys.argv[1])
agg = defaultdict(lambda: {"n": 0, "cost": 0.0, "maxp": 0, "rej": 0})
total = 0.0
for line in (exp / "ledger.jsonl").open():
    e = json.loads(line)
    root = e["run_id"].split(".", 1)[0]
    a = agg[root]
    a["n"] += 1
    a["cost"] += e.get("cost_usd", 0)
    a["maxp"] = max(a["maxp"], e.get("prompt_tokens", 0))
    a["rej"] += bool(e.get("rejected"))
    total += e.get("cost_usd", 0)
done = {}
if (exp / "results.jsonl").exists():
    for line in (exp / "results.jsonl").open():
        r = json.loads(line)
        done[r["run_id"]] = r
for run, a in sorted(agg.items()):
    r = done.get(run)
    state = ("OK " if r["success"] else "FAIL") + f" {r['secs']:.0f}s {r['error'][:60]}" if r else "running"
    print(f"{run:26s} calls={a['n']:3d} ${a['cost']:.4f} maxprompt={a['maxp']:6d} rej={a['rej']} {state}")
print(f"total ${total:.4f}; results {len(done)}")
