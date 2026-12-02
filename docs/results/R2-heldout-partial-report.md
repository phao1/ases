# ASES experiment report

## Outcomes by group and task type

| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls | Max prompt (all calls) | Rejected calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| B0 | T6 | 11 | 72.7% | 0.090852 | 19.07 | 1.45 | 740329 | 0 |
| C | T6 | 11 | 100.0% | 0.046715 | 54.44 | 23.27 | 135242 | 0 |

## Paired comparisons

Each task contributes its mean over repetitions. The paired bootstrap uses 2000 resamples of the common tasks. Non-inferiority margin ε = 3 pp. Comparisons with fewer than 10 paired tasks are pilots and get no verdict; a comparison where both groups are at floor or ceiling is uninformative. Both✓/Both✗/first-only/second-only count tasks (task mean ≥ 0.5 = success); p is the exact two-sided sign test on the discordant tasks.

| Scope | Comparison | Paired | Rates | Both✓ | Both✗ | First only | Second only | Δ (pp) | 95% CI (pp) | Sign p | Verdict |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |
| T6 | C vs B0 | 10 | 100% / 70% | 7 | 0 | 3 | 0 | +30.0 | [+0.0, +60.0] | 0.25 | non-inferior (ECC holds at this sample) |
| Overall | C vs B0 | 10 | 100% / 70% | 7 | 0 | 3 | 0 | +30.0 | [+0.0, +60.0] | 0.25 | non-inferior (ECC holds at this sample) |

## Window compliance

| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |
| --- | ---: | ---: | ---: | --- |
| B0 | 1000000 | 748521 | 0 | Within window |
| C | 200000 | 136044 | 0 | Within window |

Whole-repo input actually sent to B0: 740310–740329 tokens. Cross-window condition 200000 < input ≤ 1000000: satisfied.

## Infrastructure errors

2 runs failed for provider-side reasons and are excluded from every table above (they are re-run on resume): B0-s0-t6-m3-04-r0 (upstream 402), C-s0-t6-m5-03-r0 (upstream 402)

## Cost

Total recorded in results: $1.513241.
Total recorded in the ledger: $1.646122.
