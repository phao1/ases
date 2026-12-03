# Codex task 17 — Literature baseline: Recursive Language Models (RLM) as a harness group `R`

Read `AGENTS.md`, `docs/02-端到端设计.md` §4, `src/ases/bench/{runners,schema,cli_run,report,grade}.py`, `src/ases/compare/*`,
`src/ases/gateway/{proxy,client}.py`, `src/ases/agents/pi.py` (Docker + local runner patterns), `src/ases/ledger.py`,
`docs/portal/glossary.json` (group `R` is already defined there — do not edit that file).

## Why
The closest published work to ASES is *Recursive Language Models* (Zhang, Kraska, Khattab; arXiv 2512.24601, NeurIPS 2026):
the long input is a variable in a Python REPL; the root model never sees it whole, it writes code to inspect / split it
and calls a sub-model (`llm_query`) on pieces; it ends with `FINAL(answer)` or `FINAL_VAR(name)`. To claim anything
about ASES we must compare against it **under the same hard window invariant**. Implement its *harness* faithfully
(no post-training part) as a new group `R`, for read-only QA tasks (T2, T6, R6, U2), like B0.

## 1. Harness `src/ases/agents/rlm.py`
- Root loop: system prompt modelled on the paper's (describe: `context` variable, its type and size, `llm_query(prompt)`,
  `print` to observe, output truncation, finish with `FINAL(...)`/`FINAL_VAR(...)`); the user message has the question
  and context metadata only (total chars/tokens, number of files, list of the first N paths within budget). Each model
  reply may contain one or more ```repl``` blocks; execute them in order in a persistent REPL; feed back stdout
  (truncated to a configured max, e.g. 4,000 tokens per turn) as the next user message. Max iterations (default 30) and
  per-task caps via the existing fuse. Last iteration: instruct to answer now (mirrors ASES fairness: both get a final-step
  nudge; document this).
- `context`: for repository tasks a `dict[str, str]` relative path → text (same text-file selection as B0 / `scan_sources`;
  respect the task's source rules), plus `context_info`. Keep the paper's semantics otherwise.
- `llm_query(prompt: str) -> str`: one sub-call (no tools), run_id `<run_id>.sub`, same small window; if the prompt is
  too large the call is rejected by the proxy window check → return a clear error string to the code (do not crash).
  Optional `llm_query_batch(prompts)` with bounded parallelism (paper uses sequential; default sequential, flag for batch).
- **Every** call (root and sub) goes through the metering proxy with window = small window; root context is assembled
  with the same trimming policy rules as ASES's compose (oldest observations dropped first; fixed part over window → error).
- Sandbox: model-written code runs in a **separate process**, never in the ASES process:
  - default `DockerRepl`: `docker run --rm -i --network none --read-only --memory 1g --cpus 1 --pids-limit 128`,
    image `python:3.12-alpine` (configurable `ASES_RLM_IMAGE`), the context loaded from a read-only mounted JSON file,
    a small REPL driver script (mounted read-only) speaking JSON lines on stdin/stdout; `llm_query` inside the sandbox
    writes a request line and blocks for the parent's reply (the parent makes the metered call). No network in the
    container; no secrets passed in env.
  - `LocalRepl` (subprocess, same driver) for tests and environments without Docker, selected explicitly.
  - Per-execution timeout (e.g. 60 s), total timeout, output caps; kill the container/process on timeout or cancel.
- Result: final answer text (rendered like ASES QA answers so the existing grader works: `ANSWER=...` line), `meta.trace`
  with per-iteration entries `{step, action: "repl"|"final", code (≤ 600 chars), sub_calls, stdout_chars}` so the portal
  can show it.

## 2. Wiring
- Group `R` in runners (`ases run --groups ...R`), schema, report (secondary comparison C vs R using the existing paired
  machinery — not part of the frozen ecc-v1 protocol; `bench/protocols/ecc-v1.json` and formal.py unchanged), and
  `ases compare` (`--groups C,R` allowed for `--mode qa`; refuse for edit, like B0). Infra errors for Docker missing →
  `infra:` like Pi.
- Do not change behaviour of existing groups; ecc-v1 hashes and the 42K prompt fixture tests must pass.

## 3. Tests (hermetic: FakeClient / fake upstream, LocalRepl, no Docker)
Scripted root replies that (a) print context info, (b) chunk the files and call `llm_query` per chunk, (c) FINAL_VAR an
aggregated answer → graded correct on a tiny T2-like and T6-like fixture; window invariant (oversized sub-prompt →
error string returned to code, run continues); iteration cap + last-step nudge; sandbox timeout kills; no env secrets
reach the REPL (assert the env passed); Docker command line contains `--network none` and `--read-only`; ledger family
`.sub` attribution; `ases compare` with `R` (fake upstream).

## 4. Docs
`docs/02` §4.3 add group R (one paragraph: what, why, fairness notes — same model, same small window, same final-step
nudge, QA only). Do not edit docs/00, 01, 03, 05, 06, `docs/portal/*.json`. No portal code changes in this task.

Disk is tight (~470 MB). All tests pass. Do not commit. Summarize, including deviations from the paper and why.
