# ASES experiment report

## Outcomes by group and task type

| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls | Max prompt (all calls) | Rejected calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | T2 | 12 | 75.0% | 0.004740 | 10.97 | 8.58 | 57171 | 0 |
| A | T6 | 12 | 58.3% | 0.105089 | 244.92 | 129.92 | 151800 | 0 |
| B | T2 | 12 | 91.7% | 0.004099 | 12.93 | 10.42 | 32414 | 0 |
| B | T6 | 12 | 25.0% | 0.083614 | 195.75 | 87.42 | 352845 | 0 |
| B0 | T2 | 12 | 100.0% | 0.002639 | 4.81 | 1.00 | 740280 | 0 |
| B0 | T6 | 12 | 58.3% | 0.065520 | 15.97 | 1.00 | 740328 | 0 |
| C | T2 | 12 | 100.0% | 0.001649 | 14.16 | 8.08 | 17332 | 0 |
| C | T6 | 12 | 91.7% | 0.030056 | 54.97 | 23.67 | 134910 | 0 |
| C1 | T2 | 12 | 100.0% | 0.001472 | 15.04 | 8.67 | 17085 | 0 |
| C1 | T6 | 12 | 0.0% | 0.010663 | 53.08 | 29.00 | 139183 | 0 |
| C1v1 | T2 | 12 | 100.0% | 0.001806 | 14.15 | 8.42 | 16476 | 0 |
| C1v1 | T6 | 3 | 0.0% | 0.014943 | 54.89 | 29.00 | 19111 | 0 |
| Cv1 | T2 | 12 | 100.0% | 0.001838 | 14.14 | 8.33 | 16733 | 0 |
| Cv1 | T6 | 4 | 25.0% | 0.041058 | 80.56 | 37.50 | 134967 | 0 |

## Paired comparisons

Each task contributes its mean over repetitions. The paired bootstrap uses 2000 resamples of the common tasks. Non-inferiority margin ε = 3 pp. Comparisons with fewer than 10 paired tasks are pilots and get no verdict; a comparison where both groups are at floor or ceiling is uninformative. Both✓/Both✗/first-only/second-only count tasks (task mean ≥ 0.5 = success); p is the exact two-sided sign test on the discordant tasks.

| Scope | Comparison | Paired | Rates | Both✓ | Both✗ | First only | Second only | Δ (pp) | 95% CI (pp) | Sign p | Verdict |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |
| T2 | C vs B | 12 | 100% / 92% | 11 | 0 | 1 | 0 | +8.3 | [+0.0, +25.0] | 1.00 | non-inferior (ECC holds at this sample) |
| T2 | C vs B0 | 12 | 100% / 100% | 12 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | uninformative: both at ceiling |
| T2 | C vs A | 12 | 100% / 75% | 9 | 0 | 3 | 0 | +25.0 | [+0.0, +50.0] | 0.25 | non-inferior |
| T2 | B vs A | 12 | 92% / 75% | 8 | 0 | 3 | 1 | +16.7 | [-16.7, +50.0] | 0.62 | inconclusive (CI crosses margin) |
| T2 | C vs C1 | 12 | 100% / 100% | 12 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | uninformative: both at ceiling |
| T2 | C1 vs B | 12 | 100% / 92% | 11 | 0 | 1 | 0 | +8.3 | [+0.0, +25.0] | 1.00 | non-inferior (ECC holds at this sample) |
| T2 | C1 vs A | 12 | 100% / 75% | 9 | 0 | 3 | 0 | +25.0 | [+0.0, +50.0] | 0.25 | non-inferior |
| T6 | C vs B | 12 | 92% / 25% | 2 | 0 | 9 | 1 | +66.7 | [+25.0, +100.0] | 0.02 | non-inferior (ECC holds at this sample) |
| T6 | C vs B0 | 12 | 92% / 58% | 6 | 0 | 5 | 1 | +33.3 | [+0.0, +66.7] | 0.22 | non-inferior (ECC holds at this sample) |
| T6 | C vs A | 12 | 92% / 58% | 6 | 0 | 5 | 1 | +33.3 | [+0.0, +66.7] | 0.22 | non-inferior |
| T6 | B vs A | 12 | 25% / 58% | 3 | 5 | 0 | 4 | -33.3 | [-58.3, -8.3] | 0.12 | inferior |
| T6 | C vs C1 | 12 | 92% / 0% | 0 | 1 | 11 | 0 | +91.7 | [+75.0, +100.0] | 0.00 | non-inferior |
| T6 | C1 vs B | 12 | 0% / 25% | 0 | 9 | 0 | 3 | -25.0 | [-50.0, +0.0] | 0.25 | inconclusive (CI crosses margin) |
| T6 | C1 vs A | 12 | 0% / 58% | 0 | 5 | 0 | 7 | -58.3 | [-83.3, -33.3] | 0.02 | inferior |
| Overall | C vs B | 24 | 96% / 58% | 13 | 0 | 10 | 1 | +37.5 | [+16.6, +58.3] | 0.01 | non-inferior (ECC holds at this sample) |
| Overall | C vs B0 | 24 | 96% / 79% | 18 | 0 | 5 | 1 | +16.7 | [+0.0, +37.5] | 0.22 | non-inferior (ECC holds at this sample) |
| Overall | C vs A | 24 | 96% / 67% | 15 | 0 | 8 | 1 | +29.2 | [+8.3, +50.0] | 0.04 | non-inferior |
| Overall | B vs A | 24 | 58% / 67% | 11 | 5 | 3 | 5 | -8.3 | [-33.3, +16.7] | 0.73 | inconclusive (CI crosses margin) |
| Overall | C vs C1 | 24 | 96% / 50% | 12 | 1 | 11 | 0 | +45.8 | [+25.0, +66.7] | 0.00 | non-inferior |
| Overall | C1 vs B | 24 | 50% / 58% | 11 | 9 | 1 | 3 | -8.3 | [-25.0, +8.3] | 0.62 | inconclusive (CI crosses margin) |
| Overall | C1 vs A | 24 | 50% / 67% | 9 | 5 | 3 | 7 | -16.7 | [-41.7, +8.3] | 0.34 | inconclusive (CI crosses margin) |

## Window compliance

| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |
| --- | ---: | ---: | ---: | --- |
| A | 200000 | 152021 | 0 | Within window |
| B | 1000000 | 353363 | 0 | Within window |
| B0 | 1000000 | 748520 | 0 | Within window |
| C | 200000 | 136094 | 0 | Within window |
| C1 | 200000 | 139363 | 0 | Within window |
| C1v1 | 200000 | 19472 | 0 | Within window |
| Cv1 | 200000 | 135521 | 0 | Within window |

Whole-repo input actually sent to B0: 740278–740328 tokens. Cross-window condition 200000 < input ≤ 1000000: satisfied.

## Infrastructure errors

None.

## Cost

Total recorded in results: $3.967273.
Per-task cost ratio C/B: median 0.37, max 1.94 over 24 tasks.
Per-task cost ratio C/A: median 0.31, max 1.33 over 24 tasks.
Per-task cost ratio C1/B: median 0.27, max 0.59 over 24 tasks.
Total recorded in the ledger: $3.967273.
