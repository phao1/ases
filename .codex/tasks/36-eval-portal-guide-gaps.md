# Task 36 — Portal / platform client: close the gaps against the platform API guide

Branch `codex/36`, based on `origin/eval` + `main`. Read: `docs/reviews/eval-platform/api-guide.md`,
`src/ases/eval_platform.py`, `eval_catalog.py`, `eval_mock.py`, `portal.py` (`/api/eval/*`), `scripts/portal_ui/eval.js`,
`scripts/portal_views.py` (`eval_platform_form`), `tests/test_eval_platform.py`, `scripts/e2e/eval_portal_e2e.mjs`.
All visible copy is plain Chinese without jargon.

1. **Model list.** The guide gives the authoritative list: `GET <origin>/llm/v1/models` (same host as the platform, outside `/eval`;
   OpenAI shape `{"data":[{"id":…}]}`). Today suggestions come only from run history and local profiles, so a new user may see none.
   Add `EvalPlatform.models()`; the catalog merges it: history first (as now), then the gateway's models not already present. For engine
   `opencode` the ID is `myai/<id>`, for `claude-code` the bare `<id>`. Any failure (404, timeout, non-JSON, local direct address
   without `/llm`) is silent for the user and must not break or noticeably slow the catalog (timeout ≤ 5 s). Never send the
   credential to another origin. Local profile names are not platform models: for `opencode`/`claude-code` keep them last.
2. **Outdated notice.** The panel says ASES cannot be evaluated yet （「还需要平台提供接入方式，正在对接」). It now can: the ASES Linux
   program is uploaded as a version (see `docs/15-评测平台二进制.md`). Replace with a short explanation: the platform runs the program you
   choose; to evaluate ASES choose the uploaded `ases-…` version with OpenCode, and run the same tasks and model with the native OpenCode
   version for comparison. Keep it to two sentences, with no doc file paths.
3. **Version without a binary.** The guide: a version must have an uploaded binary for both engines. If a version row reports a file size of 0/null
   or has an explicit empty artifact field, show 「（未上传程序）」 and do not pre-select it. If the field is absent, say nothing (unknown).
4. **Submit errors**: a 4xx `detail` from the platform (e.g. version without binary) must reach the user in the task detail. Verify and fix if not.
5. **Mock platform**: serve `/llm/v1/models`, and reject (422) versions without a binary as now. Extend the e2e script for 1–3.
6. Rebuild `docs/portal/index.html` with `scripts/build_portal.py` if it is generated from the changed sources.

Do not touch `eval_agent.py`, `eval_tools.py`, `eval_stream.py`, `eval_transport.py`, `cli_solve.py`, `core/`, `docs/15-*` (another worker edits those).
Hermetic pytest for 1, 3, 4 (no sockets if your sandbox blocks loopback; follow the existing tests' approach).
Full suite passes. Final message: changed files, per-item status, deviations.
