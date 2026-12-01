# Codex task 04 — experiment runners (A/B/B0/C), ECC report, CLI wiring

Read `AGENTS.md`, `docs/02-端到端设计.md` §4.3–4.4. Builds on merged modules: `ases.ledger`, `ases.tokens`, `ases.gateway.{proxy,client}`, `ases.agents.pi`, `ases.bench.{schema,grade}`, `ases.bench.synth.tasks` (`prepare_workdir`), `ases.cli` (subcommand registration). Do not change their public behaviour; small additive changes are fine.

## 1. `src/ases/bench/runners.py`
```python
@dataclass
class RunContext:
    exp_dir: Path            # runs/<exp>
    ledger: Ledger
    llm: LLMClient           # ProxyClient in real runs, FakeClient in tests
    pi: PiRunner | None      # None in tests (use a stub object with .run)
    small_window: int = 100000
    big_window: int = 200000
    port: int = 18080
def run_one(group: str, task: Task, ctx: RunContext, *, rep: int = 0) -> RunResult
def run_many(groups: list[str], tasks: list[Task], ctx: RunContext, *, reps: int = 1,
             concurrency: int = 2, budget_usd: float = 10.0, results_path: Path) -> list[RunResult]
```
- `run_id = f"{group}-{task.id}-r{rep}"`; workdir `exp_dir/work/<run_id>` via `prepare_workdir(task, workdir)`.
- Standard prompt suffix for all groups: T2 → "Reply with your reasoning briefly, then a final line ANSWER=<integer>."; edit tasks → "When finished, reply with a one-paragraph summary of the change."
- **A**: `pi.run(workdir, prompt, scaled(small_window, tools="read,grep,find,ls" if task.tools_mode=="readonly" else None), run_id=run_id)`.
- **B**: same with `scaled(big_window, ...)`.
- **B0** (T2 only; other types → skip, no result row): build one message containing every file under `shop/` (sorted, each prefixed by `### <relpath>`), then the question + suffix; single `llm.chat(..., run_id=run_id, window=big_window, max_tokens=2000)`. If the estimated prompt exceeds `big_window - 2000`, record `error="repo exceeds window"`, success=False.
- **C**: `from ases.core.orchestrator import solve` → `solve(task, workdir, llm=ctx.llm, pi=ctx.pi, run_id=run_id, window=small_window) -> SolveOutcome(answer_text: str, meta: dict)`. If the import fails (module not merged yet), record `error="C not available"`.
- After running: `success, detail = grade(task, answer_text, workdir)`; metrics from `ledger.summary(run_id)` (`n_calls, cost_usd, max_prompt_tokens, rejected`); `secs` wall time; store `detail` (≤ 500 chars) in `meta.grade_detail`. Exceptions → success=False with `error=repr(exc)[:500]`.
- `run_many`: thread pool; **resume** — skip run_ids already present in `results_path`; append each result as one JSONL line immediately (lock); before starting each run, stop scheduling new runs if `ledger.total_cost() >= budget_usd` (log it). Clean each workdir after grading with `ases.agents.pi.cleanup` unless `keep_workdirs=True`.

## 2. `src/ases/bench/report.py`
`build_report(tasks, results, *, eps: float = 0.03, seed: int = 0, n_boot: int = 2000) -> str` (Markdown):
- Table group × task type: n, success rate, mean cost, mean secs, mean calls, max prompt tokens (max over runs), rejected calls (sum).
- Per type and overall: paired bootstrap (resample tasks with replacement; per task average over reps) 95% CI of success-rate difference for C−B, C−B0 (T2 only), C−A, B−A. ECC verdict line: "C vs B: ECC holds" iff CI lower bound ≥ −eps; otherwise "not established"/"fails" (state which).
- Window compliance section: per group, max prompt tokens vs the group's window; flag any group whose accepted max exceeds its window.
- Total cost from results and from ledger if provided.
`write_report(exp_dir)` reads `exp_dir/results.jsonl`, the tasks file recorded in `exp_dir/exp.json`, writes `exp_dir/report.md`.

## 3. CLI wiring (`src/ases/cli.py`)
- Register `ases.bench.cli_bench.register` (gen-repo, gen-tasks).
- `run --tasks bench/data/s0/dev.jsonl --groups A,B,B0,C --exp runs/<name> [--reps 1] [--concurrency 2] [--budget 10] [--only-types T2,T3] [--only-ids ...] [--limit N] [--env-file .env]`: writes `exp.json` (args + git commit hash), starts the gateway proxy **in-process** on a free port (thread, key from env file, ledger `exp_dir/ledger.jsonl`, budget) unless `--proxy-port` is given, builds `ProxyClient(port=...)` and `PiRunner(port=...)` (add a `port` field/param to PiRunner if it lacks one), then `run_many`, then `write_report`.
- `report --exp runs/<name>`.

## Tests (hermetic)
- `tests/test_runners.py`: with a tiny generated repo (8000 tokens) and 2–3 tasks: stub PiRunner that writes a canned answer / applies the reference patch; FakeClient for B0 and C (monkeypatch `ases.core.orchestrator.solve` with a stub module if absent); verify RunResult fields, resume skips, budget stop, B0 skips non-T2, B0 window overflow error.
- `tests/test_report.py`: synthetic results → table numbers, bootstrap CI deterministic with seed, ECC verdict logic, window-compliance flag.
- `tests/test_cli.py`: argument parsing for run/report (no execution of real runs).

Do not commit. Run the full suite and report.
