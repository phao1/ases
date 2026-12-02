# Codex task 14 — Portal polish: Chinese comparison reports, launched jobs in the static portal, architecture arrows

Read `AGENTS.md`, `docs/08-ASES总体设计与路线.md`, `src/ases/compare/*`, `src/ases/portal.py`, `scripts/build_portal.py`,
`scripts/portal_{views,comparison}.py`, `scripts/portal_ui/*`, `tests/test_{compare,portal,portal_live}.py`.
Do not change ASES runtime behaviour for T*/R* tasks; ecc-v1 hashes and the 42K prompt fixture must still pass.

## 1. Chinese comparison report (the portal UI is Chinese)
`report.md` / `report.json` from `ases compare` are written in Chinese: headings, table headers, outcome words
(通过 / 未通过 / 未评分 / 失败), window check (窗口内 / 超窗), and the takeaway sentence. The takeaway must compare the
groups, e.g. "C 用 4 次调用（单次最多 7.0K ≤ 30K 小窗）作答；B0 用 1 次 5.8K 调用作答；均未评分。" and, when a test
command exists, say who passed. Keep machine fields (keys, numbers) unchanged in report.json.

## 2. Live status: lane seconds
`GET /api/jobs/<id>` lanes report `seconds: 0.0` while the report has the real wall time (e.g. 4.75 s). Make the lane use
the group's wall time (finished − started; while running: now − started). Test it.

## 3. Launched jobs appear in the static portal
`scripts/build_portal.py --root R` also reads finished jobs from `R/runs/portal-jobs/*/report.json` (and the CLI
default job dir, if different — check `ases compare` without `--job-dir`), newest first, capped at 20, and shows them in
the 任务对比 tab as a third source next to the experiment ratios ("发起的任务"), rendered with the same components
(lanes, per-call charts, C trace, answers/diffs collapsed, takeaway). Privacy rules unchanged: no absolute paths,
no keys; diffs capped (e.g. 20 KB per group in the static snapshot); total inlined JSON still ≤ 1.5 MB.
Empty state when there are none. Test with a synthetic job dir.

## 4. Architecture diagram: arrows inside layers
Today arrows only connect layers. Add the main intra-layer/inter-module flow arrows for the orchestration core
(编排器循环 → 上下文组装 / 确定性工具 / 区域专家 / 分层 sweep / 委派), the window layer (计量网关 → 账本 → 熔断)
and the index layer (AST 代码图 → 仓库地图 / 区域切分). Arrows come from content.json (`edges: [[from, to, label?]]`),
validated by a test (ids exist). The "播放一个任务" animation should follow these edges where they apply.
Readable at 1280px; under 760px arrows may be hidden.

## 5. Docs
Update `docs/08` and the portal design content: task 13 done (already), task 14 items done; keep the next-step list.

Tests hermetic. Disk is tight (~550 MB): small fixtures, clean temp dirs. All tests pass. Do not commit. Summarize.
