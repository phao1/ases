# Codex task 29 — Recursive splitting and conflict resolution

Read `AGENTS.md`, `docs/09-核心竞争力与验证.md` §4, `src/ases/core/*.py`, `src/ases/index/*.py`, `src/ases/knowledge/*.py`, matching tests. Prerequisites merged: 25 (technique switches) and 26 (Java index).
Both features are new switches in `Techniques` (`recursive`: auto|on|off, `resolve`: auto|on|off). `auto` must be byte-identical to today's behaviour for runs that don't hit the trigger; frozen paths (protocol v1, code index, ≤12 regions) must not change at all under `auto`. Pick the trigger conservatively and document it.

## A. Recursive split (太大的块继续往下拆)
Problem: a region's expert answers from one prompt; when a region (or the set of files relevant to one question, or one huge file) does not fit the expert's source budget, the rest is dropped or truncated (`Coverage.unseen`). Find exactly where this happens today.
Implement: when an expert question would leave part of its region unseen, split the region's sources into sub-blocks at natural boundaries (files → types/functions → headings → line ranges), ask sub-experts the same question on each sub-block (depth ≤ 3, fan-out ≤ 8 per level, all charged to the parent's call cap), then merge their
structured answers (claims with addresses + coverage) into one region answer through a merge call which sees only the structured messages (+ re-read of the cited evidence if it fits). Coverage must become complete (`unseen` empty) or state exactly what is still unseen and why (cap reached). Every call obeys the window. Sub-answers that are "nothing here" are dropped cheaply, before the merge.
Run sub-experts in parallel using the existing sweep executor pattern. Budget exhaustion mid-way → a partial answer with honest coverage, never an exception.

## B. Conflict resolution + enforced verification (结论打架时自动复核)
The blackboard (protocol v2) marks contradictory claims `conflict`, but nothing forces resolution. Implement:
1. Before `answer`, if the answer depends on (contains the item of, or cites) a `conflict` entry, the orchestrator first runs one **adjudication** per conflict: gather the primary sources at both sides' addresses (bounded by the window; recursive read if larger), ask a fresh call that does not see which expert/how confident ("claim X / claim Y / sources"; order randomised deterministically by hash) to decide X, Y, both-wrong, or undecidable with a quoted line as proof; verify the quote appears verbatim in the source, else treat as undecidable. Result → `review()` the entries (verified/refuted with reason) and a handoff record.
   Undecidable → one more independent adjudication; still undecidable → the item is reported as 未决 in the derivation and follows a documented default (exclude from set answers; for numeric answers force one direct source read by the orchestrator).
2. **Enforced verification**: for set-type answers (T6/T7/R6 audits) under v2 with `verify` on: every item must be `verified` or is checked once automatically (cheap single-item call with its primary source + the rule); refuted items are dropped before answering. Bounded by the remaining call cap: verify the least certain first; unverified items stay included but are counted in `meta.unverified_items`.
3. `meta.conflicts = {found, resolved, undecided}`, `meta.verification = {checked, kept, dropped, unverified}`; `ases fidelity`/reports show them if present.

## Tests
Hermetic scripted LLM: (A) region 5× larger than the expert budget with the needle in the last sub-block is found with `recursive=on` and missed with `off`; depth/fan-out/cap limits; partial coverage honesty; one huge file; determinism; window never exceeded (assert on every recorded prompt). (B) each adjudication outcome incl. fake quote; order blinding; cap exhaustion; unaffected v1.
Extend `src/ases/core/protocol_stories.py` (offline demo stories) with one story per feature if that is how the portal shows techniques.
Final summary: triggers, limits, known weaknesses.
