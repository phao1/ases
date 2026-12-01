# ASES experiment report

## Outcomes by group and task type

| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls | Max prompt (all calls) | Rejected calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | T1 | 4 | 100.0% | 0.001862 | 8.56 | 4.50 | 15878 | 0 |
| A | T2 | 12 | 75.0% | 0.002757 | 10.90 | 9.67 | 23338 | 0 |
| A | T3 | 4 | 100.0% | 0.003429 | 14.59 | 7.50 | 19725 | 0 |
| A | T4 | 4 | 50.0% | 0.071075 | 435.97 | 229.00 | 74999 | 0 |
| B | T1 | 4 | 100.0% | 0.001097 | 8.96 | 5.50 | 8952 | 0 |
| B | T2 | 12 | 83.3% | 0.002515 | 10.09 | 8.67 | 19198 | 0 |
| B | T3 | 4 | 100.0% | 0.003545 | 13.99 | 6.75 | 20757 | 0 |
| B | T4 | 4 | 50.0% | 0.065378 | 310.35 | 136.00 | 149659 | 0 |
| B0 | T2 | 12 | 100.0% | 0.000820 | 3.34 | 1.00 | 148073 | 0 |
| C | T1 | 4 | 100.0% | 0.001551 | 11.93 | 4.00 | 18234 | 0 |
| C | T2 | 12 | 100.0% | 0.001647 | 9.19 | 7.08 | 19180 | 0 |
| C | T3 | 4 | 75.0% | 0.005365 | 32.18 | 17.75 | 19358 | 0 |
| C | T4 | 4 | 50.0% | 0.006815 | 30.58 | 19.50 | 19299 | 0 |
| C1 | T1 | 4 | 100.0% | 0.001549 | 11.56 | 4.00 | 18220 | 0 |
| C1 | T2 | 12 | 91.7% | 0.001520 | 8.92 | 7.00 | 18919 | 0 |
| C1 | T3 | 4 | 75.0% | 0.005133 | 29.27 | 16.00 | 19305 | 0 |
| C1 | T4 | 4 | 75.0% | 0.005228 | 26.13 | 15.75 | 18952 | 0 |

## Paired comparisons

Each task contributes its mean over repetitions. The paired bootstrap uses 2000 resamples of the common tasks. Non-inferiority margin ε = 3 pp. Comparisons with fewer than 10 paired tasks are pilots and get no verdict; a comparison where both groups are at floor or ceiling is uninformative. Both✓/Both✗/first-only/second-only count tasks (task mean ≥ 0.5 = success); p is the exact two-sided sign test on the discordant tasks.

| Scope | Comparison | Paired | Rates | Both✓ | Both✗ | First only | Second only | Δ (pp) | 95% CI (pp) | Sign p | Verdict |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |
| T1 | C vs B | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T1 | C vs A | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T1 | B vs A | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T1 | C vs C1 | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T1 | C1 vs B | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T1 | C1 vs A | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T2 | C vs B | 12 | 100% / 83% | 10 | 0 | 2 | 0 | +16.7 | [+0.0, +41.7] | 0.50 | non-inferior (ECC holds at this sample) |
| T2 | C vs B0 | 12 | 100% / 100% | 12 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | uninformative: both at ceiling |
| T2 | C vs A | 12 | 100% / 75% | 9 | 0 | 3 | 0 | +25.0 | [+0.0, +50.0] | 0.25 | non-inferior |
| T2 | B vs A | 12 | 83% / 75% | 7 | 0 | 3 | 2 | +8.3 | [-25.0, +41.7] | 1.00 | inconclusive (CI crosses margin) |
| T2 | C vs C1 | 12 | 100% / 92% | 11 | 0 | 1 | 0 | +8.3 | [+0.0, +25.0] | 1.00 | non-inferior |
| T2 | C1 vs B | 12 | 92% / 83% | 9 | 0 | 2 | 1 | +8.3 | [-16.7, +33.3] | 1.00 | inconclusive (CI crosses margin) |
| T2 | C1 vs A | 12 | 92% / 75% | 8 | 0 | 3 | 1 | +16.7 | [-16.7, +50.0] | 0.62 | inconclusive (CI crosses margin) |
| T3 | C vs B | 4 | 75% / 100% | 3 | 0 | 0 | 1 | -25.0 | [-75.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C vs A | 4 | 75% / 100% | 3 | 0 | 0 | 1 | -25.0 | [-75.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | B vs A | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C vs C1 | 4 | 75% / 75% | 3 | 1 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C1 vs B | 4 | 75% / 100% | 3 | 0 | 0 | 1 | -25.0 | [-75.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C1 vs A | 4 | 75% / 100% | 3 | 0 | 0 | 1 | -25.0 | [-75.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C vs B | 4 | 50% / 50% | 2 | 2 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C vs A | 4 | 50% / 50% | 1 | 1 | 1 | 1 | +0.0 | [-75.0, +75.0] | 1.00 | pilot (n<10): no verdict |
| T4 | B vs A | 4 | 50% / 50% | 1 | 1 | 1 | 1 | +0.0 | [-75.0, +75.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C vs C1 | 4 | 50% / 75% | 2 | 1 | 0 | 1 | -25.0 | [-75.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C1 vs B | 4 | 75% / 50% | 2 | 1 | 1 | 0 | +25.0 | [+0.0, +75.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C1 vs A | 4 | 75% / 50% | 2 | 1 | 1 | 0 | +25.0 | [+0.0, +75.0] | 1.00 | pilot (n<10): no verdict |
| Overall | C vs B | 24 | 88% / 83% | 19 | 2 | 2 | 1 | +4.2 | [-8.3, +16.7] | 1.00 | inconclusive (CI crosses margin) |
| Overall | C vs B0 | 12 | 100% / 100% | 12 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | uninformative: both at ceiling |
| Overall | C vs A | 24 | 88% / 79% | 17 | 1 | 4 | 2 | +8.3 | [-8.3, +29.2] | 0.69 | inconclusive (CI crosses margin) |
| Overall | B vs A | 24 | 83% / 79% | 16 | 1 | 4 | 3 | +4.2 | [-16.7, +25.0] | 1.00 | inconclusive (CI crosses margin) |
| Overall | C vs C1 | 24 | 88% / 88% | 20 | 2 | 1 | 1 | +0.0 | [-12.5, +12.5] | 1.00 | inconclusive (CI crosses margin) |
| Overall | C1 vs B | 24 | 88% / 83% | 18 | 1 | 3 | 2 | +4.2 | [-12.5, +20.8] | 1.00 | inconclusive (CI crosses margin) |
| Overall | C1 vs A | 24 | 88% / 79% | 17 | 1 | 4 | 2 | +8.3 | [-12.5, +29.2] | 0.69 | inconclusive (CI crosses margin) |

## Window compliance

| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |
| --- | ---: | ---: | ---: | --- |
| A | 100000 | 75102 | 0 | Within window |
| B | 200000 | 149745 | 0 | Within window |
| B0 | 200000 | 149011 | 0 | Within window |
| C | 100000 | 19543 | 0 | Within window |
| C1 | 100000 | 19461 | 0 | Within window |

Whole-repo input actually sent to B0: 148070–148073 tokens. Cross-window condition 100000 < input ≤ 200000: satisfied.

## Cost

Total recorded in results: $0.799228.
Per-task cost ratio C/B: median 0.75, max 4.51 over 24 tasks.
Per-task cost ratio C/A: median 0.68, max 2.33 over 24 tasks.
Per-task cost ratio C1/B: median 0.71, max 4.53 over 24 tasks.
Total recorded in the ledger: $0.799228.
