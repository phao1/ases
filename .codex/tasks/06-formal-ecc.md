# Codex task 06 — formal ECC protocol: frozen protocol file, multi-seed formal report, runner script

Read `AGENTS.md`, `docs/02-端到端设计.md` §4.3–§4.4 and `src/ases/bench/{report,runners,cli_run,schema}.py` first.
Reuse existing helpers (`_sign_test`, latest-row-per-run_id logic, infra exclusion, window-compliance and
cross-window logic) instead of duplicating them; refactor them into importable functions if needed, but the
existing `ases report` output for a single experiment must stay byte-identical (existing tests must pass unchanged).

## Why
Current results are "non-inferior at this sample" (one dev seed, one repetition). §4.4 requires a formal
acceptance: a protocol frozen *before* the run, ≥ 3 independent seeds (repositories), repetitions, and a
pre-registered decision rule. This task builds the machinery. It makes **no API calls** and must not
generate or read any formal task set (those are produced later by the architect, outside your worktree).

## 1. `bench/protocols/ecc-v1.json` (create exactly this content; the architect may later fill the empty fields)
```json
{
  "name": "ecc-v1",
  "small_window": 200000,
  "big_window": 1000000,
  "repo_tokens": 900000,
  "seeds": [4004, 5005, 6006],
  "task_types": ["T2", "T6"],
  "reps": 2,
  "groups": ["C", "B", "B0", "C1"],
  "primary": [["C", "B"], ["C", "B0"]],
  "secondary": [["C", "C1"], ["C1", "B"]],
  "epsilon": 0.03,
  "confidence": 0.95,
  "n_boot": 10000,
  "bootstrap_seed": 20261202,
  "min_pairs": 30,
  "max_infra_fraction": 0.05,
  "budget_usd": 18.0,
  "task_sha256": {},
  "code_commit": ""
}
```

## 2. `src/ases/bench/protocol.py`
- `@dataclass(frozen=True) class Protocol` with the fields above (lists → tuples), `path`, and `sha256`
  (of the file bytes).
- `load_protocol(path: Path) -> Protocol` validating: windows `0 < small < big`, ≥ 3 distinct seeds,
  `reps ≥ 1`, every primary/secondary group in `groups`, `0 < epsilon < 0.5`, `0.5 < confidence < 1`,
  `n_boot ≥ 1000`, `min_pairs ≥ 10`, `0 ≤ max_infra_fraction < 1`, task types ⊂ schema task types.
  Raise `ValueError` with a clear message otherwise.
- `exp_dir(root: Path, seed: int) -> Path` = `root / f"seed-{seed}"`.

## 3. `src/ases/bench/formal.py` — `formal_report(protocol, root: Path) -> str` (pure given the files)
Inputs per seed `s`: `root/seed-<s>/{tasks.jsonl, results.jsonl, ledger.jsonl}` (tasks.jsonl is the task file
used for that seed; results/ledger as written by `ases run`). Use the latest row per run_id; rows whose
error starts with `infra:` are excluded and counted.

Units and analysis (pre-registered — implement exactly):
- Keep only tasks whose type is in `task_types`. A *unit* is (seed, task_id). For group g, unit score =
  mean success over its valid repetitions. A unit is in a comparison (X, Y) if both X and Y have ≥ 1 valid row.
- Δ = mean over units of (score_X − score_Y).
- **Stratified paired bootstrap**: strata = (seed, task type); each resample draws, within every stratum,
  as many units as it has, with replacement; statistic = mean Δ over all drawn units. `n_boot` resamples,
  `random.Random(bootstrap_seed)`, percentile interval at `confidence` (two-sided; its lower bound is the
  one-sided (1+confidence)/2 bound). Deterministic and independent of dict ordering (sort strata and units).
- Exact sign test on discordant units (unit success = score ≥ 0.5), reuse `_sign_test`.
- Per comparison verdict: `< min_pairs` units → "insufficient pairs"; both groups at 0% or both at 100% →
  "uninformative"; lower ≥ −ε → "non-inferior"; upper < −ε → "inferior"; else "inconclusive".
- **Validity gates** (each reported PASS/FAIL with the numbers):
  1. completeness: for every seed × in-scope task × group × rep there is a row (valid or infra) —
     list missing cells (up to 20) with the count;
  2. infra fraction ≤ `max_infra_fraction` (infra rows / expected cells);
  3. window compliance: every row's `meta.max_delivered_tokens` ≤ its window (small for C/C1/A, big for B/B0),
     and zero unmetered calls (reuse the existing logic);
  4. cross-window per seed: B0's whole-repo prompt satisfies `small < prompt ≤ big`;
  5. protocol integrity: for every seed with an entry in `task_sha256`, the sha256 of
     `root/seed-<s>/tasks.jsonl` equals it; if `code_commit` is non-empty, every valid row's
     `meta.git_commit` (strip a `+dirty` suffix → that is a FAIL) equals `code_commit`.
- **Final decision line** (intersection–union test, no multiplicity correction needed):
  `ECC (protocol ecc-v1, 200000 → 1000000): ACCEPTED` iff every gate passes and every primary comparison is
  "non-inferior"; `REJECTED` iff every gate passes and any primary comparison is "inferior";
  otherwise `NOT DECIDED` with the reasons.
- Sections: header (protocol name + sha256 + root), decision, gates, primary table, secondary table,
  breakdowns (per seed and per task type, Δ and CI per primary comparison, the same bootstrap restricted to
  the subset), success-rate table (group × seed × type), cost (total and median per-unit cost per group,
  median C/B and C/B0 per-unit cost ratios), and the list of excluded infra rows.

## 4. CLI
`python -m ases formal-report --protocol bench/protocols/ecc-v1.json --root runs/formal` prints the report
and writes it to `root/formal-report.md`. Register it like the other subcommands in `src/ases/cli.py`.

## 5. `scripts/formal_ecc.sh` (bash, `set -euo pipefail`; no API calls happen until step c)
Usage: `scripts/formal_ecc.sh [--protocol P] [--root R] [--dry-run]`.
a. Read fields from the protocol with the venv python. Refuse to run if `code_commit` is empty, or if
   `git diff --quiet <code_commit> HEAD -- src` fails, or `src/` has uncommitted changes (frozen code).
b. For each seed: if `R/seed-<s>/tasks.jsonl` is missing, generate it with
   `python -m ases gen-tasks --seed <s> --tokens <repo_tokens> --out R/seed-<s>/tasks.jsonl --work R/seed-<s>/gen`;
   then verify its sha256 against `task_sha256` (refuse on mismatch; if the protocol has no entry, refuse
   and print the sha256 so it can be frozen).
c. Unless `--dry-run`: for each seed run
   `ASES_SMALL_WINDOW=<small> ASES_BIG_WINDOW=<big> ASES_C_RUN_USD=0.6 ASES_C_RUN_CALLS=100 python -m ases run
   --tasks R/seed-<s>/tasks.jsonl --groups <groups> --only-types <types> --reps <reps> --exp R/seed-<s>
   --budget <per-seed share = budget_usd / n_seeds> --concurrency 2` (**no** `--allow-code-change`), and finally
   `python -m ases formal-report ...`. Check `gen-tasks` / `run` flags in `cli.py` / `cli_run.py`; if
   `--only-types` accepts a comma list use it, otherwise adapt. Re-running the script resumes (the runner skips
   completed rows and re-runs infra rows).

## 6. Tests (`tests/test_formal.py`, hermetic, synthetic files in tmp dirs)
- protocol validation (good file loads; each bad field raises);
- bootstrap determinism (same inputs → identical report text) and stratification (a stratum with one unit
  always contributes that unit);
- verdicts: a constructed dataset that is ACCEPTED, one REJECTED, one NOT DECIDED by each gate
  (missing cell, too many infra rows, window violation, cross-window violation, sha mismatch, dirty commit);
- infra rows excluded from scores but counted;
- the existing single-experiment report is unchanged (existing tests).
- `bash -n scripts/formal_ecc.sh` passes and `--dry-run` with an empty `code_commit` exits non-zero with a
  clear message (run it via subprocess in a temp copy only if cheap; otherwise test the protocol-reading helper).

## 7. Docs
Add a short §4.5 "正式验收协议 ecc-v1" to `docs/02-端到端设计.md` (Chinese, concise): the fields above,
the unit/analysis/gates/decision rule, and that the protocol file + task sha256 + code commit are frozen
before any formal run. Do not touch docs/00, docs/01, docs/03, docs/05.

When done: full test suite passes; summarize changes and any deviation.
