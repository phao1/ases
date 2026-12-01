# Codex task 02 — SynthShop benchmark: repo generator, task generator, grader

Read `AGENTS.md` and `docs/02-端到端设计.md` §4 first. Use the existing contracts in `src/ases/bench/schema.py` (Task, RunResult, write_jsonl, read_tasks) unchanged.

## Goal
A deterministic generator of a realistic-looking, contamination-free Python codebase ("SynthShop") whose behaviour is known exactly, plus tasks with ground truth. Agents will be asked to answer questions by *reading* the code (no execution) or to fix/modify it (graded by hidden tests).

## Deliverables
### 1. `src/ases/bench/synth/generator.py`
`generate(seed: int, target_tokens: int, out_dir: Path) -> RepoMeta` (RepoMeta is a dataclass you define with `to_dict()`; also write it to `out_dir/.synth_meta.json`).
- Output layout: `out_dir/shop/__init__.py`, `shop/context.py` (a `@dataclass Context` with fields like `tier: str`, `region: str`, `qty: int`, `sku: str`, `channel: str`, `day: int`), `shop/config.py` (shared tables/constants), ~12–30 domain modules picked from a pool (catalog, pricing, discounts, tax, shipping, inventory, orders, payments, loyalty, fraud, fees, currency, regions, promotions, returns, audit, reports, users, warehouse, invoicing, subscriptions, coupons, risk, settlement, ledgerbook, compliance, routing, packaging, rewards, billing…), plus `tests/test_visible.py`.
- **Chains**: generate ~14 chains with lengths K in {2,3,4,5,6,7,8}. A chain is an entry function plus K step functions in K *distinct* modules: `entry(amount: int, ctx: Context) -> int` calls step1, step1 calls step2, … Each step applies one deterministic **integer** transformation, chosen from a small grammar, e.g.:
  - `amount = amount * RATE // 100` (RATE constant defined in this module, or in `config`, or imported from another module)
  - `if ctx.tier == "gold": amount -= GOLD_OFF` / `elif ctx.region in EU_REGIONS: ...`
  - table lookup: `amount += SURCHARGE_BY_REGION.get(ctx.region, DEFAULT_SURCHARGE)`
  - `amount = max(amount, FLOOR)` / `amount += ctx.qty * PER_UNIT`
  Steps call the next step via an imported module (`from shop import tax` → `tax.apply_vat(amount, ctx)`), so the trace crosses files.
- **Distractors**: the same constant names appear in other modules with *different* values (e.g. `RATE` in 3 modules); near-duplicate function names in other modules (`apply_vat` vs `apply_vat_legacy`) that are never called on the chain.
- **Filler** to reach `target_tokens` (estimate tokens as `len(text)/3.2`, within ±10% of the target): realistic helpers — validators, formatters, small classes with methods, dataclasses, docstrings, type hints, simple loops. Filler may call other filler functions. Filler must be importable and side-effect free.
- **Visible tests** `tests/test_visible.py`: for each chain entry, `assert entry(amount, Context(...)) == expected` for 1–2 fixed inputs (expected computed by the generator), plus a few filler-function tests (used by T1 tasks). Must pass with `python -m pytest -q` run from `out_dir`.
- `RepoMeta` includes: seed, target_tokens, actual_tokens, files {relpath: est_tokens}, chains [{id, k, entry: "module.func", steps: ["module.func", ...], files: [...]}], filler_tests [{test_name, target: "module.func"}].
- Determinism: same (seed, target_tokens) → byte-identical tree. Use `random.Random(seed)` only.

### 2. `src/ases/bench/synth/tasks.py`
`make_tasks(seed: int, target_tokens: int, work_dir: Path) -> list[Task]` producing the S0 set (24 tasks; ids like `s0-t2-k4-01`):
- **T2 ×12** (K=2,4,6,8 × 3, tools_mode="readonly"): prompt: "In the repository in the current directory (package `shop`), consider calling `shop.<module>.<entry>(amount=<A>, ctx=Context(<fields>))` … You cannot execute code; determine the result by reading the source. Finish with a final line `ANSWER=<integer>`." Answer = ground truth obtained by **actually executing** the generated code in a subprocess (and assert it equals the generator's own simulation). Choose inputs that exercise at least one conditional branch.
- **T1 ×4** (tools_mode="full"): inject a single-line bug into a filler function covered by a visible test (wrong operator / off-by-one / wrong constant). `meta.patch`: list of `{file, old, new}` applied to the clean repo to create the task's starting state; `meta.reference_patch` reverts it. Hidden tests: the original visible assertion plus 2 extra assertions on the same function.
- **T4 ×4** (K≥4, full): inject a bug into a step at position ≥ K/2 of a chain (change an operator, a constant reference to a distractor constant from another module, or a branch condition). The visible entry test fails. Hidden tests: 3 different inputs on the entry + 1 direct test of the buggy step. `meta` includes `patch`, `reference_patch`, `chain`, `bug_symbol`.
- **T3 ×4** (K≥3, full): cross-module feature: "Add a keyword-only parameter `promo: str | None = None` to `<entry>`, pass it down the call chain to `<step at position ≥ K/2>`; when `promo == "<CODE>"` that step must subtract <N> from `amount` right before returning (otherwise behaviour unchanged). All existing tests must keep passing." Hidden tests: entry with/without promo for 2 inputs. `meta.reference_patch` implements it (may be a list of file replacements).
- Prompts for T1/T3/T4 end with: "Edit the code in place. Keep all tests in `tests/` passing."
- Every task: `repo_seed=seed`, `repo_tokens=target_tokens`, `k`, `meta.chain` where relevant.
- `prepare_workdir(task: Task, dest: Path) -> Path`: regenerate the clean repo for (seed, tokens) into `dest` (cache the clean tree under `work_dir/repos/<seed>-<tokens>/` and copy), then apply `meta.patch`. Hidden tests are NOT copied.

### 3. `src/ases/bench/grade.py`
`grade(task: Task, answer_text: str, workdir: Path) -> tuple[bool, str]`
- T2: parse the **last** `ANSWER=` integer (allow spaces, optional sign, ignore commas/underscores); success iff equal.
- T1/T3/T4: write hidden tests to `workdir/tests/_hidden/` (with `__init__.py` if needed), run `sys.executable -m pytest -q -p no:cacheprovider tests` (all tests: visible + hidden) with a 180 s timeout from `workdir`; success iff exit code 0. Return a short detail string (tail of output). Remove `tests/_hidden` afterwards.

### 4. CLI hook
`src/ases/bench/cli_bench.py` with `register(subparsers)` adding: `gen-repo --seed --tokens --out` and `gen-tasks --seed --tokens --out bench/data/s0/dev.jsonl --work runs/work`. (Wiring into `ases/cli.py` is done separately — just expose `register`.)

### 5. Generate the dev set
Run `gen-tasks` with seed 1001 and tokens 42000 and commit-ready output at `bench/data/s0/dev.jsonl` (do not create any heldout file).

## Tests (must pass, hermetic, keep total runtime < 60 s)
- `tests/test_synth_generator.py`: determinism (two generations identical), size within ±10% for 42000 and 8000 tokens, package importable, visible tests pass (subprocess pytest), chains have K distinct modules, distractor constants exist.
- `tests/test_synth_tasks.py`: 24 tasks with the right type/K mix; T2 answers equal execution results; for T1/T4: patched repo fails visible tests, and patched+reference_patch passes visible+hidden; for T3: clean repo fails hidden tests, reference passes all.
- `tests/test_grade.py`: T2 parsing (last ANSWER wins, commas, negatives, missing → fail); edit-task grading positive (reference applied) and negative (bug left).

Use a small size (e.g. 8000 tokens) in tests where possible for speed. Do not commit.
