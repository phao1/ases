# Codex task 05 — T6 "global audit" tasks (evidence spread over the whole repository)

Read `AGENTS.md`, `docs/02-端到端设计.md` §4 and the existing code in `src/ases/bench/` first.

## Why
The pilot showed that T2/T3/T4 need < 10K tokens of evidence (chain steps are a few lines; the rest
is filler), so a 100K agent with grep/read solves them as well as a 200K one. T6 makes the
*necessary* evidence the whole repository: the agent must inspect essentially every helper.

## What to build
1. `src/ases/bench/synth/_filler.py`: a deterministic mutation catalogue for the five filler templates
   (`_totals`, `_validator`, `_formatter`, `_limits`, `_quantities`). For each template, at least 3
   *different* semantic mutations that make the implementation contradict its docstring while keeping
   the code syntactically valid, importable and plausible-looking (e.g. `divmod(abs(amount_cents), 100)`
   → `divmod(amount_cents, 100)`; `max(0, self.limit_cents - reserved_cents)` → `max(0, reserved_cents - self.limit_cents)`;
   `if quantity > 0` → `if quantity >= 0`; `subtotal += quantity * unit_price` → `subtotal += unit_price`;
   `3 <= len(compact)` → `3 < len(compact)` …). Mutations must be single-occurrence replacements inside
   the chosen function/class (reuse the `patch` mechanism: `{"file","old","new"}` with `old` unique in the file —
   include enough surrounding text, e.g. the `def`/`class` line, to make `old` unique).
   Every mutation must be *behaviour-changing*: provide for each one an input on which the mutated
   function differs from the original, and verify it by executing both versions (like `_EXECUTE_CASES` does).
2. `src/ases/bench/synth/tasks.py`: `_audit_tasks(seed, tokens, project, rng) -> list[Task]` producing
   **12** tasks `s0-t6-m{M}-{NN}` with M ∈ {1, 3, 5} violations (4 tasks each). Violations of one task are
   in helpers from **distinct modules**, spread over the module list (not clustered), never in helpers
   covered by `tests/test_visible.py` or by T1 tasks, never in chain functions. Each task = one
   `meta["patch"]` list (applied by `prepare_workdir`, which already supports several patches),
   `type="T6"`, `tools_mode="readonly"`, `k=M`, `answer=None`, and `meta["violations"]` = sorted list of
   qualified names relative to the package, e.g. `"risk.format_daily_exposure_line"` or, for a method of a
   class, the class name `"tax.WeeklyTaxRecordLimit"`.
   Prompt (exactly this idea, wording may be polished):
   "Some helper functions or classes in package `shop` (the filler helpers such as `format_*_line`,
   `validate_*_reference`, `collect_*_quantities`, `summarize_*`, `*Limit` classes) were changed so that
   their implementation no longer matches their docstring / the behaviour of their identical siblings.
   You cannot execute code. Find all of them. Finish with a final line
   `ANSWER=<comma-separated list of module.name>` (for a class, give `module.ClassName`)."
   Add them in `make_tasks` **after** the existing 24 tasks (so the existing ids, order and bytes of the first
   24 lines stay identical — a test must assert that the first 24 tasks are unchanged for seed 1001 at 42000 tokens).
   The rng used for T6 must be a separate `Random(seed * 7919 + 6)` so the other tasks are unaffected.
3. `src/ases/bench/schema.py`: allow `"T6"` in `TaskType`.
4. `src/ases/bench/grade.py`: T6 grading — parse the last `ANSWER=` line (the rest of that line), split on
   commas / whitespace / brackets / quotes, drop a leading `shop.`, compare **as a set** with
   `meta["violations"]`. Success iff the sets are equal. Detail string reports precision/recall/F1 and the
   missed and extra names. Do not change T1–T4 grading.
5. `src/ases/bench/runners.py`: T6 is read-only like T2 (use the same READ suffix but asking for the list
   format; B0 must also run T6 — whole repo + question in one call). Make sure `B0` is not skipped for T6.
6. `src/ases/bench/report.py`: B0 comparisons apply to T2 **and** T6.
7. Orchestrator (`src/ases/core/orchestrator.py`): T6 goes through `solve_qa`. Its `answer` action must accept
   a list or string value and render `ANSWER=a, b, c`. Add to the QA tool guidance one sentence:
   "For questions about the whole repository (find all X), use ask_region on every region and merge the
   answers, then verify each candidate with read_symbol before answering." — but only in the multi-agent
   prompt (C), not in the C1 prompt (C1 has no ask_region).
8. Regenerate both dev sets: `bench/data/s0/dev.jsonl` (seed 1001, 42000) and `bench/data/s0-180k/dev.jsonl`
   (seed 1001, 180000) — now 36 tasks each; the first 24 lines must be byte-identical to the current files.

## Tests (hermetic)
- Each mutation is behaviour-changing (executed check), `old` is unique, the patched repo imports and the
  visible tests still pass.
- Violations are in distinct modules, not in visible/T1/chain helpers; deterministic across runs.
- Grader: exact set → success; missing / extra / formatting variants (`shop.` prefix, brackets, quotes,
  newlines inside the list) handled; T2 behaviour unchanged.
- First 24 tasks unchanged (compare against the committed `bench/data/s0/dev.jsonl` first 24 lines).
- Runner: B0 runs for T6 (stub LLM), report includes `C vs B0` for T6.

Use `/home/ubuntu/projects/ases/.venv/bin/python -m pytest`. Do not commit. Do not call real LLMs.
Report what you changed and any deviation.
