# Codex task 09 — S1 real-repository task set (docutils 0.21.2): injected-bug localisation (R6) and repair (R4)

Read `AGENTS.md`, `docs/02-端到端设计.md` §4 (task types, grading, runners) and `src/ases/bench/{schema,grade,runners,cli_bench}.py`,
`src/ases/bench/synth/{tasks,_filler}.py` (how patches are applied and how T6 is graded).

## Why
All results so far are on the synthetic SynthShop repos (the main validity threat in `docs/05` §4). S1 adds a real,
unmodified open-source repository whose own test suite provides ground truth. docutils 0.21.2 (pure Python,
no dependencies, public domain/BSD/Python licences): package ≈ 527K tokens + tests ≈ 359K tokens ≈ 886K, so
200K < repo ≤ 1M — the same ratio as R2. The full suite (`PYTHONPATH=. python test/alltests.py`) runs 1656 tests
in ~2.5 s; on this machine 2 tests fail at baseline (they depend on the installed Pygments):
`test_parsers.test_rst.test_directives.test_code` and `…test_code_long` — baseline failures must be recorded per
source tree and excluded from every comparison.

The pristine source is at `/home/ubuntu/projects/ases/runs/real-src/docutils-0.21.2` (sdist sha256
`3a6b18732edf182daa3cd12775bbb338cf5691468f91eeeb109deff6ebfa986f`). Read it, never modify it. You have no network.

## Scope note
`src/` is frozen for the formal protocol ecc-v1 only in the sense that formal runs use a pinned checkout; you MAY
change `src/` for this task, but behaviour for existing task types (T1–T6, SynthShop) must stay byte-identical:
existing tests, the 42K prompt fixture, and the three ecc-v1 task hashes (regenerate seeds 4004/5005/6006 at 900K
into a temp dir and compare with `bench/protocols/ecc-v1.json`) must all still pass/match.

## 1. Repository source abstraction
- `Task` gains an optional `repo: dict | None` (omitted from JSON when None, like `embedding`):
  `{"kind": "real", "name": "docutils", "version": "0.21.2", "tree_sha256": "<sha of the pristine tree>"}`.
- `prepare_workdir`: for `repo.kind == "real"`, copy from the source root given by env `ASES_REAL_SRC`
  (default `runs/real-src`) + `/<name>-<version>`, verify `tree_sha256` (sha256 over sorted relative paths + bytes of
  every file; cache the verification per process), exclude `__pycache__`, then apply `meta["patch"]` exactly like
  SynthShop tasks. Raise a clear error if the tree is missing or the hash differs.
- The tree hash function lives in a small module (e.g. `ases.bench.real`) and is tested on a fixture tree.

## 2. Generator `python -m ases gen-real --src <tree> --seed <s> --out <tasks.jsonl> [--work <dir>]`
Deterministic given (tree, seed). Steps:
1. Baseline: run the suite once (`PYTHONPATH=. python test/alltests.py`, or for the fixture the command stored in a
   per-repo profile — see below), parse failing/erroring test ids; store them as `baseline_failures`.
2. Candidate mutations: walk `docutils/**/*.py` (not `test/`), parse with `ast`, and inside function bodies collect
   single-token, behaviour-changing edits from a fixed operator catalogue: comparison flips (`<`↔`<=`, `>`↔`>=`,
   `==`↔`!=`), `and`↔`or`, removing a `not`, integer constant ±1 (only small ints in comparisons/slices/indices),
   swapping `True`/`False` literals in returns/defaults, `+ 1`↔`- 1`. Each candidate becomes an exact text patch
   `{"file","old","new"}` where `old` is unique in the file (widen with surrounding source lines until unique; the
   line must be inside the function's span). Record `function` = dotted qualname
   (`docutils.parsers.rst.states.Body.enumerator`, nested defs/classes included).
3. Kill check: apply one candidate to a temp copy, run the suite with a timeout (60 s), parse failing test ids minus
   baseline. Keep candidates killed by **1–15** tests (localised but detectable). Sample candidates with
   `Random(seed)` in a deterministic order and stop after enough are found; cache kill results per (tree_sha, patch) in
   `--work` as JSON so reruns are fast. Never keep two mutations in the same function.
4. Tasks (24 per seed): for K ∈ {1, 2, 3}, 4 tasks each of type **R6** and 4 of type **R4**, mutations in **distinct
   modules**; for K > 1 re-run the suite with all K patches applied and require that every mutation still has at least
   one failing test attributable to it (its individual kill set ∩ combined failures ≠ ∅).
   - Failing-test report given to the agent: up to 20 failing test ids of the combined mutant (sorted) and, for each,
     the first ≤ 6 lines of its assertion message/traceback tail (trim to ≤ 3,000 chars total). No file paths or
     line numbers of the mutated source may appear in the report (strip traceback frames that point into
     `docutils/`; keep test-file frames).
   - **R6 (localise, QA, `tools_mode="readonly"`)**: prompt = "The test suite of docutils (the repository in the
     working directory) fails as below after some functions in package `docutils` were changed. You cannot run code.
     Find every changed function. Finish with a final line `ANSWER=<comma-separated dotted names>`, e.g.
     `ANSWER=docutils.utils.column_width, docutils.parsers.rst.states.Body.enumerator`." + report.
     `meta["violations"]` = sorted dotted qualnames. Graded like T6 (set equality) but by **dotted suffix**: an
     answered name matches a violation if the violation equals it or ends with `.` + it and it has ≥ 2 components;
     each violation can be matched once; extra names fail the task. Leading `docutils.` optional. Accept markdown
     emphasis around `ANSWER=` like T6.
   - **R4 (repair, edit, `tools_mode="full"`)**: prompt = "The test suite of docutils fails as below after some
     functions in package `docutils` were changed. Fix the package so the suite passes again. Do not modify anything
     under `test/`. Run the tests with `PYTHONPATH=. python test/alltests.py`." + report.
     Grading: restore `test/` from the pristine tree (any edits there are discarded), run the full suite, success iff
     the failing set ⊆ baseline failures. Store a `reference_patch` (the inverse patches) in meta and verify at
     generation time that applying it makes the suite pass.
5. Task ids `s1-docutils-r6-k{K}-{NN}` / `s1-docutils-r4-k{K}-{NN}`; `repo_seed` = seed, `repo_tokens` = estimated
   tokens of package+tests; `meta` includes `failing_tests`, `baseline_failures`, `mutations` (operator, function,
   file — file/line only in meta, never in the prompt).

## 3. Integration
- `schema.TaskType` adds `"R4"`, `"R6"`; `QA_TYPES` includes `"R6"` (so B0 runs it); edit groups (A/B/C/C1) run R4.
- `grade.py`: add R6/R4 graders as above without changing T1–T6 semantics.
- C on R4: reuse the existing edit flow (`solve_edit`); on R6: the QA flow — with > 12 regions it gets `sweep`; the
  docutils repo at a 200K window has ~6–9 regions, so `ask_region` is used as for T6. Make sure the C QA prompt's
  `AUDIT_GUIDANCE` applies to R6 too (whole-repository search), and that `calc`/`read_symbol` work on docutils'
  nested classes (add a test on a fixture with a nested class method).
- Runners: B0 builds its whole-repo prompt from the working tree (package + tests); verify on the real tree that it
  fits 1M (print the estimate in your summary).

## 4. Fixture + tests (hermetic)
`tests/fixtures/realrepo/` — a tiny pure-Python package (`minipkg/`, 3–4 modules, a nested class) with a `test/`
directory and `test/alltests.py` runner (unittest), ~20 tests, one deliberately failing baseline test. Tests:
tree hash stability; candidate extraction (unique `old`, inside function span, qualnames); kill check on the fixture
(real subprocess on the fixture is fine — it is local and fast); determinism (same seed → byte-identical tasks);
distinct modules; R6 grading (suffix rules, duplicates, extras, emphasis); R4 grading (fixed tree passes, test/ edits
discarded, baseline failures tolerated); report contains no `minipkg/` source paths; existing behaviour unchanged.

## 5. Real generation (run it once yourself at the end)
`ASES_REAL_SRC=/home/ubuntu/projects/ases/runs/real-src .venv/bin/python -m ases gen-real --src
/home/ubuntu/projects/ases/runs/real-src/docutils-0.21.2 --seed 101 --out runs/s1/dev.jsonl
--work runs/s1/work` (relative to your worktree; `runs/` is gitignored — your sandbox can only write inside the worktree). Report: time taken, number of candidates tried/kept, the 24 task ids
with K and mutated functions, the tree sha256, the tasks file sha256, and the B0 prompt estimate. Disk is tight
(~1 GB free): clean temp copies as you go.

## 6. Docs
Add §4.6 "S1 真实仓库题集（docutils）" to `docs/02-端到端设计.md` (Chinese, concise). Do not touch docs/00, 01, 03, 05, 06.

All tests pass. Do not commit. Summarize changes, generation numbers, and deviations.
