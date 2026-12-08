# Codex task 25 — Individually switchable techniques and a larger cross-document benchmark

Read `AGENTS.md`, `docs/09-核心竞争力与验证.md`, `src/ases/bench/runners.py`, `src/ases/bench/{cli_run,cli_bench,report,grade,schema,fidelity}*.py`, `src/ases/bench/synthdocs/*`,
`src/ases/core/{orchestrator,sweep,consult*,blackboard,protocol_run,experts,expert_messages}.py`, `src/ases/knowledge/*`, `src/ases/config.py`, `src/ases/compare/{spec,engine}.py`, matching tests.

## A. Switches (ablation)
Today SynthDocs forces group C/C1 to protocol v2 + knowledge index, so nothing can be ablated; sweep only starts above 12 regions.
Introduce one frozen dataclass `Techniques` (new module `src/ases/core/techniques.py`), threaded through `RunContext` → `solve`:
| switch | values | meaning |
|---|---|---|
| `index` | `auto` \| `code` \| `knowledge` | index profile (auto = today's rule) |
| `protocol` | `auto` \| `v1` \| `v2` | v2 = evidence/versions/blackboard handoff |
| `consult` | `auto` \| `on` \| `off` | experts may ask other regions' experts |
| `sweep` | `auto` \| `on` \| `off` | parallel scan of every region before questions (auto = >12 regions) |
| `verify` | `auto` \| `on` \| `off` | check candidates against their source before answering |
| `global_view` | `auto` \| `on` \| `off` | hierarchical map in the orchestrator's prompt (off = flat region list) |
Inspect the code for what really exists; if a mechanism cannot be separated, leave it out and say so instead of faking a switch. `auto` everywhere must be byte-identical to today's prompts/behaviour.
Contradictory combinations (e.g. consult=on + protocol=v1) → clear ValueError.
CLI: `ases run --tech index=knowledge,consult=off,...` (repeatable/comma list); recorded in `exp.json` and in each row's `meta.techniques` (resolved values, not `auto`); resuming with different values is refused.
Keep `--protocol` and `--index-profile` working as aliases. Compare spec/engine accept `techniques` as well (JSON object), default auto.
**`ases ablate`**: `ases ablate --tasks FILE --exp DIR --switches consult,sweep,protocol,… [--group C] [--reps N]` runs the "full" arm plus one arm per switch turned off (subdirectories `full/`, `no-consult/`, …)
and writes `ablation.md` + `ablation.json`: paired comparison per switch (success delta, exact McNemar p, T7 item-level precision/recall, calls/tokens/time), with a plain-Chinese verdict that says "样本不足，不下结论" when discordant pairs < 6.
It shares the normal run options (model, kernel, budget, concurrency, limit) by reusing the same argument registration.

## B. More and harder tasks
`bench/data/synthdocs/dev` has 4 T7 + 6 T8; too few. Do not touch any `heldout*` file or existing dev files.
1. New generator options and a new suite **`bench/data/synthdocs/cross/`** — 40 tasks (seeded; deterministic; byte-identical): 16 T7 audits, 24 T8 traces, over 4 repo seeds, ~150K tokens per repo by default, `--tokens` configurable
   (so the same suite scales to 900K / 10M). Existing CLI `ases bench …` gains the suite name.
2. They must genuinely require **cross-region reasoning**, i.e. information from ≥ 3 places that are in different regions at a 30K–100K window and where no single place reveals the answer:
   - *precedence chains*: policy → regional amendment → dated errata → effective config overlay → code default (which one wins depends on dates/status stated elsewhere);
   - *interacting rules*: two policies in different documents that only conflict for a particular (market, tier, category) combination; a violation that is visible only when config A and function B and spec C are read together;
   - *aliases/indirection*: document refers to a thing by a name defined in a glossary document, which maps to a code key;
   - *distractors*: deprecated sections, near-duplicate rules for other markets, a compliant look-alike for each violation;
   - T7: 3–6 violations per task, at least one of each of two kinds; T8: 5–9 hops.
   Each task's `meta.truth_items` lists addresses as today; add `meta.hops` and `meta.min_regions`. An **offline checker** test proves, for every task: (a) the answer recomputed by an independent evaluator (that reads the generated files, not the generator's
   internal objects) equals the key; (b) each violation is real and everything else is compliant; (c) with the generated index at 100K windows... evidence spans ≥ 3 distinct files and, when the repo has enough regions, ≥ 2 regions; (d) no answer is
   obtainable by `grep` for a literal in the prompt (the final integer never appears in the repo; violating item names don't appear in the prompt).
3. Grading: reuse existing T7/T8 grading unchanged (`grade.py` semantics must not change).
4. If generating task types needs a new `TaskType`, avoid it: keep T7/T8 and add `meta.family`.

## C. Handoff fidelity
`ases fidelity` must work on the new suite (T7/T8 truth_items) for group C/C1 with v1 and v2; add what is missing and a hermetic test with scripted replies.

## Final summary: list each switch, where it is enforced, and what you could not separate. Keep all existing tests passing.
