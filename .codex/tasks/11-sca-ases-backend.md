# Codex task 11 — SCA side of the ASES integration (P2 of ASES docs/07): an `ases` AgentBackend

You are working in a git worktree of the **SuperCloudAgents (SCA)** repository on branch `ases-backend`
(created from `evolve`). This branch will NOT be merged or pushed by you; the owner decides later. Keep the change
small, additive and reversible. Read SCA's `AGENTS.md`/`CONTRIBUTING.md` if present and follow its conventions.

Design (binding): `/home/ubuntu/projects/ases/docs/07-SCA集成设计.md` (read-only). ASES side already exists:
`python -m ases solve --workdir DIR --prompt-env VAR --mode edit|qa --window N --upstream-base-url URL
--api-key-env VAR --model M --pi-bin PATH --state-dir DIR [--session-id ID] --events -` emitting JSONL events
`session_started{session_id}`, `activity{kind,detail}`, `usage{input_tokens,cached_input_tokens,output_tokens}`,
`message{text}`, `turn_completed{final_message,answer,calls,cost_usd,max_delivered_tokens,window}`,
`error{message}`; exit codes 0 / 1 / 3 (budget) / 4 (window). Read `/home/ubuntu/projects/ases/src/ases/cli_solve.py`
to confirm the exact flags (read-only; do not modify the ASES repo).

## Build
1. `src/sca/agents/ases.py`: `AsesBackend` implementing `sca.core.interfaces.AgentBackend`, modelled on
   `src/sca/agents/pi.py` (same sandbox exec style, same credential handling via `ctx.model_base_url` /
   `ctx.model_api_key` passed only through an env var, same redaction of the key from any output, same
   `AgentTurnError` semantics). It runs `python3.12 -m ases solve ...` inside the sandbox with
   `PYTHONPATH=<mounted ASES src>`; the ASES source is mounted read-only from a host path given by settings
   (`ases_src_dir`, default unset → backend unavailable with a clear message), Pi is the same executable the `pi`
   backend uses. `--state-dir` lives under `ctx.agent_home` so sessions and the index cache persist across turns.
   Map ASES events → SCA `AgentEvent`s: session_started → session_started; activity → the same activity/command
   events the pi backend emits (use `sca.agents.live.activity_start` where appropriate); usage → usage;
   message → message; turn_completed → turn_completed (final_message); error / non-zero exit / missing
   turn_completed → raise `AgentTurnError` (budget → message mentions budget; window → mentions window).
2. Registration: make `agent_backend = "ases"` selectable the same way `pi` is (settings field(s), the worker's
   backend factory, `SOURCE_BACKENDS` only if source-mode needs it). No UI/portal changes. Default behaviour of SCA
   unchanged.
3. Unit tests `tests/unit/test_ases_backend.py` modelled on `tests/unit/test_pi.py`: fake sandbox that returns a
   scripted JSONL stream → correct AgentEvent sequence; session id round-trip; key never appears in events/errors;
   exit codes 1/3/4 → AgentTurnError with the right message; missing `ases_src_dir` → clear error.
4. A short section in an existing SCA doc listing backends (find where `pi` is documented, e.g. docs/models.md or
   docs/architecture.md ADR-03 "现状") — 3–5 lines in Chinese.

## Verify
Run `.venv/bin/python -m pytest tests/unit/test_ases_backend.py tests/unit/test_pi.py -q` and `ruff check` on the
changed files (use `.venv/bin/ruff` if present). Do not run the integration/e2e suites (they need Postgres/Temporal).
Do not commit. Summarize changes and deviations.
