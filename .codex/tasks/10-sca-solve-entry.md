# Codex task 10 — `ases solve`: a standalone entry point for embedding ASES as an SCA agent backend (P1)

Read `AGENTS.md`, `docs/07-SCA集成设计.md` (the design — binding), `docs/02-端到端设计.md` §3 and §5, and
`src/ases/{cli.py,config.py}`, `src/ases/gateway/{proxy,client}.py`, `src/ases/agents/pi.py`,
`src/ases/core/orchestrator.py`. Do not touch `~/projects/SuperCLoudAgent` (P2 is a separate, approved-later step).

## Constraints
- Stdlib only; hermetic tests (a local fake upstream HTTP server on 127.0.0.1 is fine — existing proxy tests do this).
- Existing behaviour byte-identical: the 42K prompt fixture, ecc-v1 task hashes, every existing test.
- Never print or log the API key; redact it from any captured subprocess output (`[REDACTED]`).

## 1. Configurable upstream for the metering proxy
`make_server(..., upstream=None)` currently forwards to `https://{config.UPSTREAM_HOST}`. Add an
`upstream_base_url: str | None` option (scheme + host + optional port + optional path prefix, e.g.
`http://gateway:4000/v1` or `https://api.deepseek.com`): requests to `/<run_id>/<window>/chat/completions` are
forwarded to `<base>/chat/completions` with `Authorization: Bearer <key>`. http and https both supported. When not
given, behaviour is exactly today's. Usage parsing, window rejection, ledger, fuse, unmetered marking unchanged.

## 2. Local (non-Docker) Pi runner
`ases.agents.pi.LocalPiRunner(pi_bin: str, node_bin: str | None = None, runs_dir: Path, port: int)` with the same
`run(workdir, prompt, cfg, *, run_id) -> AgentResult` contract as `PiRunner`: same `models.json` / `settings.json`
/ `window-guard.ts` files in a temp home, same env vars (`PI_GUARD_*`, `PI_OFFLINE`, `PI_TELEMETRY`, `HOME`,
`PI_CODING_AGENT_DIR`), same Pi args, base URL = the local proxy (`127.0.0.1`), run as a subprocess with timeout
(kill the process group on timeout), stdout JSON log parsed with the existing `_final_text`. Share code with
`PiRunner` instead of duplicating (factor the config/arg building). Test with a fake `pi` script (a small Python
script placed on PATH in a temp dir that reads stdin and prints Pi-style JSON events).

## 3. `python -m ases solve`
```
ases solve --workdir DIR (--prompt TEXT | --prompt-file F | --prompt-env VAR) [--mode edit|qa] [--window 200000]
           --upstream-base-url URL --api-key-env VAR [--model deepseek-flash] [--pi-bin pi] [--node-bin node]
           [--state-dir DIR] [--session-id ID] [--budget-usd 2.0] [--max-calls 300] [--events -|FILE]
```
- Builds a `Task` from the prompt (edit → type `"T3"`, `tools_mode="full"`; qa → `"T2"`, `tools_mode="readonly"`;
  no hidden tests, no answer), starts the metering proxy in-process on an ephemeral port with the configurable
  upstream and a ledger under `--state-dir` (default `<workdir>/.ases`), and runs `orchestrator.solve` with
  `ProxyClient` and `LocalPiRunner`. Per-task caps from `--budget-usd/--max-calls` (feed `config.Budget` via the same
  mechanism the runners use; do not change runner semantics).
- **Index cache**: store the built index under `--state-dir/index/<tree_sha256>` (hash over tracked source files,
  excluding `.ases/`, `.git/`, `__pycache__`) and reuse it when the tree hash matches (pickle is fine for a local
  cache; version-tag it).
- **Session**: `--session-id` resumes: read `--state-dir/sessions/<id>.json` (previous prompts, final messages,
  scratchpad) and prepend a compact "previous turns" section to the task prompt (bounded to ≤ 5% of the window).
  A new session gets a fresh id (`ases-<12 hex>`), written at the end of the turn.
- **Events (JSONL)** to `--events` (default stdout), one object per line, flushed immediately:
  `{"type":"session_started","session_id":...}` first; `{"type":"activity","kind":..., "detail":...}` for every
  orchestrator action (tool name + short args, ≤ 300 chars) and every Pi worker run (start/end, exit code);
  `{"type":"usage","input_tokens":...,"cached_input_tokens":...,"output_tokens":...}` once at the end (ledger family
  totals, since this attempt); `{"type":"message","text":...}`; `{"type":"turn_completed","final_message":...,
  "answer":...|null,"calls":N,"cost_usd":X,"max_delivered_tokens":M,"window":W}` last. On failure:
  `{"type":"error","message":...}` then exit code 1 (budget exhausted → exit 3, window/overflow problems → exit 4).
  Activity events need a small callback hook in the orchestrator loop (`on_event: Callable[[dict], None] | None =
  None`, default None → no behaviour change).
- Human-readable logs go to stderr only.

## 4. Tests (hermetic)
- proxy forwards to an http fake upstream with a path prefix; https path unchanged (existing tests);
- LocalPiRunner with a fake pi script: config files written, env passed, timeout kills, key redacted;
- `ases solve` end-to-end on a fixture repo with the fake upstream scripted to return orchestrator actions
  (edit mode: a delegate to the fake Pi which edits a file; qa mode: answer) → event sequence and schema, exit codes,
  ledger written, window invariant enforced (a fake response over the window → rejected, error event, exit 4);
- index cache hit on the second run (no rebuild — assert via a counter/monkeypatch); session resume prepends history.

## 5. Docs
Update `docs/07-SCA集成设计.md` §3 table: mark P1 as implemented, and add a short "如何在 SCA 沙箱里调用" example
(command line + event sample). Add a line to `docs/02` §2 code layout for the new pieces.

All tests pass. Do not commit. Summarize changes and deviations.
