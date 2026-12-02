# Codex task 13 — Launch a comparison task from the portal: experiment group (ASES) vs control group (bigger window) on any repository, with a comparison report

Prerequisite: task 12 is merged (portal v2 with tabs; the "发起对比任务" tab is a placeholder). Read `AGENTS.md`,
`docs/02`, `docs/07`, `docs/08-ASES总体设计与路线.md`, `src/ases/bench/{runners,schema,grade,cli_run}.py`,
`src/ases/bench/synth/tasks.py` (`prepare_workdir`), `src/ases/cli_solve.py`, `src/ases/gateway/proxy.py`,
`src/ases/agents/pi.py`, `scripts/build_portal.py`, the portal JS.

## Goal
The owner wants to start *new* tasks — e.g. "implement requirement X in repository Y" or "answer question Q about
repository Y" — and have the **experiment group** (C = ASES, all calls ≤ small window) and the **control group(s)**
(B = Pi with the big window; B0 = whole repo in one big-window call, QA only; optionally A = Pi with the small window)
run on the **same task and the same pristine repository copy**, then get a **comparison report** that shows the key
technique at work (C's step trace, per-call token chart vs windows) and the outcomes side by side.

## 1. Engine: `ases compare` (library + CLI; the server reuses it)
`python -m ases compare --repo PATH_OR_GIT_URL [--ref REV] --prompt-file F|--prompt TEXT --mode edit|qa
 --groups C,B[,B0][,A][,C1] --small-window 200000 --big-window 1000000 --budget-usd X [--test-command "..."]
 [--answer-format TEXT] [--job-dir DIR] [--concurrency 2] --confirm-cost`
- Repo source: a local directory (copied, excluding `.git` internals except what's needed, `__pycache__`,
  `node_modules`, `.venv`) or a git URL (`git clone --depth 1`, `--ref` optional). Record the source tree sha256
  (same helper as S1's tree hash) and refuse paths under the ASES repo's `runs/` or outside readable dirs.
- New `Task.repo = {"kind": "path", "path": <pristine copy inside the job dir>, "tree_sha256": ...}` support in
  `prepare_workdir` (copy + verify hash). Task type: edit → new type `"U1"` (user edit task, `tools_mode="full"`);
  qa → `"U2"` (user question, readonly). B0 for U2 builds its whole-repo prompt from all text source files of the repo
  (common source extensions; skip binaries/large files > 200 KB; list skipped files in meta) and refuses with a clear
  error if it does not fit the big window. Existing T*/R* behaviour unchanged (fixture + ecc-v1 hashes must pass).
- Grading (no hidden ground truth): if `--test-command` is given, run it in each group's final workdir (timeout,
  captured tail) — success = exit 0 (also record baseline: the command on the pristine copy first). For QA with no
  test command: success = null (not graded); record the answer; the report shows answers side by side.
  Always record per group: answer/final message, files changed + `git diff --stat`-style summary and the unified diff
  (capped 200 KB), calls, USD, seconds, max delivered tokens vs window, unmetered calls, C's trace, per-call ledger
  series (prompt, completion, cache_hit) — reuse the ledger attempt logic.
- Runs groups concurrently (bounded) with one metering proxy + ledger per job (`job-dir/ledger.jsonl`), budget cap =
  `--budget-usd` (hard, enforced by the proxy), per-task fuse as in runners. Without `--confirm-cost` it prints the
  estimate (repo tokens; rough cost per group from repo size, using config pricing) and exits 0 without calling the API.
- Output in the job dir: `job.json` (spec, status per group, timestamps), `results.jsonl` (RunResult rows),
  `report.md` + `report.json` (comparison: outcome table, window compliance, cost/time ratios C/B, takeaway sentence,
  C trace summary, diffs/answers), `events.jsonl` (progress events per group: started, activity, call, finished).
- Docker is needed for B/A (Pi). If Docker or the Pi image is unavailable, those groups fail fast with a clear
  `infra:` error and the others continue.

## 2. Server: `python -m ases portal serve [--host 127.0.0.1] [--port 8765] [--jobs-dir runs/portal-jobs] [--max-usd 3]`
stdlib `ThreadingHTTPServer`, binds 127.0.0.1 by default (refuse non-loopback unless `--allow-remote` with a printed
warning). Serves the portal page in **live mode** (same HTML; a flag tells the JS the API is available) and JSON API:
- `GET /api/estimate?...` → estimate for a prospective job (no API call).
- `POST /api/jobs` → body = compare spec + `confirm_cost: true` + budget ≤ `--max-usd`; validates, starts the job
  in a background thread, returns id. One running job at a time by default (queue others).
- `GET /api/jobs`, `GET /api/jobs/<id>` (status + last events + live ledger totals), `GET /api/jobs/<id>/report`,
  `POST /api/jobs/<id>/cancel` (stops scheduling, kills Pi containers of the job, marks cancelled).
- Never exposes the API key, the `.env` path, or absolute home paths in responses (use job-relative paths). Request
  size limits, JSON only, CSRF-safe: require header `X-ASES-Portal: 1` on POST.

## 3. Portal tab "发起对比任务" (live mode; static mode keeps the placeholder + instructions)
- Form: 代码仓（本地路径或 git URL + ref）, 任务类型（需求开发 / 代码问答）, 需求或问题描述, 组别（实验组 C 必选；对照组
  B 默认勾选；B0 仅问答；A/C1 可选）, 小窗/大窗, 测试命令（可选）, 预算上限. "估算" button shows the estimate; "开始"
  requires a confirmation checkbox showing the max spend.
- Live view while running: per-group lanes (C / B / B0 …) with status, a growing per-call token chart (same component
  as the 任务对比 tab, with the window lines), C's step timeline streaming in, running cost vs cap meter, cancel button.
- Finished: the comparison report rendered with the same components as the 任务对比 tab (outcomes, answers/diffs side by
  side, takeaway) + links to `report.md`. A job list (history) on the side.
- Reuse the task-12 components; do not duplicate chart code.

## 4. Tests (hermetic: fake upstream HTTP server, FakeClient, fake `pi` script for a local Pi runner, no Docker)
Engine: local-path repo copy + hash; git URL path tested with a local bare repo (`file://`); estimate without
`--confirm-cost` makes zero upstream calls; edit job with test command (C via fake upstream + fake Pi edits a file → test
passes; B fails) → report fields; QA job with B0 (fits / does not fit); budget cap stops the job; cancel; Docker missing
→ infra error for B only. Server: loopback default, POST without header rejected, budget > max rejected, job lifecycle
via the API, report served, no secrets/abs paths in any response. Portal: live-mode flag, static placeholder intact.
Existing tests unchanged.

## 5. Docs
`docs/08-ASES总体设计与路线.md` and the portal "设计与进展" content: mark "门户发起对比任务" as implemented with usage:
```
.venv/bin/python -m ases portal serve            # 打开 http://127.0.0.1:8765
.venv/bin/python -m ases compare --repo ... --prompt-file req.md --mode edit --groups C,B --budget-usd 1 --confirm-cost
```
Add a short §4.7 to docs/02. Do not touch docs/00, 01, 03, 05, 06.

Disk is tight (~600 MB): tests must use small fixtures; clean temp dirs. All tests pass. Do not commit. Summarize.
