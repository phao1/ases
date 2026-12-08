# Codex task 31 — Formal acceptance v2, runnable on any machine and model

Read `AGENTS.md`, `docs/06-*.md`, `docs/02-*` §4, `src/ases/bench/{formal,protocol,cli_run,report,ablation}.py`, `bench/protocols/ecc-v1.json`, `scripts/formal_ecc.sh`, `src/ases/models.py`, `src/ases/agents/kernels.py`, tests. ecc-v1 and its script must stay byte-identical and keep working.

## Why
ecc-v1 froze old code and the DeepSeek model. The next formal run is on a company machine, free model, no Docker. The user freezes and runs it there; **nothing about the model endpoint goes in the protocol** except the profile's public fields: model id hash (sha256 of model id), context window, kernel name/version.

## Deliver
1. `ases formal init --model-profile NAME [--small 200000 --big 1000000] [--seeds N] --out DIR`: creates `DIR/protocol.json` (schema v2) with: code commit (src tree hash), kernel+version, isolation, windows, techniques (resolved, explicit values, default: the ones chosen with `--tech`; warn if an ablation report isn't referenced), groups C (primary), B, B0 (primary controls), C1 (secondary), reps, seeds (drawn from `secrets` at freeze time and recorded, so that nobody could have tuned on them), task files + sha256, decision rule (as ecc-v1: C non-inferior to B **and** to B0, ε = 3pp, 95% two-sided; paired stratified bootstrap; min pairs; validity gates), stop rules.
   Task mix per seed: 12 T2 + 12 T6 at 900K scale + 16 cross-document (T7/T8) at 900K — B0/B comparisons valid for all. Edit tasks (C vs B only) as a pre-registered secondary family. Default 3 seeds × 2 reps.
   Print estimated calls and hours (from measured medians if a pilot experiment dir is given with `--pilot`).
2. `ases formal check DIR` (dry run; verifies hashes, commit, model window, kernel; no model calls), `ases formal run DIR` (resumable; runs seeds in order; same engine as `ases run`), `ases formal report DIR` → `report.md` whose first line is 通过 / 不通过 / 未决定 with the reason in one plain sentence, followed by tables, the validity gates with ✓/✗, and what the result does *not* show. Unmetered or estimated token usage ⇒ window compliance is only "estimated": gate decides 未决定 unless `--accept-estimated` was frozen in the protocol.
3. Mutation after freezing (src changed, tasks changed, model id or kernel version changed) → refuse with a specific message.
4. Docs: `docs/13-正式验收v2.md` (short, plain Chinese: what, when to run it, 4 commands, how to read the result). Keep docs/06 unchanged except for one line pointing to 13.
Hermetic tests incl. a full fake run at toy scale, tamper cases, and decision-rule cases.
