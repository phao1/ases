# Codex task 21 — Portal: show each key technique at work on real historical runs ("技术实例")

Read `AGENTS.md`, `docs/portal/content.json` (techniques; `invariant` has `"role": "foundation"` — a supporting
method, not a key technique), `docs/portal/glossary.json`, `scripts/build_portal.py`, `scripts/portal_views.py`,
`scripts/portal_comparison.py`, `scripts/portal_replay.py`, `scripts/portal_ui/*.js|css`, `src/ases/bench/fidelity*.py`,
`src/ases/core/orchestrator.py` (`build_index`, `index_for_window`), `src/ases/knowledge/{tree,view}.py`,
`src/ases/bench/synth/tasks.py` (`prepare_workdir`), `tests/test_portal.py`, `tests/test_protocol_replay.py`.

## Why
The owner asks: "are the key techniques really in the system, and can you show them vividly on historical tasks?"
Build a portal section that walks through **real recorded runs** and shows, step by step, which technique is doing
what — with honest labels where a technique was not used in those runs. Zero API cost: everything is rebuilt offline
from `results.jsonl` traces, ledgers, `pi-logs.tgz`, `fidelity.json` and deterministically regenerated task repos.

## Data available (verify before relying on it)
- C/C1 `meta.trace`: actions only (`ask_region` region + question, `read_symbol` symbol, `grep`, `calc`, `replace`
  with old/new, `run_tests`, `answer` value). Expert *answers are not stored*; the ledger stores per-call token counts
  (no text). `meta.regions` = region count used in the run.
- Task repos regenerate deterministically (`prepare_workdir` into a temp dir; delete afterwards; disk is tight).
- `fidelity.json` in the experiment dirs (`runs/s0-180k/r1-final`, `runs/s0-900k/r2-final`, `runs/heldout/r2-heldout`).
- Pi (groups A/B) file reads via `src/ases/bench/fidelity_pi.py` from `pi-logs.tgz` (stream, never extract).

## 1. Offline extractor `scripts/portal_showcase.py`
Produces a compact JSON (embedded in the portal, target ≤ 250 KB total) with these **cases** (pick concrete runs by
rule, deterministic; prefer successful C runs; if a pick rule finds nothing, omit the case with a logged warning):
1. **全仓审计（R2，740K 仓库，200K 窗口）** — one T6 task where C succeeded and C1 / B failed. Regenerate the repo, build
   the code-profile index at the run's window, **assert the region count equals `meta.regions`** (else drop the case).
   Emit: regions (id, tokens, files count, short label); each truth item with its region; per group C, C1, B (Pi):
   which regions / files were *seen* and in what step order (C: `ask_region` regions + `read_symbol` files; C1:
   `read_symbol`/`grep` files; B: Pi reads); per step for C: action, address (region id or `sym:` / file:lines), the
   ledger prompt tokens of that orchestrator call and the max per-call tokens vs window; verification steps
   (`read_symbol` on a candidate followed by a sibling read) marked; final answer items ✓/✗ against truth; the
   fidelity funnel per item for these three runs.
2. **多跳追踪（R2 T2）** — one successful C run whose chain spans ≥ 4 modules in ≥ 3 regions: hops (symbol, module,
   region, value effect if in task meta), which step read each hop, `calc` steps, final value vs truth; plus the same
   task for B0 (whole repo in one call: tokens) for contrast.
3. **修改（R1 T3 接口修改）** — one successful C edit run: ordered `replace` steps (file, short diff ≤ 6 lines each),
   `run_tests` results, the single-writer order, number of files touched; contrast with the C1 or A run of the same
   task if it failed.
4. **分层全局视图（离线生成）** — for the case-1 repo, build the knowledge tree (`profile="knowledge"`, no LLM) and emit
   the top 2 levels (node id, title, tokens, children count, top 3 previews) plus the one-level repo map text that the
   historical run actually used (regenerated, truncated to 1,500 chars). Label: generated offline; historical runs
   used the one-level map.
5. **新机制演示（脚本模拟，非真实模型）** — for protocol v2 / blackboard / consult, no historical run used them. Reuse
   the five paired v1/v2 scenarios of `tests/test_protocol_replay.py` (factor the scripted stories into an importable
   module under `src/ases/core/` or `scripts/` — no duplication) and emit, per scenario, the v1 outcome, the v2 outcome
   and the board snapshot (entries with status/version/addresses). Plus one SynthDocs T7 dev task: the policy row from
   the spec doc, the config key, the code line, the truth items with addresses (short excerpts ≤ 8 lines each).
   Label every item of this case "模拟 / 待真实运行".

Each case lists the technique ids it demonstrates and, per step, a `techniques` list (ids from content.json).
Public-safety rules as the rest of the portal: no absolute paths, no keys, no formal (ecc-v1 seed) tasks.

## 2. Rendering (plain language; reviewer owns the copy)
- New section at the bottom of the **关键技术** tab: "在历史任务里看关键技术". All Chinese copy (case titles,
  takeaways, step captions templates, legends, honesty labels) lives in a new `docs/portal/showcase.json` that the
  build reads; write a complete first draft — the reviewer will rewrite it. Group/round/task names come from
  `glossary.json` (no raw letters in prose).
- Case picker (tabs/buttons). For each case:
  - Case 1: a **region map** (one tile per region, area ∝ tokens, truth items as dots) with a group switch C / C1 / B
    and a **step player** (play / step / reset) that lights up regions/files as they are seen, then marks items found
    ✓ / missed ✗; side panel shows the current step's address, tokens of that call vs window (bar), and technique chips.
  - Case 2: a horizontal **chain** of hops colored by region with the step that read each hop; a token bar C per call
    vs B0 one call.
  - Case 3: ordered edit timeline with small diffs and test result badges.
  - Case 4: a collapsible tree (2 levels) next to the old one-level map excerpt.
  - Case 5: per scenario two columns "旧协议 / 新协议" with outcomes and the board entries; SynthDocs excerpt cards.
- Every technique chip opens the existing technique drawer; each technique drawer gets a "在历史任务里" block listing
  the cases/steps tagged with it (or "历史任务中未使用，见模拟演示").
- Accessible (keyboard, aria labels), light/dark, responsive like the rest; reuse existing CSS variables/components.
- The live portal (`ases portal serve`) shows the same section.

## 3. Tests (hermetic)
Extractor on tiny fixtures (fake results/ledger/fidelity + a small generated repo): case selection rules, region
count assertion, step→technique tagging, size cap, no absolute paths; portal build contains the section and every
technique id used by the showcase exists; showcase.json schema (non-empty strings, ids valid). Existing tests pass.

Do not edit docs/00, 01, 05, 06, `glossary.json`, or technique text in `content.json` (reviewer owns them). Disk is tight
(~370 MB): temp dirs deleted, stream archives. Regenerate `docs/portal/index.html` at the end with
`.venv/bin/python scripts/build_portal.py --out docs/portal/index.html` from the worktree root. All tests pass. Do not
commit. Summarize, including which concrete runs were picked and the JSON size.
