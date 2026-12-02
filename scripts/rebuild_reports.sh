#!/usr/bin/env bash
# Re-grade, merge and re-report R1 / R2 / held-out after any resumed run. No API calls.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
$PY scripts/reconcile.py runs/s0-180k/r1 runs/s0-180k/r1-v2 runs/s0-180k/r1-t6 runs/s0-900k/r2 runs/s0-900k/r2-v2 runs/heldout/r2-heldout
rm -rf runs/s0-180k/r1-final runs/s0-900k/r2-final
$PY scripts/combine_exps.py runs/s0-180k/r1-final runs/s0-180k/r1:A,B,B0,C=Cv1,C1=C1v1 runs/s0-180k/r1-t6:A,B,B0 runs/s0-180k/r1-v2:C,C1
$PY -m ases report --exp runs/s0-180k/r1-final
$PY scripts/combine_exps.py runs/s0-900k/r2-final runs/s0-900k/r2:B0,A,B,C=Cv1,C1=C1v1 runs/s0-900k/r2-v2:C,C1
ASES_SMALL_WINDOW=200000 ASES_BIG_WINDOW=1000000 $PY -m ases report --exp runs/s0-900k/r2-final
ASES_SMALL_WINDOW=200000 ASES_BIG_WINDOW=1000000 $PY -m ases report --exp runs/heldout/r2-heldout
cp runs/s0-180k/r1-final/report.md docs/results/R1-100k-200k-report.md
cp runs/s0-900k/r2-final/report.md docs/results/R2-200k-1m-report.md
cp runs/heldout/r2-heldout/report.md docs/results/R2-heldout-partial-report.md
$PY scripts/build_portal.py
