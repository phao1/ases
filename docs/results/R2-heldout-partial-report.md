# ASES experiment report

## Outcomes by group and task type

| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls | Max prompt (all calls) | Rejected calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| B0 | T6 | 6 | 50.0% | 0.090516 | 22.55 | 1.00 | 740329 | 0 |
| C | T6 | 5 | 100.0% | 0.055006 | 52.93 | 22.00 | 135242 | 0 |

## Paired comparisons

Each task contributes its mean over repetitions. The paired bootstrap uses 2000 resamples of the common tasks. Non-inferiority margin ε = 3 pp. Comparisons with fewer than 10 paired tasks are pilots and get no verdict; a comparison where both groups are at floor or ceiling is uninformative. Both✓/Both✗/first-only/second-only count tasks (task mean ≥ 0.5 = success); p is the exact two-sided sign test on the discordant tasks.

| Scope | Comparison | Paired | Rates | Both✓ | Both✗ | First only | Second only | Δ (pp) | 95% CI (pp) | Sign p | Verdict |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |
| T6 | C vs B0 | 5 | 100% / 40% | 2 | 0 | 3 | 0 | +60.0 | [+20.0, +100.0] | 0.25 | pilot (n<10): no verdict |
| Overall | C vs B0 | 5 | 100% / 40% | 2 | 0 | 3 | 0 | +60.0 | [+20.0, +100.0] | 0.25 | pilot (n<10): no verdict |

## Window compliance

| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |
| --- | ---: | ---: | ---: | --- |
| B0 | 1000000 | 748521 | 0 | Within window |
| C | 200000 | 136044 | 0 | Within window |

Whole-repo input actually sent to B0: 740322–740329 tokens. Cross-window condition 200000 < input ≤ 1000000: satisfied.

## Infrastructure errors

13 runs failed for provider-side reasons and are excluded from every table above (they are re-run on resume): B0-s0-t6-m3-03-r0 (upstream 402), B0-s0-t6-m3-04-r0 (upstream 402), B0-s0-t6-m5-01-r0 (upstream 402), B0-s0-t6-m5-02-r0 (upstream 402), B0-s0-t6-m5-03-r0 (upstream 402), B0-s0-t6-m5-04-r0 (upstream 402), C-s0-t6-m3-02-r0 (upstream 402), C-s0-t6-m3-03-r0 (upstream 402), C-s0-t6-m3-04-r0 (upstream 402), C-s0-t6-m5-01-r0 (upstream 402), C-s0-t6-m5-02-r0 (upstream 402), C-s0-t6-m5-03-r0 (upstream 402), C-s0-t6-m5-04-r0 (upstream 402)

## Cost

Total recorded in results: $0.818128.
Total recorded in the ledger: $0.820863.
