# Codex task 30 — More kinds of knowledge, question-driven splitting, 1M-scale edit tasks

Read `AGENTS.md`, `docs/09-核心竞争力与验证.md`, `src/ases/knowledge/*.py`, `src/ases/index/*.py`, `src/ases/core/{orchestrator,experts,sweep,index_cache,techniques}.py`, `src/ases/bench/synth/*.py`, `src/ases/bench/{schema,runners,grade,cli_bench}.py`, matching tests.
All new runtime behaviour is opt-in or limited to the `knowledge` index; Python-only `code` indexes, prompts and frozen suites must remain byte-identical. Standard library only.

## A. Knowledge types (knowledge index only)
Addresses must work in `read`/`resolve`/evidence/version hashes exactly as existing ones (`docs/x.md#a/b`, `key:file#a.b`, `sym:…`):
1. **Interface definitions**: OpenAPI/Swagger in JSON and in the YAML subset used by such files (write a tolerant indentation parser for block mappings/sequences/scalars; anything else falls back to text) → `api:<file>#GET /path` and `api:<file>#schema/Name`; protobuf (`.proto`) → `api:<file>#Service.Method`, `#message/Name`. GraphQL optional.
2. **Database tables**: `.sql` DDL → `table:<file>#schema.table` (+ `.column`), views, indexes, `ALTER TABLE` history in file order; references to tables from SQL strings in code and from docs → edges (conservative: whole-word table names of ≥ 5 chars that occur in SQL-looking strings).
3. **Logs** (`*.log`, `logs/*.txt`, large): never read whole; build a template summary — normalise timestamps/ids/numbers → templates with counts, first/last line numbers, levels — as a virtual node; address `log:<file>#L120-L180` and `log:<file>#template/<n>`; only a bounded page is delivered. Streaming; 200 MB file must not be loaded in memory.
Files keep their place in regions by affinity with the code that references them. Tree/global view labels them by kind in plain words.

## B. Question-driven splitting (`Techniques.split`: auto|static|question; auto = static = today)
For QA with `split=question`: before the sweep/first expert call, regroup files for *this* question: score files by lexical match with the question (BM25 over identifiers/headings/words, CJK bigrams), spread one step over graph edges, then repack into regions with the same capacity so that the high-score files share as few regions as possible; the remaining files keep the static regions. Deterministic, no model calls. Region ids must not collide with static ones; cached by question hash for the run; record `meta.split = {mode, moved_files, top_files}`.

## C. 1M-scale edit tasks
A new generated suite `bench/data/s0-900k-edit/dev.jsonl` (the same embedding mechanism as `s0-900k`, with edit types T1/T3/T4): 24 tasks: 8 × T1, 8 × T3 (interface change touching ≥ 6 call sites in different modules far apart), 8 × T4; fresh seed 9109; deterministic; tasks must be solvable (reference patch passes hidden tests; the unpatched repo fails) — verified by a test on a few tasks at small scale and by a script `ases bench check --tasks …` (add if missing) for all. Generation speed and disk: keep one repo ≤ 5 MB on disk.
Edit tasks at this size need caller discovery beyond grep: ensure that T3 hidden tests cover all call sites, including ones accessed via aliases/re-exports/keyword arguments.
Don't touch existing data files or held-out sets. Do not change grading semantics.

## Tests: hermetic for A, B, C. Final summary: what is supported, what is not, measured index speed on a generated 900K repo before/after.
