# Codex task 24b — merge `main` into `codex/24`, and expose the Task 25 features in the portal

The worktree contains an in-progress `git merge main` (main brings Task 25: `Techniques` switches, `ases ablate`, the cross-document suite). Specs: `.codex/tasks/24-portal-dispatch.md`, `.codex/tasks/25-ablation-synthdocs.md`.

1. **Merge.** Resolve the conflicts in `src/ases/bench/runners.py` and `src/ases/cli.py` keeping all behaviour of both sides (`retry_infra`, `run_ids`, `stop_scheduling`, `complete_records` tail repair **and** the per-run techniques check on resume; `suites` **and** `ablation` subcommands). Fix semantic conflicts git did not flag. `_completed` should use `complete_records` only once, no duplicated tail-repair logic.
2. **Cross suite.** Add `bench/data/synthdocs/cross/tasks.jsonl` (40 tasks, T7+T8) to `bench/suites.json`, id `synthdocs-cross`, title `多份资料对照`, description `把多份规格、配置和代码放在一起对照，查出互相矛盾的地方，回答要翻几份资料才能答的问题。` Check it is materialised the same way as the CLI does it.
3. **Techniques in a batch.** Replace `BatchSpec.techniques: tuple[str, ...]` and `TECHNIQUES` by the real `ases.core.techniques.Techniques` (all "auto" by default; JSON object in the API; parsed with `Techniques.parse`; validated against the chosen groups/tasks before the job is queued, with a Chinese message). Remove `default_techniques`: "auto" must do what the CLI's auto does for each task type (do not force knowledge/v2 on the portal side if the CLI does not; the portal and `ases run` must give the same resolved techniques for the same task — add a test). Resume must use the saved value. The batch page shows non-auto choices only.
4. **Advanced options UI.** In the existing folded advanced section of the batch form, one `<select>` per technique with 自动 / the concrete options; labels and help text from `docs/portal/glossary.json` (`switches`), in this wording (no jargon):
   - index 资料目录: 自动 / 只看代码 / 代码和文档一起
   - protocol 交流方式: 自动 / 各写各的 / 共享白板
   - consult 互相提问: 自动 / 开 / 关
   - sweep 逐块通读: 自动 / 开 / 关
   - verify 交卷前核对: 自动 / 开 / 关
   - global_view 先看全貌: 自动 / 开 / 关
   Options must be generated from the server's `/options` projection, not duplicated in JS. Changing the suite must not silently overwrite a switch the user changed.
5. **Sizes.** Suite descriptions say 约 18 万 / 约 90 万令牌; the s0-180k repo is about 15 万 tokens and s0-900k about 74 万. Use 约 15 万 / 约 74 万, and use whichever word for "token" the glossary already uses everywhere else in the portal.

Do not run a browser. Run the complete test suite until it passes. Remove all conflict markers. Do not commit, do not abort the merge.
