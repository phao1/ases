#!/usr/bin/env bash
# Wait (free polling of the DeepSeek balance endpoint) until the account is funded and it is
# off-peak, then finish the runs interrupted by HTTP 402 on 2026-12-02, within the $10 budget:
#   1) held-out (seed 3003) B0 vs C on T6        exp cap $1.85 (had $0.82; est. +$0.8)
#   2) R1 T6 baselines B0 / B                     exp cap $1.50 (had $0.79; est. +$0.6)
# Worst case total spend: ~$8.11 + $1.03 + $0.71 = $9.85 (< $10 budget).
# then rebuild all reports and commit + push docs/results. Log: runs/resume_when_funded.log
set -uo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
LOG=runs/resume_when_funded.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

funded_and_offpeak() {
  $PY - <<'EOF'
import json, sys, urllib.request
from pathlib import Path
from ases import config
from ases.cli import _key_from_file
key = _key_from_file(Path(".env"))
req = urllib.request.Request("https://api.deepseek.com/user/balance",
                             headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
except Exception as exc:
    print(f"balance check failed: {type(exc).__name__}"); sys.exit(2)
need = {"CNY": 15.0, "USD": 2.0}  # enough for ~$1.8 of remaining runs
infos = data.get("balance_infos", [])
ok = bool(data.get("is_available")) and any(
    float(b.get("total_balance", 0)) >= need.get(b.get("currency"), 2.0) for b in infos)
total = sum(float(b.get("total_balance", 0)) for b in infos)
print(f"available={data.get('is_available')} funded={ok} peak={config.is_peak()}")
sys.exit(0 if ok and not config.is_peak() else 1)
EOF
}

log "watcher started (pid $$)"
until state=$(funded_and_offpeak); do
  log "waiting: $state"
  sleep 600
done
log "funded and off-peak: $state — resuming"

ASES_SMALL_WINDOW=200000 ASES_BIG_WINDOW=1000000 ASES_C_RUN_USD=0.6 ASES_C_RUN_CALLS=100 \
  $PY -m ases run --tasks runs/heldout/s0-900k-heldout.jsonl --groups B0,C --only-types T6 \
  --exp runs/heldout/r2-heldout --budget 1.85 --concurrency 2 --allow-code-change >> "$LOG" 2>&1
log "held-out exit=$?"
$PY -m ases run --tasks bench/data/s0-180k/dev.jsonl --groups B0,B --only-types T6 \
  --exp runs/s0-180k/r1-t6 --budget 1.5 --concurrency 2 --allow-code-change >> "$LOG" 2>&1
log "r1-t6 exit=$?"

scripts/rebuild_reports.sh >> "$LOG" 2>&1
log "reports rebuilt"
{
  echo
  echo "## 7. 充值后自动续跑结果（$(date '+%F %H:%M')，由 scripts/resume_when_funded.sh 生成）"
  echo
  echo "held-out（seed 3003，200K → 1M，T6）："
  echo
  grep -E "^\| (Group|---|B0|C) " docs/results/R2-heldout-partial-report.md | head -6
  echo
  grep -E "^\| (Scope|---|T6|Overall) " docs/results/R2-heldout-partial-report.md | head -6
  echo
  echo "R1 补齐 T6 基线后的 C vs B / B0："
  echo
  grep -E "^\| (Scope|---)|\| (T6|Overall) \| C vs (B|B0) \|" docs/results/R1-100k-200k-report.md | head -8
  echo
  echo "累计花费：$($PY scripts/spend.py | tail -1)"
} >> "docs/05-实验结果与结论.md"
git add docs/results "docs/05-实验结果与结论.md" >> "$LOG" 2>&1
git commit -q -m "results: finish held-out and R1 T6 baselines after top-up (auto-resume)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" >> "$LOG" 2>&1 && git push -q >> "$LOG" 2>&1
log "committed and pushed (exit=$?)"
