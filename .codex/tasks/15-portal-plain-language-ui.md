# Codex task 15 — Portal that a non-expert can read: plain names everywhere, round overview (效果 / token / 成本), call-by-call replay

Read `AGENTS.md`, `docs/portal/glossary.json` (NEW, hand-written by the owner's reviewer — binding), `scripts/build_portal.py`,
`scripts/portal_{views,comparison,jobs}.py`, `scripts/portal_ui/*`, `tests/test_portal*.py`, `src/ases/ledger.py`,
`src/ases/core/orchestrator.py` (how trace steps and ledger calls relate), `src/ases/core/experts.py`, `src/ases/core/sweep.py`.

**Owner feedback (verbatim, translated):** "The page is not human language. Key techniques must be explained simply.
In 任务对比, '100K→200K' should compare the 100K situation with the 200K situation. Bring over SCA-style observability so
I can see comparisons — token comparison, outcome comparison, etc. The group design (C, B0, C1v1 …) is hard to understand.
Every place on the page must be understandable."

**Do NOT edit `docs/portal/content.json` text or `docs/portal/glossary.json`** — the reviewer is rewriting them in
parallel (you may read them; schema of content.json stays as is). Do not change ASES runtime (`src/`).

## 1. One naming source: glossary.json
- `build_portal.py` loads `docs/portal/glossary.json` and inlines it; all JS/Python views take group / round / task-type
  names and explanations from it. Remove hard-coded labels like `实验组 C`, `对照组 B`, `参照组 A`, `消融组 C1`,
  `同窗参照 A / 消融 C1`, `R1 · 100K → 200K`, `T6 全仓审计` etc.
- Display rule: always the plain name first (e.g. "ASES", "单 Agent · 大窗口", "整仓一次读入"), the code (C / B / B0 …)
  only as a small grey tag after it. Each group name has an info affordance (hover/focus/tap) showing `one_line` +
  `explain`. Window size is shown next to the group name in words: "每次最多 100K token".
- Task types: plain names from `task_types` (e.g. "全仓审计", "多跳追踪问答"); the code (T6) only as a grey tag.
- Terms from `terms`: the first occurrence per tab of a term in UI text gets a dotted underline with a tooltip; plus a
  **术语表** section (end of 设计与进展 tab, and a small "术语" button in the header that opens it).
- Test: every group / type / round code that appears in the snapshot has a glossary entry; the rendered HTML contains
  none of the old hard-coded labels above.

## 2. 任务对比 tab: compare the two windows first, then drill down
Restructure top-to-bottom:
1. **Round picker** (cards, not a bare select): round name, the question (`rounds.*.question`), `explain`.
2. **Window scale strip** for the round, to scale: three horizontal bars — ASES's window (small), the opponent's window
   (big), and the actual repository size (B0's real input tokens, e.g. 148K / 740K). Caption in words: "对手一次能装下整个
   仓库，ASES 每次只能看到不到三分之一". For S1/launched use the job's numbers when available.
3. **本轮总览 (overview)** — one column per group (ASES first, then main controls, then 参照/消融 collapsed by default;
   Cv1/C1v1 hidden behind a "显示旧版" toggle), rows:
   - 效果: 成功率 bar with "做对 x / n 题"; per task type mini-table (plain type names) with ✓ counts.
   - Token: 每题平均总用量 (prompt+completion summed over all calls), 单次最大用量 vs that group's window (a meter, with the
     small window marked), 平均调用次数.
   - 成本 / 时间: 每题平均费用, 每题平均耗时.
   - One auto-generated plain sentence on top, e.g. "这一轮 ASES 做对 36/36 题（100%），单 Agent · 大窗口做对 29/36（81%）；
     ASES 每题平均花费是它的 0.53 倍，且每一次调用都没超过 100K。"
   - The statistical verdict in words, from existing report data: "ASES 不比对手差（差距 +19.4 个百分点，95% 区间
     +8.3 到 +33.3）". Use only numbers that exist in the data; no new statistics.
   - Data source: results.jsonl rows (latest valid rows per run, same rules as today), aggregated by group.
4. **逐题对比** (the existing per-task view), with plain names, plus:
5. **调用回放 (SCA-style observability)** for the selected task, per group: a player with ◀ ▶ buttons, a range slider and
   autoplay, over that run's ledger calls in time order (attempt-scoped, as today). For each call show: 第 i 次调用 ·
   who made it (ASES: 编排器 / 区域专家 / 索引 / 修改工人 Pi — derive from the run_id family suffix; verify the suffixes in
   the code: `.expert`, `.w1`, `.index`, `.lead` …; controls: "Agent 自己" / "一次性整仓"), 输入 / 输出 token, 是否缓存命中,
   and running totals (累计 token, 累计费用) as growing meters. The per-call bar chart highlights the current call.
   For ASES orchestrator calls, show the matching trace step (action in plain words + shortened args) **only if** the
   mapping orchestrator-call-k ↔ trace step k is exact in the code (check invalid replies / retries); otherwise show the
   trace as a separate list and say so. Side-by-side groups replay in sync by call index or by elapsed time (toggle).
   Plain action names: map→看仓库地图, ask_region→请区域专家阅读, read_symbol→按名字读函数, grep→全文搜索,
   callers→查谁调用它, impact→查改动影响面, calc→精确计算, sweep→全仓分头审计, list_regions→翻区域目录,
   delegate→交给修改工人, replace→直接改代码, run_tests→跑测试, answer→作答, done→完成, read_file→读文件.
6. Legend/labels in plain words: "最大已计量交付" → "单次最大用量"; "账本调用明细" → "逐次调用记录"; "成功交付/超窗拒绝/
   错误/未计量" keep but each with a tooltip from `terms`; "地图估算" → "仓库地图大小"; "未评分" → "没有自动判分（未给测试命令）".

## 3. Other tabs
- 实验数据 tab: same names/tags from the glossary; table headers in plain words.
- 架构图 "对照组路径" toggle → "看看对手怎么做", showing the two controls with their glossary names/explanations.
- 发起对比任务 form: group checkboxes use glossary names + one_line; B0 disabled hint "只能用于代码问答".
- Every remaining English or jargon UI string you find (search the JS/Python views) → plain Chinese. List what you changed.

## 4. Constraints / tests
Self-contained file, ≤ 1.5 MB inlined data (replay data: cap 400 calls per run as today; drop per-call fields not shown),
deterministic, privacy tests unchanged, works from file://, readable at 1280px, vertical under 760px, light/dark.
Tests: glossary coverage; overview aggregates on a synthetic exp (two groups, mixed types) match hand-computed numbers;
replay data order and caller classification on a synthetic ledger family; old labels absent. Existing tests pass
(update expectations only where labels changed).

Render the real portal once inside your worktree (`--root /home/ubuntu/projects/ases --out portal-check.html`), report
size, delete it. Disk is tight (~530 MB). Do not commit. Summarize, including the caller-suffix mapping and whether the
orchestrator-call ↔ trace-step mapping is exact.
