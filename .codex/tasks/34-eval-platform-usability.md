# Task 34 — Company eval platform: usable from a fresh start, honest about what is evaluated

Branch `codex/34`, based on `origin/eval` (43e5802). Read first:
`docs/reviews/eval-platform/README.md`, `docs/reviews/eval-platform/claude-review.md`,
`docs/reviews/eval-platform/openapi.review.json`, `src/ases/eval_platform.py`, `src/ases/eval_tasks.py`,
`scripts/portal_ui/eval.js`, `scripts/portal_views.py` (`eval_platform_form`), `src/ases/portal.py` (`/api/eval/*`).

## What the user hit

The user opened the portal, chose 「公司评测平台」 and **could not select any eval set**. Cause: the platform address
only comes from the env var `ASES_EVAL_BASE_URL`; without it `/api/eval/catalog` returns 503 and the form shows an
empty dropdown with a small status line. They also asked: "I am evaluating ASES — why do I have to pick a version?"
and "I don't know which platform model ID to choose". All three must be fixed in the UI with plain Chinese copy
(see memory rule: portal copy must be plain language; no unexplained jargon like Variant/slug/repeat).

## Facts to respect

- On this platform, `version` = the agent program the platform runs (a registered OpenCode binary or Claude Code).
  Runs submitted through this path evaluate **the platform's own agent**, not ASES's method (group C). Do not
  pretend otherwise. ASES-on-platform needs information we do not have yet (executor contract or an external-result
  API); do NOT build it in this task.
- Runtime stays stdlib-only. Never log, echo or return tokens/cookies to the browser.

## Requirements

1. **Connection settings in the portal (no restart).**
   - When no platform is configured, the 「公司评测平台」 panel shows an empty state: one sentence saying the
     platform is not connected, and a form: 平台地址, 鉴权方式 (无 / Bearer token / Cookie), 凭据 (password input),
     CA 证书文件路径 (optional). Buttons 「测试连接」 and 「保存并连接」.
   - 「测试连接」 runs these steps against the given settings and shows one line per step with pass/fail and an
     actionable reason: 地址能连通 (DNS/refused/TLS), 鉴权 (401/403, 302 → "平台要求单点登录跳转，请改用 token 或
     Cookie"), 读取评测集 (count), 读取智能体版本 (count), 读取历史运行 (count). Unknown JSON shapes are a fail
     with the first 200 chars of the response shape (keys only, no values).
   - Saved to a local file outside git (`<comparisons dir>/eval-platform.json`, mode 0600 on POSIX; works on
     Windows). Env vars still win if set; the UI says which source is active. The credential is write-only: GET
     returns `has_credential: true/false`, never the value. Local requests only (same rule as other write routes).
   - After saving, the server swaps the `EvalPlatform` client and the `EvalTasks` worker uses the new client; the
     catalog loads automatically. Changing the address while jobs are in flight must not lose those jobs.
2. **Catalog robustness.** Accept list responses and also `{items|data|results: [...]}` wrappers for
   eval-sets, versions, runs, tasks, attempts, events. Show the reason when the catalog is empty
   (「平台返回了 0 套评测集」) rather than an empty select.
3. **Model ID made choosable.** Build the suggestion list from (a) distinct `model` values of the platform's recent
   runs (`GET /api/runs`, up to 3 pages), shown with run count and last used date, most recent first, filtered by
   the selected engine when `agent_engine` is present; (b) locally configured model profiles, marked 「本机配置」.
   Use a real `<select>` with an 「手动填写…」 option that reveals a text input. Pre-select the most recently used
   model for the engine. Help text: 「平台用这个名字决定调用哪个大模型。不确定就选最近用过的。」
4. **Version made understandable.** Rename 「被测版本」 to 「平台上的智能体程序」 with help text: 「平台用它来做题
   （OpenCode 或 Claude Code 的某个版本）。」 Pre-select the version most recently used with this engine on the
   platform (from runs), else the newest registered one. Put a short notice at the top of the panel:
   「这里下发的任务由平台自带的 OpenCode / Claude Code 做题，评的是平台上的智能体，不包含 ASES 的方法。
   要在公司评测集上评 ASES，还需要平台提供接入方式，正在对接。」 Move Variant, 轮次, 运行标签, 自动判题 into a
   collapsed 「更多选项」 with plain labels (Variant → 「平台记录分组（new / baseline）」, 轮次 → 「重复跑几轮」 as a
   number 1–10 that maps to repeats 1..N).
5. **Demo platform for local trial.** Move the fake platform from `tests/test_eval_platform.py` into
   `src/ases/eval_mock.py` (stdlib `http.server`) and reuse it in the tests. CLI: `ases eval mock-server
   [--host 127.0.0.1] [--port 8799] [--speed N] [--auth-token T]`. It serves the 10 operations in the OpenAPI excerpt
   under `/eval`, with the 9 suites from the review README (realistic names/slugs/counts, a few generated
   `short_id`s each), versions for both engines, and a seeded history of ~20 runs with several models so the model
   list is non-empty. Runs advance queued → running → judging → done on a clock (`--speed`), producing attempts
   (some resolved, some not, one error) and events. Optional fault switches via query/env for tests: 401, 302,
   empty catalog, wrapped responses. Document in `docs/10-公司内部运行指南.md` how to try the flow at home in 3
   commands.
6. **Browser end-to-end simulation (required).** Drive a real browser: Chromium at
   `~/.cache/ms-playwright/chromium-1255/chrome-linux64/chrome` (`--headless=new --no-sandbox`). No npm installs:
   write `scripts/e2e/eval_portal_e2e.mjs` using Node 24's built-in `WebSocket` + Chrome DevTools Protocol
   (launch chrome with `--remote-debugging-port`, open page, click/type via `Runtime.evaluate` or `Input.*`, wait for
   selectors, `Page.captureScreenshot`). It starts the mock platform and `ases portal serve` on free ports with a temp
   comparisons dir and **no** `ASES_EVAL_*` env, then walks:
   a. fresh portal → 下发任务 → 公司评测平台 → empty state visible (screenshot);
   b. test connection with a wrong port → address step fails with a readable reason; with the mock but wrong token
      → auth step fails; correct settings → all steps pass → save (screenshot);
   c. eval-set select has 9 options; switching engine changes the program list; model select is pre-filled and
      lists platform models; 手动填写 works (screenshot);
   d. pick 1 task, 2 rounds, submit → task history shows 1 job; mock received exactly 2 POSTs;
   e. close the page, let the mock finish, reopen → per-task results, events, downloadable JSON (screenshot);
   f. restart the portal server → job and results still there; saved connection still active.
   Print a PASS/FAIL table and exit non-zero on failure. Screenshots go to `runs/e2e/` (gitignored). Run it until it
   passes and **look at every screenshot yourself**; fix layout problems (overflow, labels split over lines,
   untranslated jargon). It is not part of pytest; mention the command in docs/10.
7. **Tests (hermetic).** Add pytest coverage for: settings save/load/permissions/credential never returned; env
   precedence; client swap while a job is in flight; wrapped responses; model suggestions ordering and engine
   filter; mock-server lifecycle; connection-test step results for refused/401/302/OK.

## Done when

`.venv/bin/python -m pytest -q` passes, the e2e script passes, and the final message lists: changed files, the e2e
PASS table, the screenshot paths, and any deviation from this spec.
