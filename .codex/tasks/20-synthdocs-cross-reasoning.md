# Codex task 20 — SynthDocs (code + docs + config benchmark) and cross-context multi-round reasoning

Prerequisites merged: task 18 (`protocol="v2"`, blackboard) and task 19 (knowledge sources, addresses, `profile=
"knowledge"`, hierarchical view). Read `AGENTS.md`, `docs/08-ASES总体设计与路线.md` (key technique 7 跨上下文协同推理,
research question 10 跨领域协同推理), `docs/02` §4–§5.7, `src/ases/bench/synth/*`, `src/ases/bench/{schema,grade,runners,
report,fidelity}.py`, `src/ases/core/{sweep,messages,blackboard}.py`, `src/ases/knowledge/*`.

## Why
Our benchmark is code-only and every hard task (T6) is "the same rule checked everywhere": one map-reduce round suffices.
Research question 10 asks whether instances holding *different kinds* of knowledge can reason together: the rule lives
in a design doc, the parameters in config, the behaviour in code, and the answer needs all three. This is what general
R&D work looks like (requirements ↔ design ↔ implementation ↔ configuration).

## 1. SynthDocs generator (deterministic, seeded, stdlib) — `src/ases/bench/synthdocs/`
Builds on the existing synthetic repo generator (same seed → byte-identical output) and adds:
- `docs/` Markdown: a product spec and design notes per domain (headings, tables, cross-links), with **policies** stated in
  prose/tables (e.g. "Tier discounts in region EU never exceed 15 %; promotional stacking is forbidden for category
  X"), plus distractors: superseded sections explicitly marked "已废弃 / deprecated", near-duplicate wording, policies
  for other regions.
- `config/` JSON/TOML/INI: parameters referenced by code (rates, limits, feature flags), some overriding defaults in code.
- Code that implements the policies through config lookups; mutations inject violations in code **or** config.
- Size presets like the code benchmark (≈150K, 750K, 10M tokens); docs ≈20–30 % of tokens.

New task types (QA only; grader additions in `grade.py` for the new types only — existing semantics unchanged):
- `T7` 规范一致性审计: "list every function or config key that violates a policy in the docs" — exact set (functions as
  dotted names, config keys as `key:path#a.b`); truth includes cases where the violation only appears when code + config
  are combined, and excludes deprecated policies.
- `T8` 跨文档多跳问答: a numeric answer needing hops across doc → config → code (e.g. effective price for a customer
  profile), 3–8 hops, at least one hop through each kind.
Task files under `bench/data/synthdocs/dev/` (do **not** create held-out files; the reviewer will generate held-out
with a separate seed later). `ases bench gen-synthdocs --seed --tokens --out` CLI, and the fidelity tool (task 16) learns
truth items for T7/T8 (items with addresses).

## 2. Cross-context multi-round reasoning (technique 7) — `src/ases/core/consult.py`
A generic, domain-agnostic pattern usable by the orchestrator in `protocol="v2"`:
- Tool `consult {"question": "...", "rounds": [{"scope": "<node or region ids or 'docs'|'config'|'code'>", "ask":
  "..."}, ...]}` — round *k* runs experts over its scope (parallel, bounded) and their `ContextMessage` claims (task 18)
  are posted to the blackboard and passed, compressed by `render(budget)`, as **premises** to every expert of round *k+1*
  (premises keep addresses so later experts can cite / dispute them). Experts may `refute` a premise; refutations go to
  the board as conflicts.
- A default plan for audit-type questions when the orchestrator does not give rounds: round 1 = extract rules from
  doc/spec units (knowledge profile kinds), round 2 = check code+config regions against the rules, round 3 = lead
  reduce (existing sweep reduce, extended to keep rule ids + addresses).
- Every call obeys the small window (prompt assembly budgets premises first, then region text; regions that do not fit
  with premises are split deterministically). Metered under run_id `<run>.consult`.
- Recursion bound: the orchestrator may call `consult` inside its loop; `consult` itself does not recurse (depth 1), total
  expert calls capped per task by the fuse.

## 3. Groups
All existing groups run SynthDocs as-is (B0 reads the whole knowledge base; A/B Pi use tools; R uses its REPL with
`context` holding all files). Group C runs with `profile="knowledge"`, `protocol="v2"`. No real API calls in this task.

## 4. Tests (hermetic)
Generator determinism (hash of tree for 2 seeds), doc/config/code consistency (truth recomputed by an independent
checker in the test from the generated files), deprecated sections excluded, T7/T8 grading, `consult` round passing
premises with addresses, refute → conflict, window budget with premises, split when region + premises exceed window,
FakeClient end-to-end on a tiny SynthDocs repo for T7 and T8, fidelity truth items for T7/T8. Existing tests unchanged.

## 5. Docs
`docs/02` new §6.x "SynthDocs" and §4.10 "跨上下文多轮推理（consult）". Do not edit docs/00, 01, 03, 05, 06,
`docs/portal/*.json` (the reviewer adds glossary entries for T7/T8), no portal code changes.

Disk is tight: tests generate tiny repos in temp dirs; do not commit generated large repos. All tests pass. Do not commit.
Summarize, including deviations.
