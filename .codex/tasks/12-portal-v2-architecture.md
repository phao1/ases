# Codex task 12 — Portal v2: explain the ASES technology visually (architecture, key techniques, same-task comparison, design chapter)

Read `AGENTS.md`, `docs/02-端到端设计.md` (whole), `docs/05-实验结果与结论.md`, `docs/06-正式验收方案.md`,
`docs/07-SCA集成设计.md`, `scripts/build_portal.py`, `docs/portal/status.json`, and the code under `src/ases/`
(you must read the code to describe each technique accurately — every claim on the page must match the code).

**Style reference (read-only, do not modify):** `/home/ubuntu/projects/SuperCLoudAgent/Milestone/index.html` — a
layered architecture explorer: top nav tabs (架构图 / 阶段里程碑 / 下一步演进 / 依据说明), layer bands with
coloured module cards (icon, title, one-line subtitle, small numbered badge), arrows between modules, a module
directory + search, a details side panel when a card is clicked, a "显示实现进度" toggle that tints cards by status
(已实现 / 部分实现 / 尚未实现) with counts in the footer, pan/zoom. Reproduce that *kind* of experience for ASES,
in your own code (do not copy its source).

## Why
The current portal (`docs/portal/index.html`) is a data dashboard. The owner wants a portal that **explains the
technology**: what ASES is, how a task flows through it, which key techniques (algorithms) make a set of small-window
agents match a big-window agent, and — for the same task — what the experiment group (ASES, small window) did and
achieved versus the control group (one agent with a much larger window). Plus a chapter on the overall design, what
is done, and what is next.

## Output and constraints
- Still one self-contained file `docs/portal/index.html` built by `scripts/build_portal.py` (stdlib; may import
  `ases.*`), inline CSS/SVG/JS, data inlined as JSON (`<` escaped), works from `file://` and GitHub Pages, light/dark,
  Chinese UI, deterministic with `--now`, privacy rules unchanged (no balances/keys/emails/absolute home paths —
  existing tests must keep passing and cover the new data).
- Do not change ASES runtime behaviour (`src/ases/core`, `gateway`, `index`, `agents`, `bench` semantics). You may
  add read-only helpers if needed. The ecc-v1 task hashes and the 42K prompt fixture tests must still pass.
- Hand-written content (module texts, technique explanations, design chapter) lives in a new
  `docs/portal/content.json` (Chinese), validated by a test (every module/technique has the required fields, every
  `code` path exists in the repo, every `evidence` reference resolves to data in the snapshot or a doc path).
- Keep the existing data views but move them into a tab "实验数据".
- Also design for task 13 (next): a tab "发起对比任务" exists with a placeholder explaining it needs the local
  server (`ases portal serve`, coming next); keep the JS modular so task 13 can add the live views.

## Tabs (top nav)
1. **架构图** (default). Layered diagram, top to bottom, arrows showing the flow of one task:
   - 入口与对照编排层: 任务入口（`ases run` 题集 / `ases solve` 单任务 / 门户发起）, 实验编排（同题多组 A/B/B0/C/C1）,
     冻结协议（ecc-v1）.
   - 窗口约束层（所有组共用）: 计量网关（每次调用 prompt+completion ≤ W；字节下界预拒；超窗丢弃；无 usage 记 unmetered）,
     账本（子调用家族汇总、按 attempt 归属）, 单任务熔断（调用数/美元，按区域数放大）, token 估算.
   - 索引层（确定性、无损、离线）: AST 代码图（符号/导入/调用/常量读取）, 仓库地图（PageRank 排序 + 预算渲染）,
     区域切分（依赖加权贪心合并 + 装箱，堆实现近线性）, 文件卡片（可选）, 索引缓存（树哈希）.
   - 编排核心（实验组 C）: 编排器循环（单写者、草稿本、观察按 token 预算保留、最后一步强制作答）, 上下文组装（固定部分 +
     逐步裁剪，固定部分超窗即报错）, 确定性工具（read_symbol 符号寻址、grep、callers/impact 影响面、calc）, 区域专家
     ask_region（整区阅读、file:line 证据、未见文件声明）, 分层 sweep（>12 区域：并行问遍所有区域 → 确定性并集 →
     紧凑证据 → lead 只筛不增）, 区域目录（紧凑 + 分页 list_regions）, 审计指引（线索与兄弟函数对照核实）, 委派
     delegate → Pi worker（修改任务）.
   - 执行层: Pi worker（Docker / 本地子进程）, window-guard（单轮工具调用数、结果截断、压缩参数随窗口缩放）, 隔离工作区.
   - 评测层: SynthShop 合成仓库（T1–T6）, S1 真实仓库 docutils（R4 修复 / R6 定位，变异 + 杀死检查）, 10M 嵌入题集,
     评分器, 报告（配对 bootstrap、符号检验、非劣判定）, 正式报告（分层 bootstrap、有效性门槛、交并检验）.
   - 旁路: 门户, SCA 后端入口（`ases solve`）.
   Use your judgement to merge/split where the code says otherwise; every module card has in content.json:
   `id, layer, title, subtitle, kind (entry|gateway|index|core|exec|eval|aux), status (done|partial|todo),
   what (2–4 sentences), algorithm (bullet steps, if any), why (1–2 sentences), code (list of repo paths),
   evidence (list of references: a metric from the snapshot or a doc path), techniques (ids of related key techniques)`.
   Interactions: click a card → details panel; "显示实现进度" toggle tints by status with counts; search box filters
   cards; a **"播放一个任务"** button animates a token (dot) along the arrows for a QA task and an edit task
   (step captions underneath: e.g. "1 建索引 → 2 编排器读地图 → 3 ask_region r0..r7 → 4 read_symbol 核实 → 5 作答 →
   6 评分"), and a toggle to show **对照组路径** (B: one Pi agent at 1M; B0: whole repo in one call) as a contrasting
   lane. Pan/zoom optional; must be readable at 1280px wide and degrade to a vertical list under 760px.
2. **关键技术**. A card grid of the key techniques (target 10–14), each opening a detail view with:
   问题（大窗口能力里的哪一部分）→ 做法（算法步骤）→ 为什么有效 → 证据（来自实验的数字，带来源）→ 代码位置 → 局限.
   Each technique gets a small explanatory SVG (static or step-through with 上一步/下一步), drawn from data where possible.
   Must include at least: 窗口硬约束与计量；符号级寻址（read_symbol/grep/callers/impact——"寻址"：从名字直接定位到
   file:line 精确读取，而不是把整仓装进窗口）；仓库地图（PageRank）；依赖感知区域切分；区域专家分区阅读（证据：T6 上
   C vs C1 11/12 vs 0/12）；分层 sweep 归约；线索核实（兄弟对照）；观察按 token 预算保留 + 最后一步作答（证据：v1→v2
   的失败归因与提升）；无损计算 calc；单写者委派；熔断与 attempt 归属；以及实验方法本身（配对设计、非劣界、冻结协议、
   held-out）。Mark which are 已验证 by experiment vs 已实现未验证 (e.g. sweep at 10M).
3. **任务对比**. Pick a ratio (R1 / R2 / held-out / S1 冒烟) and a task (list with type, K, and ✓/✗ per group).
   Show the task prompt (collapsible) and the ground truth (answer / violations / mutated functions — these are not
   secret for dev/held-out tasks already run; for formal ecc-v1 seeds show nothing). Side by side:
   - **实验组 C（ASES，小窗 W_small）** vs **对照组 B（Pi，大窗 W_big）** and **B0（整仓单次，大窗）** where available
     (and A / C1 collapsible as extra context).
   - Per group: result ✓/✗ with the final answer line, calls, USD, seconds, max delivered tokens vs its window (meter).
   - **Per-call token chart** per group from the ledger family of that run (each call one thin bar = prompt+completion,
     horizontal line = the group's window, second dashed-free line style for the small window W_small for reference) —
     this is the key visual: many small calls all under W_small for C vs few huge calls for B/B0. Cap 400 calls/run.
   - **C's step timeline** from `meta.trace` (icons per action: 地图/ask_region/read_symbol/grep/callers/calc/sweep/
     delegate/answer, with args shortened), so the reader sees *how* ASES found the answer.
   - A one-sentence automatic takeaway (e.g. "C 用 23 次 ≤135K 的调用找全 3 处改动；B0 一次 740K 调用漏报 1 处").
   Snapshot size: keep the inlined JSON ≤ 1.5 MB (downsample/omit as needed, document what was dropped).
4. **设计与进展**（新章节，内容放 content.json，并同时写入新文档 `docs/08-ASES总体设计与路线.md`，两处内容一致：
   build script renders the doc's content into the tab, or both are generated from content.json — your choice, but
   one source of truth）:
   - 总体设计：问题定义（ECC：用小窗 Agent 组合达到大窗能力）、核心思路（无损确定性工具 + 分区专家 + 中心化编排单写者 +
     窗口硬约束）、四组对照的实验设计、规模路线（100K→200K→1M→10M→100M）。
   - 已完成：按里程碑列出（R1、R2、C v2 迭代、held-out、T6、S1 题集与冒烟、10M 扩展代码、正式协议冻结、门户、SCA 入口），
     每项带证据链接。
   - 关键结论与局限（来自 docs/05 §4–5）。
   - 下一步计划（持续打磨）：正式验收 ecc-v1；S1 完整实验；10M 抗干扰曲线；门户发起对比任务（任务 13）；真实需求开发
     任务的对照（基于用户指定代码仓）；修改题在 1M 上；异构模型 / 并行加速；100M 外推。每项写：目标、做法、验收标准、
     依赖（费用/人工确认）。
5. **实验数据** — the existing dashboard views (unchanged numbers).
6. **发起对比任务** — placeholder (see above).

## Build/data
Extend `scripts/build_portal.py`: load content.json; build per-task comparison data from the experiment dirs listed
in status.json (results.jsonl latest rows, ledger per-call series per run family since its attempt start —
reuse `Ledger.attempt_start`, task prompts from the tasks file in exp.json). Missing runs/ → those views show the empty
state and the architecture/techniques/design tabs still work fully.

## Tests (extend `tests/test_portal.py`, hermetic)
content.json schema + code paths exist; every technique referenced by a module exists and vice versa; snapshot size
limit; task comparison data built from a synthetic exp (two groups, ledger with several calls, a C trace) and rendered;
per-call chart bars ≤ viewBox; privacy; determinism; empty-runs build.

Render the real portal once (`.venv/bin/python scripts/build_portal.py --root /home/ubuntu/projects/ases
--out portal-v2-check.html` inside your worktree; your sandbox can only write there) and report its size, then delete that file. Disk is tight (~600 MB): delete temporary files. Do not commit.
Summarize changes, the list of modules and key techniques you ended up with, and deviations.
