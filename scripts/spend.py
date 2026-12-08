"""Total DeepSeek spend recorded in every ledger under runs/ (plus the pre-ASES probe estimate)."""
import json
from pathlib import Path

PROBE_USD = 0.25  # experiments/00 and early smoke tests, before ledgers lived under runs/
total = 0.0
for ledger in sorted(Path("runs").rglob("ledger.jsonl")):
    manifest = ledger.parent / "exp.json"
    if manifest.exists() and "combined_from" in json.loads(manifest.read_text(encoding="utf-8")):
        continue  # a merged view of other experiments; counting it would double the spend
    cost = sum(json.loads(line).get("cost_usd", 0) for line in ledger.open() if line.strip())
    total += cost
    print(f"{ledger.parent}: ${cost:.4f}")
print(f"ledgers ${total:.4f}; with probes ~${total + PROBE_USD:.2f}")
