# Codex task 24 — Portal: dispatch tasks (eval set × kernel × model), batch progress and report

Prerequisites merged: 22 (model profiles), 23 (kernels/source mode); possibly 25 (technique switches) — check the tree and use what is there.
Read `AGENTS.md`, `src/ases/portal.py`, `src/ases/compare/*.py`, `src/ases/bench/{cli_run,runners,report,schema}.py`, `src/ases/models.py`, `src/ases/agents/kernels.py`,
`scripts/build_portal.py`, `scripts/portal_*.py`, `scripts/portal_ui/*`, `docs/portal/glossary.json`, `docs/portal/content.json`, `tests/test_portal*.py`, `tests/*launch*`.

## Why
The owner wants to open the portal on the company machine (Linux, no Docker, free internal model), choose **which eval set, which kernel (内核) and which model**, press start, watch progress, and read a comparison. Today the launch tab runs one hand-written task.
All visible text: plain Chinese for a non-expert; names only from `glossary.json` (add missing terms there: 评测集, 内核, 模型, 批量任务…). No jargon such as "C/B0", "T7", "group", "protocol v2" without its glossary name.

## 1. Suites registry
`src/ases/bench/suites.py` + tracked `bench/suites.json`: id, title, one-line plain description ("考什么"), path or generator, number of tasks, languages, default groups, default windows, estimated model calls per task, requirements (`none` / `jdk` / …).
Built-in: 看懂代码与找问题·小 (s0-180k? use the actual data: s0 = ?, s0-180k, s0-900k), 真实项目 docutils (s1), 规格对照 (synthdocs dev, and the new cross set if present). **Do not** add the Java 128 set: the user put it on hold (the company may offer it through a platform API); keep the registry open so that an external-platform suite could be added later. Never list held-out sets.
`ases suites` CLI lists them. A suite entry's availability check is cheap and returns a plain reason. User-provided suite: a `.jsonl` path under `bench/data` or `$ASES_SUITES_DIR` with the Task schema.

## 2. Batch jobs (server)
`src/ases/batch.py`: `BatchSpec` (suite id, task selection: all / first N / types / ids, groups incl. C, model profile name, kernel, isolation, small/big window, reps, concurrency, budget (ignored if the model is free), techniques) validated server-side; `BatchJob` runs `run_many` in an experiment directory `runs/portal-batches/<id>/` (same files as `ases run`,
so `ases report` / `ases export` work), in the same single-worker `JobQueue` (kinds: compare, batch). Cancel (stops scheduling, kills running agents), **resume** (continue the remaining tasks after cancel, crash or portal restart: a job found `running` on startup is shown as 已中断 and can be resumed), retry of infra failures only.
Progress: done/total per group, passes, failures, infra errors, running items with elapsed time, calls/tokens, max tokens in one call vs window, ETA (median seconds × remaining / concurrency, only after ≥ 3 done). Progress reads must be cheap for 128 tasks × 4 groups (no re-reading of a 50 MB ledger each second: incremental/cached).
Report on completion (and a live partial): per group success rate, paired difference vs. ASES with CI/p as `ases report` computes, time/tokens multiples, per-type or per-repo table, failures list (task, group, reason), sample-size honesty ("题数太少，不下结论"). Reuse `report.py`; don't invent new statistics.
API (same protections as existing: loopback, Origin, `X-ASES-Portal`): `GET /api/options` (suites + availability, kernels + availability + version, model profiles: name/label/window/free only, techniques, defaults, cpu/mem hints), `POST /api/batches`, `GET /api/batches`, `GET /api/batches/<id>`, `POST /api/batches/<id>/{cancel,resume}`, `GET …/report.md`, `GET …/export` (sanitised zip if task 28 merged).
`POST /api/models/test` {name} → runs the short checks from `ases models test` and returns the lines. Compare jobs accept `model_profile` + `kernel` as well. **No API returns keys, base URLs or headers, and the browser can never submit a URL or key** (models are configured in the local file only).
With a free model: no price, no confirm-cost checkbox; instead show the estimated number of calls and the time hint. With a priced model: the existing confirmation stays.

## 3. UI (launch tab → "下发任务")
Two modes at the top: **跑一套评测集** (default) and **跑一个自己的任务** (existing form + model + kernel selects).
Batch form, in order: ① 评测集 (cards: title, 考什么, 题数, unavailable → greyed with the reason and how to fix) ② 跑多少 (先试 3 题 / 10 题 / 全部; default 3) ③ 模型 (select + 测一下 button) ④ 内核 (select; unavailable greyed with how to install) ⑤ 对照组 (checkboxes with plain explanations; those invalid for the suite disabled, saying why) ⑥ 窗口 (two presets: 100K 对 200K, 200K 对 1M, 自定义; those beyond the model's window disabled) ⑦ advanced, collapsed: concurrency, reps, techniques, isolation. A summary line before the button: "将运行 3 题 × 2 组 = 6 次，预计约 N 次模型调用，免费".
Run view: progress bars per group, live counters, current items, log of finished tasks (✓/✗ per group per task matrix, hover/click → reason), cancel / resume / retry buttons, report section, download links. History list merges both kinds.
Empty/first-run state: if no model profile is configured besides the built-in one, show a three-step hint (复制示例文件 → 填 4 项 → `ases models test`). Static (non-live) portal page shows a short explanation + screenshot-like placeholder + the command to start the live portal.
Follow the portal's existing visual system (light/dark, responsive at 390 px, keyboard accessible, no external assets). No page reloads; polling 2 s; survive server restarts with a visible "连接断开，正在重试".

## Tests
Server: hermetic with fake kernel + fake upstream: full batch lifecycle, cancel, resume after simulated crash, infra retry, free vs priced, validation, secrets never returned, cheap progress. UI: extend the existing portal tests (they already check generated HTML; keep the same style; a node-less environment must pass).
After changing portal sources run `scripts/build_portal.py --design-out "docs/08-ASES总体设计与路线.md" --root /home/ubuntu/projects/ases` so `docs/portal/index.html` is regenerated. Update `docs/10-公司内部运行指南.md` §门户.
