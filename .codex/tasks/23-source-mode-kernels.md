# Codex task 23 — Run everything without Docker ("source mode"), selectable kernels, self-check

Prerequisite: task 22 (model profiles) is merged. Read `AGENTS.md`, `src/ases/agents/*.py`, `src/ases/agents/window-guard.ts`,
`src/ases/bench/{cli_run,runners}.py`, `src/ases/compare/engine.py`, `src/ases/cli*.py`, `src/ases/portal.py`,
`src/ases/models.py`, `docs/10-公司内部运行指南.md`, `docs/04*`, and matching tests.
Reference (read-only, do not modify): `/home/ubuntu/projects/SuperCLoudAgent/src/sca/agents/{local,pi,opencode}.py` if readable.

## Why
The user's company machine is Linux **without Docker**. Today `ases run` and the control groups A/B need the Pi Docker image. All
groups must work from source with a locally installed agent. "Kernel" (内核) = the coding agent used by groups A/B and by
C's delegated edits.

## 1. Kernels
`src/ases/agents/kernels.py`: a registry + `Kernel` protocol (the existing `run(workdir, prompt, cfg, run_id=...) -> AgentResult`).
- `pi` — local Pi (`LocalPiRunner`); `pi-docker` — current `PiRunner`; `opencode` — new `LocalOpenCodeRunner`.
- `resolve_kernel("auto")`: `pi` if a usable local Pi exists, else `pi-docker` if usable, else a clear error. **Exception to
  keep frozen runs reproducible**: when neither `--kernel` nor `ASES_KERNEL` is given *and* the Docker Pi image is available,
  keep using Docker as today.
- Discovery of the Pi binary: `$ASES_PI_BIN`, `<repo>/.tools/node_modules/.bin/pi`, then PATH. Same pattern for opencode
  (`$ASES_OPENCODE_BIN`). Node: `$ASES_NODE_BIN`, `<repo>/.tools/node/bin/node`, PATH. Node must be ≥ 22.19.
- `--kernel` on `ases run`, `ases compare`, `ases portal serve` (default for jobs), recorded in `exp.json` / `job.json`
  together with the kernel version (`pi --version`); resuming with another kernel is refused. All groups of one
  experiment share one kernel.
- OpenCode runner: non-interactive `opencode run --format json`, isolated HOME/XDG dirs per run, config through
  `OPENCODE_CONFIG_CONTENT` (custom OpenAI-compatible provider pointing at our gateway route; model limit
  context = window, output = max_output; permissions: allow edits/bash inside the workdir, deny webfetch/websearch and, for
  `tools="read,grep,find,ls"`, deny edit/write/bash/task; no autoupdate, no share, no telemetry, no MCP, no project AGENTS.md
  surprises). Provider `@ai-sdk/openai-compatible` is bundled in opencode. The window is still enforced by the gateway. Parse the JSON events for the final assistant text
  tolerant of unknown events. Read the OpenCode docs in your memory, but the real binary is at
  `/tmp/ases-tools-oc/node_modules/.bin/opencode` if present: use `--help`/`opencode run --help` and a fake upstream to verify.
- Cancellation, timeout, process-group kill, secret redaction, log path: same contract as `LocalPiRunner` (share code).
- Pi with a non-DeepSeek model: `models_json` should set `"reasoning": false` only as needed and honour the profile's `token_param`.

## 2. Isolation without Docker
Local kernels run model-written commands as the user. Provide `--isolation {auto,bwrap,none}` (`ASES_ISOLATION`):
- `bwrap` (bubblewrap): read-only system (`/usr /bin /lib* /etc`, the node + kernel install, JDK/Maven dirs listed in `ASES_SANDBOX_RO`), writable: the run's
  workdir, the run's private HOME, tmpfs `/tmp`; **not visible**: the user's home, the ASES repo (it contains the answer keys under `bench/data`),
  other runs. Network: shared host network (needs loopback to the gateway) — document this. `--die-with-parent`, `--unshare-pid`, new session.
- `auto`: bwrap when a probe succeeds, else `none` with one clear warning line and `isolation: "none"` recorded in the results.
- In every mode: workdirs for local kernels live outside the ASES repo tree (`ASES_WORK_DIR`, default `~/.cache/ases/work/<exp-hash>`; under bwrap
  mounted at a neutral path like `/work`), so an agent cannot stumble over `bench/data` answer files by walking up; a minimal environment is passed (no API keys).
- After each local A/B run, scan the agent log's tool calls for absolute paths outside the workdir that point to the ASES repo or the experiment
  directory and record `meta.outside_access` (list, ≤ 20 entries). Reports count these runs.
- Test command execution (`run_tests`, grading, compare `--test-command`) keeps working; with bwrap available it may use the same sandbox (opt-in flag, default off).

## 3. No Docker calls in source mode
With a local kernel: no `docker` process is ever spawned (cleanup uses `shutil.rmtree`; no image inspection; RLM group R uses `LocalRepl` automatically, under bwrap
if available; `exp.json` gets no `pi_image`). Add a test which puts a failing fake `docker` first on PATH and asserts it is never executed for A, B, B0, C, C1, R.
Portal and `ases compare`: groups A/B use the selected kernel; error texts say what to install instead of "Docker Pi is unavailable".

## 4. Install + self-check
- `scripts/setup_source.sh`: idempotent, no root, no Docker. Creates `.venv` (Python ≥ 3.12 check with a clear message), installs Pi `@earendil-works/pi-coding-agent@1.5.2`
  into `.tools/` using `npm ci`-like pinned install (`--ignore-scripts`; honours `npm_config_registry` for an internal mirror); downloads Node only with `--with-node` (pinned version
  + sha256 from nodejs.org SHASUMS, `NODE_MIRROR` overridable); `--with-opencode` optional; `--with-java` prints instructions only. Ends by running `ases doctor`.
- `ases doctor [--model-profile NAME] [--smoke]`: prints plain Chinese ✓/!/✗ lines: Python, git, node version, Pi/OpenCode, isolation, disk, memory, model file, model reachable (only if a profile is
  selected; uses the `ases models test` checks), ports. `--smoke` runs one tiny real end-to-end: a 2-file temp repo, a one-line QA and a one-line edit task, groups C, B, B0 — through the selected kernel — against
  either the selected model or, with `--fake-model`, an in-process scripted OpenAI-compatible server (supports SSE + tool calls well enough for Pi: first reply calls the `read`/`edit` tool, then a final
  answer). `--fake-model` costs nothing and proves the wiring. `--json` output. Exit codes: 0 ok, 1 problems.
- `docs/10-公司内部运行指南.md`: full guide in short plain Chinese: ① 装 ② 填模型 ③ 自检 ④ 打开门户 / 命令行跑 3 题 ⑤ 跑全量 ⑥ 结果带回来 (link docs/11) ⑦ 常见问题 (429 限流, 回答被截断/思考模型, 窗口不足, 没有 bwrap, 内网 npm 镜像, 自签证书). No Docker anywhere.

## Verification by you
A real Pi 1.5.2 is installed at `/tmp/ases-tools/node_modules/.bin/pi` (set `ASES_PI_BIN`). Run `ases doctor --smoke --fake-model` with it, with bwrap if your sandbox permits, and show the output.
Tests themselves stay hermetic (fake `pi`/`opencode` scripts).
