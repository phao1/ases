# ASES experiment report

## Outcomes by group and task type

| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls | Max prompt (all calls) | Rejected calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | T1 | 4 | 100.0% | 0.001862 | 8.56 | 4.50 | 15878 | 0 |
| A | T2 | 12 | 75.0% | 0.002757 | 10.90 | 9.67 | 23338 | 0 |
| A | T3 | 4 | 100.0% | 0.003429 | 14.59 | 7.50 | 19725 | 0 |
| A | T4 | 4 | 50.0% | 0.071075 | 435.97 | 229.00 | 74999 | 0 |
| A | T6 | 3 | 100.0% | 0.084427 | 150.16 | 81.00 | 76648 | 0 |
| B | T1 | 4 | 100.0% | 0.001097 | 8.96 | 5.50 | 8952 | 0 |
| B | T2 | 12 | 83.3% | 0.002515 | 10.09 | 8.67 | 19198 | 0 |
| B | T3 | 4 | 100.0% | 0.003545 | 13.99 | 6.75 | 20757 | 0 |
| B | T4 | 4 | 50.0% | 0.065378 | 310.35 | 136.00 | 149659 | 0 |
| B | T6 | 5 | 60.0% | 0.080000 | 134.29 | 81.20 | 151558 | 0 |
| B0 | T2 | 12 | 100.0% | 0.000820 | 3.34 | 1.00 | 148073 | 0 |
| B0 | T6 | 7 | 100.0% | 0.011524 | 4.50 | 1.00 | 148120 | 0 |
| C | T1 | 4 | 100.0% | 0.000688 | 12.58 | 4.00 | 18253 | 0 |
| C | T2 | 12 | 100.0% | 0.001872 | 11.95 | 9.08 | 20258 | 0 |
| C | T3 | 4 | 100.0% | 0.003479 | 29.87 | 14.00 | 21494 | 0 |
| C | T4 | 4 | 100.0% | 0.002176 | 20.16 | 10.25 | 20218 | 0 |
| C | T6 | 12 | 100.0% | 0.016436 | 30.12 | 14.42 | 67517 | 0 |
| C1 | T1 | 4 | 100.0% | 0.000677 | 11.88 | 4.00 | 18223 | 0 |
| C1 | T2 | 12 | 100.0% | 0.001652 | 11.00 | 8.08 | 19565 | 0 |
| C1 | T3 | 4 | 100.0% | 0.003647 | 30.83 | 14.75 | 22706 | 0 |
| C1 | T4 | 4 | 100.0% | 0.002033 | 19.38 | 10.25 | 20170 | 0 |
| C1 | T6 | 12 | 0.0% | 0.008372 | 43.48 | 24.00 | 28756 | 0 |
| C1v1 | T1 | 4 | 100.0% | 0.001549 | 11.56 | 4.00 | 18220 | 0 |
| C1v1 | T2 | 12 | 91.7% | 0.001520 | 8.92 | 7.00 | 18919 | 0 |
| C1v1 | T3 | 4 | 75.0% | 0.005133 | 29.27 | 16.00 | 19305 | 0 |
| C1v1 | T4 | 4 | 75.0% | 0.005228 | 26.13 | 15.75 | 18952 | 0 |
| Cv1 | T1 | 4 | 100.0% | 0.001551 | 11.93 | 4.00 | 18234 | 0 |
| Cv1 | T2 | 12 | 100.0% | 0.001647 | 9.19 | 7.08 | 19180 | 0 |
| Cv1 | T3 | 4 | 75.0% | 0.005365 | 32.18 | 17.75 | 19358 | 0 |
| Cv1 | T4 | 4 | 50.0% | 0.006815 | 30.58 | 19.50 | 19299 | 0 |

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
| T2 | C vs C1 | 12 | 100% / 100% | 12 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | uninformative: both at ceiling |
| T2 | C1 vs B | 12 | 100% / 83% | 10 | 0 | 2 | 0 | +16.7 | [+0.0, +41.7] | 0.50 | non-inferior (ECC holds at this sample) |
| T2 | C1 vs A | 12 | 100% / 75% | 9 | 0 | 3 | 0 | +25.0 | [+0.0, +50.0] | 0.25 | non-inferior |
| T3 | C vs B | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C vs A | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | B vs A | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C vs C1 | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C1 vs B | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T3 | C1 vs A | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C vs B | 4 | 100% / 50% | 2 | 0 | 2 | 0 | +50.0 | [+0.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| T4 | C vs A | 4 | 100% / 50% | 2 | 0 | 2 | 0 | +50.0 | [+0.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| T4 | B vs A | 4 | 50% / 50% | 1 | 1 | 1 | 1 | +0.0 | [-75.0, +75.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C vs C1 | 4 | 100% / 100% | 4 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T4 | C1 vs B | 4 | 100% / 50% | 2 | 0 | 2 | 0 | +50.0 | [+0.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| T4 | C1 vs A | 4 | 100% / 50% | 2 | 0 | 2 | 0 | +50.0 | [+0.0, +100.0] | 0.50 | pilot (n<10): no verdict |
| T6 | C vs B | 5 | 100% / 60% | 3 | 0 | 2 | 0 | +40.0 | [+0.0, +80.0] | 0.50 | pilot (n<10): no verdict |
| T6 | C vs B0 | 7 | 100% / 100% | 7 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T6 | C vs A | 3 | 100% / 100% | 3 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T6 | B vs A | 3 | 67% / 100% | 2 | 0 | 0 | 1 | -33.3 | [-100.0, +0.0] | 1.00 | pilot (n<10): no verdict |
| T6 | C vs C1 | 12 | 100% / 0% | 0 | 0 | 12 | 0 | +100.0 | [+100.0, +100.0] | 0.00 | non-inferior |
| T6 | C1 vs B | 5 | 0% / 60% | 0 | 2 | 0 | 3 | -60.0 | [-100.0, -20.0] | 0.25 | pilot (n<10): no verdict |
| T6 | C1 vs A | 3 | 0% / 100% | 0 | 0 | 0 | 3 | -100.0 | [-100.0, -100.0] | 0.25 | pilot (n<10): no verdict |
| Overall | C vs B | 29 | 100% / 79% | 23 | 0 | 6 | 0 | +20.7 | [+6.9, +37.9] | 0.03 | non-inferior (ECC holds at this sample) |
| Overall | C vs B0 | 19 | 100% / 100% | 19 | 0 | 0 | 0 | +0.0 | [+0.0, +0.0] | 1.00 | uninformative: both at ceiling |
| Overall | C vs A | 27 | 100% / 81% | 22 | 0 | 5 | 0 | +18.5 | [+3.7, +33.3] | 0.06 | non-inferior |
| Overall | B vs A | 27 | 81% / 81% | 18 | 1 | 4 | 4 | +0.0 | [-22.2, +22.2] | 1.00 | inconclusive (CI crosses margin) |
| Overall | C vs C1 | 36 | 100% / 67% | 24 | 0 | 12 | 0 | +33.3 | [+19.4, +50.0] | 0.00 | non-inferior |
| Overall | C1 vs B | 29 | 83% / 79% | 20 | 2 | 4 | 3 | +3.4 | [-13.8, +20.7] | 1.00 | inconclusive (CI crosses margin) |
| Overall | C1 vs A | 27 | 89% / 81% | 19 | 0 | 5 | 3 | +7.4 | [-11.1, +29.6] | 0.73 | inconclusive (CI crosses margin) |

## Window compliance

| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |
| --- | ---: | ---: | ---: | --- |
| A | 100000 | 76733 | 0 | Within window |
| B | 200000 | 151632 | 0 | Within window |
| B0 | 200000 | 149560 | 0 | Within window |
| C | 100000 | 68695 | 0 | Within window |
| C1 | 100000 | 29005 | 0 | Within window |
| C1v1 | 100000 | 19461 | 0 | Within window |
| Cv1 | 100000 | 19543 | 0 | Within window |

Whole-repo input actually sent to B0: 148070–148120 tokens. Cross-window condition 100000 < input ≤ 200000: satisfied.

## Infrastructure errors

12 runs failed for provider-side reasons and are excluded from every table above (they are re-run on resume): B-s0-t6-m3-02-r0 (upstream 402), B-s0-t6-m3-03-r0 (upstream 402), B-s0-t6-m3-04-r0 (upstream 402), B-s0-t6-m5-01-r0 (upstream 402), B-s0-t6-m5-02-r0 (upstream 402), B-s0-t6-m5-03-r0 (upstream 402), B-s0-t6-m5-04-r0 (upstream 402), B0-s0-t6-m3-04-r0 (upstream 402), B0-s0-t6-m5-01-r0 (upstream 402), B0-s0-t6-m5-02-r0 (upstream 402), B0-s0-t6-m5-03-r0 (upstream 402), B0-s0-t6-m5-04-r0 (upstream 402)

## Cost

Total recorded in results: $1.923958.
Per-task cost ratio C/B: median 0.53, max 2.63 over 29 tasks.
Per-task cost ratio C/A: median 0.51, max 1.94 over 27 tasks.
Per-task cost ratio C1/B: median 0.56, max 2.13 over 29 tasks.
Total recorded in the ledger: $1.975443.
