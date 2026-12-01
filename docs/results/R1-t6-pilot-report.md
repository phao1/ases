# ASES experiment report

## Outcomes by group and task type

| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls | Max prompt (all calls) | Rejected calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | T6 | 2 | 100.0% | 0.036704 | 71.07 | 42.00 | 74522 | 0 |
| B | T6 | 2 | 0.0% | 0.097913 | 184.87 | 135.00 | 150107 | 0 |
| B0 | T6 | 2 | 100.0% | 0.018940 | 8.33 | 1.00 | 148099 | 0 |
| C | T6 | 2 | 100.0% | 0.034244 | 31.37 | 15.00 | 67552 | 0 |
| C1 | T6 | 2 | 0.0% | 0.012073 | 38.31 | 20.00 | 21502 | 0 |

## Paired comparisons

Each task contributes its mean over repetitions. The paired bootstrap uses 2000 resamples of the common tasks. Non-inferiority margin ε = 3 pp. Comparisons with fewer than 10 paired tasks are pilots and get no verdict; a comparison where both groups are at floor or ceiling is uninformative. Both✓/Both✗/first-only/second-only count tasks (task mean ≥ 0.5 = success); p is the exact two-sided sign test on the discordant tasks.

| Scope | Comparison | Paired | Rates | Both✓ | Both✗ | First only | Second only | Δ (pp) | 95% CI (pp) | Sign p | Verdict |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |
| T6 | C vs B | 2 | 100% / 0% | 0 | 0 | 2 | 0 | +100.0 | [+100.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| T6 | C vs B0 | 2 | 100% / 100% | 2 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T6 | C vs A | 2 | 100% / 100% | 2 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T6 | B vs A | 2 | 0% / 100% | 0 | 0 | 0 | 2 | -100.0 | [-100.0, -100.0] | 0.50 | pilot (n<10): no verdict |
| T6 | C vs C1 | 2 | 100% / 0% | 0 | 0 | 2 | 0 | +100.0 | [+100.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| T6 | C1 vs B | 2 | 0% / 0% | 0 | 2 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T6 | C1 vs A | 2 | 0% / 100% | 0 | 0 | 0 | 2 | -100.0 | [-100.0, -100.0] | 0.50 | pilot (n<10): no verdict |
| Overall | C vs B | 2 | 100% / 0% | 0 | 0 | 2 | 0 | +100.0 | [+100.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| Overall | C vs B0 | 2 | 100% / 100% | 2 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| Overall | C vs A | 2 | 100% / 100% | 2 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| Overall | B vs A | 2 | 0% / 100% | 0 | 0 | 0 | 2 | -100.0 | [-100.0, -100.0] | 0.50 | pilot (n<10): no verdict |
| Overall | C vs C1 | 2 | 100% / 0% | 0 | 0 | 2 | 0 | +100.0 | [+100.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| Overall | C1 vs B | 2 | 0% / 0% | 0 | 2 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| Overall | C1 vs A | 2 | 0% / 100% | 0 | 0 | 0 | 2 | -100.0 | [-100.0, -100.0] | 0.50 | pilot (n<10): no verdict |

## Window compliance

| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |
| --- | ---: | ---: | ---: | --- |
| A | 100000 | 74829 | 0 | Within window |
| B | 200000 | 150215 | 0 | Within window |
| B0 | 200000 | 149612 | 0 | Within window |
| C | 100000 | 68063 | 0 | Within window |
| C1 | 100000 | 21780 | 0 | Within window |

Whole-repo input actually sent to B0: 148097–148099 tokens. Cross-window condition 100000 < input ≤ 200000: satisfied.

## Cost

Total recorded in results: $0.399747.
Per-task cost ratio C/B: median 1.61, max 1.61 over 2 tasks.
Per-task cost ratio C/A: median 1.50, max 1.50 over 2 tasks.
Per-task cost ratio C1/B: median 0.61, max 0.61 over 2 tasks.
Total recorded in the ledger: $0.399747.
