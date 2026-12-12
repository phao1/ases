# Task 40 — fixes before the first real company-platform run (Mon 2026-12-14)

Branch `codex/40` from `origin/eval` (d554c44). Follow AGENTS.md (stdlib only, hermetic tests, no secrets, no company addresses).

A review of d554c44 (Codex on macOS, 2026-12-12, verified by Claude) found five defects. Fix all five, each with a hermetic test that fails before the fix.

## 1. Baseline can silently run ASES (highest priority)
- `src/ases/eval_catalog.py:75–96` picks the per-engine default version from recent runs without excluding ASES packages. After one ASES run, the OpenCode default version becomes the `ases-<digest>` package.
- `scripts/portal_ui/eval.js:296–303,332–337`: switching "评测谁" to an existing platform program does not switch the platform record group (variant) to baseline; the ability-comparison mode sends one shared `variant`.
- Fix: (a) default/suggested versions for an existing-program run must never be a version that ASES registered (label prefix `ases-` or whatever marker `agent_package`/registration uses — use the real marker, not a guess); (b) choosing an existing program sets variant to `baseline`, choosing ASES sets `new` (user can still override); (c) before submit, if program is "existing" and the chosen version is an ASES package, block with a plain Chinese message. Keep ability-comparison semantics but make sure no group in it is labelled baseline while running ASES.

## 2. New files missing from the platform patch
- The platform extracts the patch with `git diff` in the task work tree (docs/reviews/eval-platform/api-guide.md:209). In standalone mode `src/ases/core/orchestrator.py` (create_file path, ~1208–1235) writes the file but leaves it untracked, so plain `git diff` omits it.
- Fix: after a successful create in a git work tree (standalone or not), run `git add --intent-to-add -- <path>` so `git diff` shows the new file; also cover files created through the Bash tool if feasible (e.g. at `done`, `git add -N` all untracked files that are not ignored and were created during the run — compute against a snapshot taken at start; never add files that existed before the run). Do not commit. Test: temp git repo, run the write path, assert `git diff` contains `new file mode` and the content.

## 3. Tool calls under-counted when upstream reuses tool ids
- `src/ases/eval_stream.py:40–50` keeps upstream ids; `src/ases/eval_trace.py:132–157` dedups by id over the whole log. Repro: Write, Edit, done sharing one id show as 1 call.
- Fix: make emitted ids unique per call (e.g. suffix with step number when an id repeats) and/or dedup only within a turn. Test the repro.

## 4. Cache-write tokens left out of the displayed input total
- `src/ases/eval_stream.py:61–64` records cache creation separately; `src/ases/eval_trace.py:268–273` and `scripts/portal_ui/eval_detail.js:80–84` add only input + cache read.
- Fix: show input as input + cache read + cache write, and show the three parts separately in the detail view. Test with non-zero cache write.

## 5. Large downloads truncated without telling the user
- `src/ases/eval_platform.py:27–28,285–289,463–465` clips downloads too; `src/ases/portal.py:585–589` drops the clipped flag; `scripts/portal_ui/eval_detail.js:127–130` claims the download is complete.
- Fix: propagate `clipped` to the download response (header or JSON field) and show "文件太大，只下载了前 N MB，完整文件请在平台上取" when clipped. Test the flag end to end at the Python level.

## Done when
- `.venv/bin/python -m pytest -q` passes (report the count); new tests fail on d554c44 and pass after.
- `PYTHONPATH=src .venv/bin/python scripts/e2e/eval_agent_contract.py` still passes if it runs without a binary; if it needs loopback and the sandbox blocks it, say so.
- If you touched `scripts/portal_ui/*`, rebuild the portal with `scripts/build_portal.py --root /home/ubuntu/projects/ases --out docs/portal/index.html`.
- Commit on `codex/40` with a clear message. Do not push. Summarise changes and any deviation.
