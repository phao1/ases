#!/usr/bin/env bash
# S1 smoke (paid, tiny): one R6 (C vs B0) + one R4 (C) on docutils at 200K -> 1M, off-peak only,
# hard cap $0.30 so the overall spend stays under the $10 budget. Log: runs/s1/smoke.log
set -uo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
LOG=runs/s1/smoke.log
until $PY -c "import sys; from ases import config; sys.exit(1 if config.is_peak() else 0)"; do
  echo "[$(date '+%F %T')] peak hours, waiting" >> "$LOG"; sleep 600
done
echo "[$(date '+%F %T')] starting" >> "$LOG"
ASES_SMALL_WINDOW=200000 ASES_BIG_WINDOW=1000000 ASES_C_RUN_USD=0.2 ASES_C_RUN_CALLS=100 \
  $PY -m ases run --tasks runs/s1/smoke.jsonl --groups C,B0 --exp runs/s1/smoke --budget 0.30 \
  --concurrency 2 --allow-code-change >> "$LOG" 2>&1
echo "[$(date '+%F %T')] done exit=$?" >> "$LOG"
