# Codex task 01 — window-enforcement layer: ledger, tokens, gateway proxy, Pi runner, CLI

Read `AGENTS.md` and `docs/02-端到端设计.md` §3 first. Existing contracts you must use unchanged:
`src/ases/config.py`, `src/ases/gateway/client.py` (ProxyClient/FakeClient/ContextOverflow/BudgetExhausted/gateway_base_url).
Reference implementation of the probe proxy and Pi wrapper: `experiments/00-agent-window-probe/` (meter_proxy.py, run_probe.sh, window-guard.ts). Productize it.

## Deliverables
1. `src/ases/ledger.py`
   - `class Ledger(path: Path)`: append-only JSONL, safe for concurrent writers (use `fcntl.flock`).
   - `record(entry: dict) -> None`, `entries(run_id: str | None = None) -> list[dict]`,
     `summary(run_id: str) -> dict` with keys `n_calls, rejected, max_prompt_tokens, prompt_tokens, completion_tokens, cache_hit, cache_miss, cost_usd, secs`,
     `total_cost() -> float` (sum over all entries).
2. `src/ases/tokens.py`
   - `estimate(text: str) -> int` — chars-per-token heuristic: ASCII ~3.2 chars/token, CJK ~1.2 chars/token (count CJK separately). Module-level `CHARS_PER_TOKEN = 3.2` that `calibrate` can update.
   - `calibrate(samples: list[tuple[int, int]]) -> float` (pairs of (ascii_chars, actual_tokens)), sets and returns the new ratio (ignore empty input).
   - `truncate_to(text: str, max_tokens: int, marker: str = "\n[...truncated]") -> str`, `head_lines(text: str, n: int) -> str`.
3. `src/ases/gateway/proxy.py`
   - Routes: `/r/<run_id>/w/<window>/v1/<rest>` → upstream `/v1/<rest>`; also accept `/v1/<rest>` (run_id="default", window=0 meaning no cap). Support GET and POST.
   - Upstream is injectable for tests: `Upstream = Callable[[str, str, bytes | None, dict], tuple[int, list[tuple[str, str]], bytes]]` (method, path, body, headers) → (status, headers, body). Default implementation uses `http.client.HTTPSConnection(config.UPSTREAM_HOST)`.
   - Always replace the client's Authorization with `Bearer <server key>`; the server key is passed to `make_server(...)`; never log it.
   - Request rewriting (JSON bodies with `messages`): if `no_think` (default True) set `thinking={"type":"disabled"}`; if `stream` is true set `stream_options.include_usage=true`.
   - Parse usage from a JSON response or from SSE `data:` lines (last object having `usage`).
   - Hard cap: if window>0 and `usage.prompt_tokens > window` → discard upstream body, respond 400 with
     `{"error":{"message":"This model's maximum context length is {window} tokens. However, you requested {n} tokens in the messages. Please reduce the length of the messages.","type":"invalid_request_error","code":"context_length_exceeded"}}`.
   - Budget breaker: before forwarding, if `ledger.total_cost() >= budget_usd` → 429 `{"error":{"message":"ASES budget exhausted","type":"budget_exhausted","code":"budget_exhausted"}}` and record an entry with `status=429, budget_exhausted=true`.
   - Ledger entry per POST: `ts, run_id, window, model, status, rejected, n_msgs, n_tools, req_bytes, max_tokens, prompt_tokens, completion_tokens, cache_hit, cache_miss, cost_usd, peak, secs`. Cost via `config.cost_usd` with `config.is_peak()`; cache fields from `prompt_cache_hit_tokens`/`prompt_cache_miss_tokens` (fallback: miss = prompt_tokens).
   - Strip hop-by-hop headers (`transfer-encoding, content-length, connection, content-encoding`) and set Content-Length.
   - `make_server(port, key, ledger, budget_usd, *, no_think=True, upstream=None) -> ThreadingHTTPServer` and `serve(...)` (blocking).
4. `src/ases/agents/window-guard.ts` — copy of the probe extension (keep env knobs `PI_GUARD_MAX_CALLS`, `PI_GUARD_RESULT_CHARS`).
5. `src/ases/agents/pi.py` — `PiConfig`, `AgentResult`, `PiRunner` per design §3.4, plus:
   - `scaled(window: int, **overrides) -> PiConfig`: base at 10K = reserve 2500, keep 2000, guard_result_chars 6000, max_output 2000; scale linearly with window (max_output capped at 4096).
   - Pure helpers (unit-tested): `models_json(cfg, base_url, model) -> str`, `settings_json(cfg) -> str`, `docker_cmd(cfg, *, workdir, home, run_id, prompt_env_name, base_url, model, image) -> list[str]`.
     Pi flags: `--print --mode json --offline --no-approve --no-skills --no-prompt-templates --no-themes --no-mcp --no-context-files --no-extensions -e /agent/window-guard.ts --provider sca --model <model>` plus `--tools <tools>` if set and `--append-system-prompt <text>` if set. Prompt is passed via an env var and piped on stdin inside `sh -c` (see probe). Env: `HOME=/agent, PI_CODING_AGENT_DIR=/agent/pi, PI_OFFLINE=1, PI_TELEMETRY=0, SCA_MODEL_KEY=dummy`, guard knobs. Use `--network host`.
   - `PiRunner.run(...)`: create `home/pi/{models.json,settings.json}`, copy the guard, `docker run -d`, poll until exit or timeout (kill on timeout), save `docker logs` to `log_path`, `docker rm`; `final_text` = text of the last assistant message in Pi's JSON event stream (parse defensively). Not unit tested (needs Docker) — keep it thin.
   - `cleanup(path)`: remove a directory that may contain root-owned files by running `docker run --rm -v <parent>:/d python:3.12-alpine rm -rf /d/<name>`; fall back to `shutil.rmtree`.
6. `src/ases/cli.py` — argparse with subcommands:
   - `proxy [--port] [--env-file .env] [--ledger runs/ledger.jsonl] [--budget USD] [--think]`: read `DEEPSEEK_API_KEY` from the env file (simple KEY=VALUE parser, do not print values) or the environment, then serve.
   - `ledger [--ledger] [--run RUN_ID]`: print summary/total cost as JSON.
   - Structure it so other modules can add subcommands: `cli.register(name, help, add_args_fn, handler_fn)` or a simple list of `(name, setup)` — document it in the module docstring.

## Tests (must pass, hermetic)
- `tests/test_ledger.py`: record/entries/summary/total_cost, concurrent appends from threads.
- `tests/test_tokens.py`: estimate monotonic, CJK heavier, truncate_to respects budget, calibrate.
- `tests/test_proxy.py`: run `make_server` on port 0 in a thread with a fake upstream; use `ProxyClient` (port from server) to verify: thinking injected and server key forwarded (client key ignored); usage recorded with run_id/window from the route; over-window response → `ContextOverflow` and ledger `rejected=true`; budget exhausted → `BudgetExhausted`; SSE usage parsing; `/v1/...` default route.
- `tests/test_pi.py`: `scaled(10000)` and `scaled(50000)` values; models/settings JSON content; docker_cmd contains guard flags, tools, base_url, never contains a real key.

Do not commit. When done, run the full test suite and report.
