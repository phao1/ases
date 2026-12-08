# Codex task 32 — grep that the orchestrator can narrow, widen and page

Read `AGENTS.md`, `src/ases/core/{tools,repository_tools,orchestrator,handoff_context,protocol_run,consult_sources}.py`, `src/ases/bench/{fidelity_code,runners}.py`, `src/ases/repository.py`, matching tests.

## Problem (real run: `s0-t6-m3-01`, group C1, 740K-token repo)
`tools.grep(workdir, pattern, max_hits=25)` sorts by path and returns the first 25 lines. The first search (`^(def |class )`) had 8,737 hits; all 25 shown came from `shop/audit.py`. Later searches did hit the wanted lines in `shop/returns.py` and `shop/regions.py`, at positions 973 and 898. The agent read "(N more hits)" but had no path filter and no paging. `repository_tools.grep` is worse: it stops scanning at 25, so it cannot even tell the total.

## Deliver
1. **One implementation** used by both variants (keep their different file selection: Python+Java index files vs. all source documents, `omit`, `skip_logs`, hidden files, symlinks). Arguments, all optional but `pattern`:
   - `path`: one string or a list: file, directory, or glob (`shop/returns.py`, `shop/ext_0*/`, `**/*.toml`), repo-relative; a leading `./` is accepted. No match → say so and name the nearest existing paths. Must not escape the root or reveal excluded/omitted files.
   - `exclude`: same forms.
   - `ignore_case`: bool.
   - `output`: `"lines"` (default) | `"files"` (per-file counts, most hits first then path).
   - `page`: 1-based.
   Invalid arguments → a short message that names the valid form, never an exception.
2. **No fixed number of hits.** The page size is a token budget: fill the observation budget that is really available (`idx.budgets.obs_max` minus heading), so that `_observe` never truncates a grep observation. A result that fits is shown whole, without pages. Cap any single line at 160 chars centred on the match (today it is the first 160 chars, which can hide the match).
   Because observations stay in the prompt, when hits do not fit on one page the *first* page must be at most a third of the observation budget; explicit `page>=2` requests and scoped (`path` given) requests may use all of it. Page boundaries must be consistent: following `page` 1, 2, 3… with otherwise equal arguments visits every hit exactly once (define pages so that this holds, e.g. the page size depends only on the arguments other than `page`).
3. **First line always states the truth**: total hits, number of files, which hits are shown, e.g. `8737 matches in 214 files. Showing 1-96 (page 1 of 92).` and how to continue: `Next: page=2, or narrow with path=...`. When hits do not fit, the first page begins with the files and directories with the most hits and their counts (bounded, ≤ a third of the page; deeper levels collapse into directories), then hits **interleaved fairly over files** (round robin in path order), so no single file can fill the page. Later pages continue the same deterministic order.
   Order across all pages: deterministic. Line format stays `file:line: text` (posix paths), because `_GREP_HIT` and the handoff records parse it; summary lines must not parse as hits.
4. **Repeated calls**: the repo scan may be cached per run for paging (key: all arguments except `page`, plus a fingerprint of the files so that an edit invalidates it); bounded memory (positions, not text). Optional if a 740K-token scan takes < 1 s; measure first.
5. **Prompt**: update the grep line in QA_TOOLS and EDIT_TOOLS (short): arguments and one sentence of advice — start wide with `output:"files"`, narrow with `path`, read on with `page`. Java wording replacement must still work. `test_ecc_qa_prompts_are_byte_identical` guards the frozen ecc-v1 prompt: do **not** regenerate its fixture; compare after substituting the old grep line for the new one, so that everything else stays pinned (ecc-v1 itself runs from a pinned checkout).
6. **Replaying old runs**: `fidelity_code.trace_addresses` replays traces recorded with the old behaviour: keep the legacy 25-hit function for traces without a version, and record a version in new runs' `meta` (e.g. `tools_version: 2`) so that new traces replay with path/page/... Result rows otherwise unchanged. `trace` truncates args over 300 chars; `path` lists must survive this in a replayable form or be skipped honestly.
7. v2 protocol/blackboard and handoff recording must count exactly the delivered hit lines as loaded.
8. Other agents (Pi, OpenCode, RLM) are not touched.

## Tests (hermetic)
Regression modelled on the real case: a generated repo with ~9,000 hits where the wanted lines sort ~900th and ~970th: (a) page 1 names the wanted files or their directories in its overview; (b) `path="shop/returns.py"` shows the line at once; (c) paging to the end visits every hit exactly once; (d) `output:"files"` lists both files. Every observation ≤ budget at windows 10K, 100K and 200K, CJK included. Path escapes, omitted and `.env` files, bad regex, bad page, catastrophic line lengths, empty repo, zero-width regex. Java and knowledge variants. A scripted end-to-end orchestrator run that narrows then pages.
Final summary: the behaviour, measured scan time on the 900K repo, and the new default observation size compared with the old one.
