# ASES experiment report

## Outcomes by group and task type

| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls | Max prompt (all calls) | Rejected calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| B0 | T6 | 12 | 75.0% | 0.089259 | 18.02 | 1.58 | 740329 | 0 |
| C | T6 | 12 | 100.0% | 0.049140 | 54.86 | 25.08 | 135256 | 0 |

## Paired comparisons

Each task contributes its mean over repetitions. The paired bootstrap uses 2000 resamples of the common tasks. Non-inferiority margin ε = 3 pp. Comparisons with fewer than 10 paired tasks are pilots and get no verdict; a comparison where both groups are at floor or ceiling is uninformative. Both✓/Both✗/first-only/second-only count tasks (task mean ≥ 0.5 = success); p is the exact two-sided sign test on the discordant tasks.

| Scope | Comparison | Paired | Rates | Both✓ | Both✗ | First only | Second only | Δ (pp) | 95% CI (pp) | Sign p | Verdict |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |
| T6 | C vs B0 | 12 | 100% / 75% | 9 | 0 | 3 | 0 | +25.0 | [+0.0, +50.0] | 0.25 | non-inferior (ECC holds at this sample) |
| Overall | C vs B0 | 12 | 100% / 75% | 9 | 0 | 3 | 0 | +25.0 | [+0.0, +50.0] | 0.25 | non-inferior (ECC holds at this sample) |

## Window compliance

| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |
| --- | ---: | ---: | ---: | --- |
| B0 | 1000000 | 748521 | 0 | Within window |
| C | 200000 | 136044 | 0 | Within window |

Whole-repo input actually sent to B0: 740310–740329 tokens. Cross-window condition 200000 < input ≤ 1000000: satisfied.

## Infrastructure errors

None.

## Cost

Total recorded in results: $1.660783.
Total recorded in the ledger: $1.660783.
