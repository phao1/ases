# Codex task 31b — merge `main` into `codex/31`

The worktree contains an in-progress `git merge main` (main brings Task 24: portal batches with `retry_infra`/`run_ids`/`stop_scheduling`/`omit_paths`/`complete_records`/`suites`; Task 29: `recursive`/`resolve` technique switches, `Techniques.to_dict`, `for_run`; Task 30: `split`). Specs: `.codex/tasks/{24,24b,29,30,31}*.md`.
Resolve the conflicts in `src/ases/bench/cli_run.py`, `src/ases/bench/runners.py`, `src/ases/cli.py` keeping **all** behaviour of both sides, and fix the semantic conflicts:
- `_completed`: one loop over `complete_records(stream, repair_tail=True)` with the plan check, the techniques check, `retry_infra`, the legacy-infra index rule, and the "last record wins" `ids.discard` on a later infra row (but with `retry_infra=False` an infra row counts as done).
- `infra_error`: one coherent rule for 429 (main: only `rate_limited` entries; formal: any upstream 429 that is not our own budget refusal).
- `whole_repo_prompt` must honour `ctx.omit_paths` if `prepare_workdir`/B0 on main does.
- Formal freeze: `recursive` and `resolve` must be frozen as explicit on/off like every other switch (auto → "off" unless chosen with `--tech`; `resolve`/`recursive` "on" only where valid: group C; C1 and B/B0 "off"). `load_frozen` refuses a protocol that lacks them or has "auto". Rows saved through `to_dict` must compare equal to the frozen value in the integrity gate and on resume. `ases formal init --tech recursive=on,resolve=on,protocol=v2` must work end to end in the fake run test.
- `set_run_caps`: frozen caps win; otherwise main's rule.
- portal batches keep working (they call `run_many` without a plan).
Run the complete test suite until it passes; ecc-v1 files stay byte-identical. Remove all conflict markers. Do not commit, do not abort the merge.
