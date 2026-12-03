# Codex task 16 — Handoff fidelity: measure where information is lost or distorted between contexts

Read `AGENTS.md`, `docs/02-端到端设计.md`, `docs/05-实验结果与结论.md` §2–3, `src/ases/core/{orchestrator,experts,sweep,tools}.py`,
`src/ases/bench/{runners,schema,grade,report}.py`, `src/ases/bench/synth/tasks.py`, `src/ases/bench/real/`, `src/ases/ledger.py`,
`src/ases/agents/pi.py`.

## Why
ASES composes many limited context windows. The owner's research question #9: *how do we avoid information loss,
knowledge fragmentation and inconsistent reasoning between context spaces?* Before improving it we must **measure** it.
For every ground-truth item (a T6 violation, an R6 mutated function, a T2 chain hop) we want to know at which stage it
was lost, for every group:

| stage | meaning |
|---|---|
| S1 可见 visible | the item's source (file / line range / symbol) was loaded into at least one model context |
| S2 被提出 surfaced | some context named the item in its output (expert answer / candidate, orchestrator note, Pi message) |
| S3 被保留 retained | the item survived the merges/handoffs and reached the context that writes the final answer |
| S4 作答 final | the item is in the final answer |

Losses: 没看到 (never visible), 看到没认出 (visible, not surfaced), 交接中丢失 (surfaced, not retained), 最后没写进答案
(retained, not final). Also false claims: surfaced non-truth items and whether they leaked into the final answer, and
"unverified acceptance": a final item that no context ever read from primary source after an expert claimed it.

This is a harness-level, domain-agnostic measurement: "items", "addresses" and "contexts" must be generic in the data
model; code repos are just the first adapter.

## 1. Handoff log (runtime, opt-in, no behaviour change)
- New `src/ases/core/handoff.py`: dataclasses `Address` (string form `path:start-end` or `symbol:<dotted>`),
  `HandoffEvent{ts, run_id, call_run_id, step, src, dst, kind, addresses, claims, unseen}` where `kind ∈ {load, claim,
  query, answer}`, `src`/`dst` like `orchestrator`, `expert:r3`, `lead`, `tool:read_symbol`, `worker:1`;
  `claims = [{"item": str, "evidence": [address...], "verdict": optional str}]`; a `HandoffRecorder` writing JSONL.
- Hook points (recorder passed down as an optional argument, default `None` → no behaviour change, prompts
  byte-identical; the 42K prompt fixture and ecc-v1 task-hash tests must still pass):
  - expert `ask_region` (normal + sweep): `load` with the files actually shown (full-file line ranges) and `unseen`
    (skipped files); `claim` with parsed answer / candidates + evidence.
  - sweep: union result (`claim` from `sweep` to orchestrator with retained candidates), lead drops (`claim` with verdict
    `dropped`), truncation/omitted names.
  - orchestrator tools: `read_symbol` / `read_file` / `grep` results → `load` with the returned addresses (symbol + its
    file:line range; grep hit lines); map/region directory → `load` of the map (address `map`).
  - orchestrator `answer` / `done` → `answer` with items.
  - delegate → `query` to `worker:N`, and the worker's diff summary back as `claim`.
- Runners write `<exp>/handoffs/<run_id>.jsonl` for C and C1 runs (attempt-scoped: truncate at a new attempt), and
  `ases solve` / `ases compare` write it into their state/job dirs. Keep files small (addresses, not text; cap claim text
  at 300 chars).

## 2. Fidelity analysis `python -m ases fidelity --exp DIR [--out DIR]`
`src/ases/bench/fidelity.py` (pure functions + thin CLI). Truth items per task type: T6 → violating functions (from the
task patch, with file + line range in the mutated repo), R6 → mutated functions, T2 → the chain steps (entry + steps,
with files). For each run (latest valid row per run_id, attempt-scoped, infra excluded) compute the stage of every truth
item and the false-claim / unverified-acceptance counts, using:
- **C / C1 with handoff logs**: exact S1–S4 from the log.
- **C / C1 without logs (existing runs, post-hoc)**: S1 from `meta.trace` — regions asked (map region ids to files by
  rebuilding the deterministic index for the task workdir at the run's window; sweep = all regions), read_symbol /
  grep targets; S2/S3 unknown (`null`); S4 from the graded answer. Workdirs may be gone: regenerate the task repo from
  the task file/seed with the existing generator into a temp dir (delete afterwards; disk is tight).
- **B0**: S1 = all files in the prompt (whole repo) → losses are purely "看到没认出" / "没写进答案".
- **A / B (Pi)**: S1 from Pi's tool calls in `pi-logs.tgz` (stream with `tarfile`, never extract to disk): files read /
  line ranges, grep hits; map each Pi log dir to its run_id (find how — e.g. the proxy base URL in the Pi models config
  contains the run id; verify in `pi.py`); S2 from assistant messages mentioning the item; S4 from the answer.
- Output `fidelity.json` (per run, per group aggregates: funnel counts per stage, loss shares, false claims, leaks,
  unverified acceptances) and `fidelity.md` (Chinese tables; group names from `docs/portal/glossary.json`).
- Run it on the existing experiments (`runs/s0-180k/r1-final`, `runs/s0-900k/r2*` final dir per `docs/portal/status.json`,
  held-out) and report the main numbers in your summary — this is free (no API calls).

## 3. Tests (hermetic)
Recorder off → identical prompts and results; recorder on → expected events for a scripted C run (FakeClient) on a tiny
synthetic repo with a T6-like task (expert finds item; lead drops one; orchestrator verifies via read_symbol; answers);
funnel classification for each loss category; post-hoc mode on a synthetic trace; Pi log parsing on a tiny synthetic
tgz; B0 classification. Existing tests unchanged.

## 4. Docs
Add `docs/02` §4.8 "交接保真度" (definitions above, how to run). Do not edit docs/00, 01, 03, 05, 06, `docs/portal/content.json`,
`docs/portal/glossary.json` (the reviewer owns those). Do not change portal code in this task.

Disk is tight (~470 MB): stream archives, temp dirs deleted, small fixtures. All tests pass. Do not commit. Summarize,
including the funnel numbers on the real experiments and any surprises.
