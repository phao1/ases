# Task 35 — `ases-agent` on the evaluation platform: survive real models, run tests, honest limits

Branch `codex/35`, based on `origin/eval` + `main`. Read first: `docs/reviews/eval-platform/api-guide.md` §7 (the binary
contract), `docs/15-评测平台二进制.md`, `src/ases/eval_agent.py`, `eval_stream.py`, `eval_tools.py`, `eval_transport.py`,
`src/ases/cli_solve.py` (`solve_workspace`), `src/ases/core/orchestrator.py` (`_solve_edit`, `_take_turn`, `_compose`, `_system`).

A reviewer ran the current agent as a subprocess against a mock model gateway. The launch argv, stdout protocol, SIGTERM and
proxy handling already satisfy the contract; keep them working. The defects below were reproduced. Remember: **on the
platform nobody can set environment variables for our binary**, so every default must be right on its own.

## Defects to fix (all reproduced unless marked)

1. **One imperfect model reply kills the whole attempt** (exit 1, no patch). Make each of these a recoverable step: the model
   gets an observation that explains the problem, and the loop goes on.
   - two or more tool calls in one reply (gateways often ignore `parallel_tool_calls:false`): run the first one, tell the model
     the others were not run. The exchange replayed upstream must contain only the executed call.
   - malformed/truncated JSON in tool arguments, arguments that are not an object, missing id, unknown tool name. Do not replay
     a malformed call upstream (the Anthropic translation would fail on it).
   - empty content with `finish_reason=length` (`ReplyTruncated`).
   - HTTP 500 and other 5xx from upstream: retry (the gateway retries only 429/502/503/504 today).
   - a reply in plain prose without an action: tell the model how to act. If the next reply is prose again and files have been
     changed, accept it as `done` with that text as the summary (tool-calling models normally end with prose).
   Stop with an error only after 8 consecutive unusable replies. Behaviour of the bench runners and `ases solve` must not
   change because of this item (implement it in the eval client or behind an opt-in argument).
2. **Output allowance is 1500 tokens** → thinking models die on the first call, and any Write/Edit above ~1500 tokens is cut.
   In the eval agent use `max_tokens = 16384` for every model call (orchestrator and experts).
3. **Context overflow kills the attempt.** `_compose` budgets the raw text; the gateway counts the JSON-escaped request plus
   tools plus the replayed exchange, so a filled window is refused ("maximum context length is 100000 … requested 100003").
   (a) The orchestrator must be given a window that leaves room for the output allowance, the tool schemas and the replayed
   exchange, while the gateway keeps the full window. (b) On `ContextOverflow` in a standalone run, recompose the prompt
   with a smaller budget (e.g. ×0.85, up to 3 tries) before giving up. Non-standalone runs keep today's behaviour.
4. **30 steps / 60 calls / $0.15 caps are far below what SWE tasks need** (the native agent has no cap but the 50-minute timeout).
   Plumb `max_steps` through `solve()`/`solve_workspace()`; eval agent: 200 steps, 800 calls, no dollar cap. When the step or
   call limit is reached, emit the `result` line with `subtype:"error_max_turns"`, keep exit code 1.
5. **No way to run anything.** Add a `Bash` tool (action `bash`, args `command`, optional `timeout` seconds), available only
   when the caller opts in (eval agent does; `ases solve`, bench and portal do not).
   - `bash -c` (fall back to `sh -c`) in the task workdir, stdin closed, own process group; default timeout 120 s, max 600 s;
     on timeout, SIGTERM/exception kill the whole group. Merge stderr into stdout. Read output without unbounded memory;
     keep head and tail when it is long; report the exit code. Never raises into the loop.
   - child environment: drop the model endpoint and credential variables (`OPENAI_*`, `ANTHROPIC_*`, `OPENCODE_CONFIG*`,
     `ASES_*`), PyInstaller/staticx variables (`_PYI*`, `_MEI*`, `STATICX_*`), and restore `LD_LIBRARY_PATH` (item 6).
     Keep proxy and CA variables.
   - a command can change files: detect changed/added/removed paths and go through the same invalidation as an edit
     (board/index), and count it as `edited`. Detection must be cheap (stat snapshot), must ignore `.git` etc.
   - Prompt: with bash available and no test command configured, the tool list must not offer `run_tests` nor say "only after
     run_tests passes" (today it tells the model tests exist and then answers "No test command configured"). Say instead:
     find and run the relevant tests with bash, reproduce the problem first, check the fix before done.
6. **PyInstaller's `LD_LIBRARY_PATH=/tmp/_MEI…` leaks into child processes** (verified with a fake `git`). The container's own git,
   Python, Java etc. would load our bundled libraries. At startup of the frozen program restore `LD_LIBRARY_PATH` from
   `LD_LIBRARY_PATH_ORIG` (or remove it) in `os.environ`, before any subprocess starts.
7. **Model ID sent upstream.** `myai/<id>` is an OpenCode route: native OpenCode strips the provider segment and calls the
   gateway with `<id>`, and the guide says the Anthropic channel rejects the `myai/` prefix. Send the ID without the
   `myai/` prefix (also strip a first segment that is a provider key in the supplied OpenCode config). If the upstream answers
   400/404 and its body is about the model, retry once with the original string and remember which one works.
   Stream `system.init.model` keeps what was passed on the command line.
8. **Placeholder keys corrupt code.** With `OPENAI_API_KEY=EMPTY` the edit `value = EMPTY` was written to disk as
   `value = [REDACTED]`. Redact a key or path prefix only if it can be a secret: at least 12 characters and not a
   well-known placeholder. Applies to the agent's redactor and to what the local gateway does to model replies in this
   mode. Real keys must stay redacted in stdout and stderr.
9. **Absolute paths are refused.** Prompts say the repository is at `/app`, so models pass `/app/src/x.py`. Where the path is under
   the task workdir, treat it as relative in Read/Edit/Write/LS/Grep and in `read` addresses. Anything else stays refused.
10. **Mixed protocol confuses models.** The system prompt says "Reply with exactly ONE JSON object and nothing else", the user turn
    ends with "Reply with one JSON object", and then 5 of ~14 actions are functions. In tool mode expose every available edit-mode action as a
    function (read_symbol, callers, impact, read, expand, ask_region, consult, board, done, plus Read/Edit/Write/LS/Grep/Bash),
    each with an optional `scratchpad` string, and make the instructions consistent: call exactly one function per turn. The
    scratchpad is ASES's long-term memory and is lost today whenever a function is called: it must be stored.
    A reply with the old JSON object is still accepted. When the replayed tool result is cut at 512 tokens, say that the full
    result is in the latest Observation. If Write targets an existing file, the message must say to use Edit.
11. **Finishing with no change** is graded as failed without judging. If `done` arrives and nothing was changed, refuse once with a clear
    message; accept the second time.
12. **Index rebuild on every edit**: 3400-file repo: 74 s to build, 58 s after each edit, out of 50 minutes. In the eval agent, do
    not rebuild right after an edit: mark it stale and rebuild when the next action actually reads the index (read_symbol, callers, impact,
    expand, ask_region, consult, symbol addresses). Board invalidation still happens at once. Opt-in; other callers unchanged.
13. **Hardening.** `_AttemptTerminated` must not be catchable by `except RuntimeError/Exception` in the orchestrator (derive from
    BaseException, ignore further SIGTERMs while finishing). Any unexpected exception still ends with a `result` line and exit 1.
    A missing `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` file produces a stderr warning, not a failure. Force UTF-8
    with `backslashreplace` on stdout/stderr.
14. **Launch shapes.** Also accept the cc form `ases-agent -p "<prompt>" --model M --dangerously-skip-permissions` (guide §7), and a prompt
    that starts with `-` in `run --model M "<prompt>"` (today "-mfoo crashes…" is eaten as an option).

## Constraints
- AGENTS.md rules. Stdlib only. Do not touch `bench/`, `src/ases/bench/`, formal protocols or portal/eval-platform client files
  (`eval_platform.py`, `eval_tasks.py`, `eval_mock.py`, `eval_catalog.py`, `portal.py`, `scripts/portal*` — another worker edits those).
- Runs that do not opt in must behave exactly as before (bench groups are compared across versions). Say so with tests.
- Prefer small additions over rewriting the orchestrator.

## Tests and acceptance
- Hermetic pytest coverage for each item (no sockets; your sandbox blocks loopback). Extend `tests/test_eval_agent.py` or add files.
- Add `scripts/e2e/eval_agent_contract.py` (stdlib): starts a mock model gateway on loopback, runs the agent as a subprocess
  (`--binary PATH`, default: this interpreter with `-m ases.eval_agent`), checks items 1–14 that are observable from outside (argv, stream-json shape,
  patch on disk, requests received), prints a PASS/FAIL table, exits nonzero on failure. Start from
  `.codex/out/35-probe.py` (the reviewer's probe; copy what is useful, do not commit that path). You cannot run it in the
  sandbox; the reviewer will.
- Update `docs/15-评测平台二进制.md` (Chinese, plain) for changed behaviour only.
- Full suite passes. Final message: changed files, per-item status, deviations.
