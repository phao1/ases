# Codex task 08 — visual portal (static, single HTML file)

Read `AGENTS.md`, `src/ases/bench/report.py` (reuse its helpers: `latest_results`, `split_infra`,
`bootstrap_interval`, `_sign_test`, `comparison_verdict`, window helpers), `scripts/spend.py`,
`scripts/exp_status.py`, and `docs/portal/status.json` (hand-maintained by the architect — read it, never edit it).

## Hard constraints
- **Do not modify anything under `src/`** (the formal protocol ecc-v1 freezes `src/`). Put code in
  `scripts/build_portal.py` (stdlib only; it may import `ases.*`). Tests in `tests/test_portal.py`.
- Output: `docs/portal/index.html` — ONE self-contained file: inline CSS, inline SVG, inline vanilla JS, the data
  snapshot inlined as `<script type="application/json" id="data">` (escape `<` as `<`). No external
  fonts/scripts/CDNs/images. Must work from `file://` and from GitHub Pages.
- Deterministic: same inputs + same `--now` → byte-identical HTML. Default `--now` = current time (shown in header).
- Privacy: no account balances, no API keys, no e-mail, no absolute home paths in the HTML (use repo-relative paths).
  From `runs/resume_when_funded.log` show only the last line's timestamp and the words after `waiting:`/status, after
  stripping any `balance=` field. Test this.
- Missing inputs (e.g. `runs/` absent on a fresh clone) must not crash: those sections show an empty state
  ("数据未在本机生成") and the page still builds.
- All UI text in Chinese (technical identifiers like C / B0 / T6 stay as is).

## CLI
`.venv/bin/python scripts/build_portal.py [--root .] [--out docs/portal/index.html] [--now ISO8601]`
Prints the output path. Also add one line to the END of `scripts/rebuild_reports.sh`:
`$PY scripts/build_portal.py` (that script is run later by an automated job; keep `set -euo pipefail` semantics).

## Data (computed by build_portal.py)
For each ratio in `status.json["ratios"]` (exp dir has `results.jsonl`, `exp.json` with the tasks path, `ledger.jsonl`):
- per group: valid runs, success rate, per type success, median & mean USD per task, max delivered tokens
  (`meta.max_delivered_tokens`) vs that group's window (small for A/C/C1/Cv1/C1v1, big for B/B0), unmetered calls,
  infra-excluded count;
- paired comparisons C vs B, C vs B0 (QA types only), C vs A, C vs C1 — same method as `report.py`
  (task mean over reps, paired bootstrap 2000 resamples seed 0, ε = 3pp, exact sign test, MIN_PAIRS = 10 → "试跑");
  the numbers must equal what `ases report` prints for that exp (test it on a synthetic exp);
- B0's actual whole-repo prompt tokens (max prompt of B0 rows) for the cross-window check.
Experiments table: for each dir in `status.json["experiments"]`: rows (latest per run_id), ok, failed, infra,
ledger USD. Total spend = sum of ledger costs over all non-combined experiment dirs (same rule as `scripts/spend.py`;
reuse it via import or subprocess). Everything else (roadmap, Codex tasks, scale smoke, estimates) comes from status.json.

## Page layout (top to bottom)
1. Header: title "ASES 进展门户", the goal sentence, generated time, light/dark toggle (`data-theme` on `<html>`,
   default follows `prefers-color-scheme`).
2. **Hero figure** (exactly one, ≥ 48px, system sans): the largest-ratio C vs B Δ, e.g. "+37.5pp", with caption
   "200K → 1M：ASES 相对 Pi@1M 的成功率差（95% CI [+16.6, +58.3]）".
   Then a **KPI row** of stat tiles: 已验证比例 (2) · 窗口违规 (0, with ✓ good status icon+label) · 累计花费
   "$8.11 / $10" with a **meter** (fill = accent; track = lighter step of the same ramp; > 90% turns warning with icon) ·
   测试通过 (status.json) · 10M 区域数 (87).
3. **成功率**: small multiples, one panel per ratio. Horizontal bars, one per group, sorted C first then by rate.
   **Emphasis form**: C bar in accent blue, every other group in de-emphasis gray. Value label at each bar tip
   ("96%（23/24）") — every bar is labeled because gray is below 3:1 contrast (relief rule). 0–100% axis, hairline grid.
4. **配对差（森林图）**: one row per (ratio, comparison): dot (r ≥ 4, 2px surface ring) at Δ, 2px CI line, vertical
   zero line (axis color) and a vertical line at −3pp labeled "非劣界 −3pp" (solid hairline, critical color is NOT used
   for it — use secondary ink). Right column: verdict with status icon + label (✓ 非劣 = good, ✗ 劣于 = critical,
   ? 不确定 / 试跑 / 无信息 = warning). Same x scale for all rows.
5. **按题型**: table group × task type with an inline thin meter per cell (8px, rounded), the percentage text beside it.
6. **每题费用**: horizontal bars of median USD per task by group (emphasis: C accent, others gray, values labeled),
   per ratio small multiples; plus a stat line "C / B 费用中位数比".
7. **窗口合规**: meter list per (ratio, group): max delivered tokens / window, label "148,071 / 200,000 ✓".
   Cross-window line per ratio: "small < B0 实际输入 ≤ big：满足 ✓".
8. **实验状态**: table of experiments (rows / ok / failed / infra / USD) + watcher line.
9. **路线图**: roadmap items with status icon + label (done ✓ good, running ◔ accent, blocked ⏸ warning, todo ○ gray)
   and cost estimate / note; Codex task list beside it.
10. **规模**: scale_smoke table + a 2-row horizontal bar of region counts (900K vs 10M) — single series, no legend.
11. Footer: links (relative) to `../05-实验结果与结论.md`, `../06-正式验收方案.md`, `../results/*.md`.

## Visual spec (from the architect's data-viz guide — follow exactly)
- CSS custom properties, light/dark both declared (media query + `[data-theme]` override as in this pattern:
  `@media (prefers-color-scheme: dark){:root:where(:not([data-theme="light"])){…}}` and `:root[data-theme="dark"]{…}`).
- Light: surface `#ffffff`, page `#f9f9f9`, ink `#191919`, secondary ink `#666666`, grid `#e7e7e7`, axis `#c2c2c2`,
  accent `#257de0`, accent track `#cce3fd`, de-emphasis `#b4b4b4`, border `rgba(11,11,11,0.10)`.
  Dark: surface `#191919`, page `#0b0b0b`, ink `#efefef`, secondary `#9c9c9c`, grid `#303030`, axis `#474747`,
  accent `#338ced`, accent track `#0e3d7e`, de-emphasis `#5e5e5e`, border `rgba(255,255,255,0.10)`.
  Status (both modes): good `#0aac23`, warning `#fbb315`, serious `#f18a59`, critical `#dc3c3d`; status is always
  icon + text, never color alone. Text never uses series/status colors (use ink tokens; colored mark sits beside).
- Font: `system-ui, -apple-system, "Segoe UI", "PingFang SC", "Noto Sans CJK SC", sans-serif`. `tabular-nums` only in
  table columns and axis ticks, never on the hero/stat values.
- Bars ≤ 24px thick (use 16px), 4px rounded data-end, square at baseline (draw as path). 2px surface gap between
  adjacent bars. Lines 2px round caps. Markers r ≥ 4 with 2px surface ring. Gridlines/axes 1px solid, never dashed.
- Every chart is a `<figure>` with `<figcaption>` (title + one-line takeaway) and a "表格视图" toggle
  (`<details>`) containing the same numbers as an HTML table. Containers grow with content (no fixed heights that
  clip axis labels). SVGs use viewBox + width 100%; labels must stay inside the viewBox (compute text widths
  conservatively: CJK char = 1em, other = 0.6em) — move a label outside the bar end if it does not fit inside.
- Hover/focus layer: every bar/dot/meter has a ≥ 24px transparent hit target with `tabindex="0"`, `role="img"`,
  `aria-label` = full text; one shared tooltip div positioned near the pointer/focused mark, filled with
  `textContent` only (no innerHTML with data). Value first (bold), label second.
- Responsive: cards in a CSS grid, single column under 760px. Print stylesheet: light theme, no toggle.

## Tests (`tests/test_portal.py`, hermetic: synthetic exp dirs + status.json in tmp)
- builds with missing runs/ (empty states) and with synthetic data;
- comparison numbers equal `report.build_report` output for the same synthetic exp (parse one row);
- deterministic with fixed `--now`; JSON data block parses after un-escaping; contains no `</script` inside data;
- privacy: no `balance=`, no `sk-`, no `/home/` in output;
- every `<figure>` has a `<details>` table view; every bar label x/width within its viewBox (parse SVG text nodes);
- `bash -n scripts/rebuild_reports.sh`.

Run `scripts/build_portal.py` once on the real repo at the end (runs/ exists locally) and report the file size.
Do not commit. Summarize changes and deviations.

Note: in your worktree there is no `runs/` directory. For the final real build use
`--root /home/ubuntu/projects/ases --out /tmp/portal-check.html` (read-only use of the main checkout), and report its size.
