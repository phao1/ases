# Codex task 22 — Pluggable model endpoints (company-internal free models, no DeepSeek assumptions)

Read `AGENTS.md`, `src/ases/config.py`, `src/ases/gateway/{proxy,client}.py`, `src/ases/ledger.py`, `src/ases/cli.py`,
`src/ases/cli_solve.py`, `src/ases/bench/{cli_run,runners,formal,report}.py`, `src/ases/compare/*.py`,
`src/ases/portal.py`, `src/ases/agents/pi.py`, `.gitignore`, and the related tests.

## Why
Experiments move to a company network: an internal, free, OpenAI-compatible model API with up to a 1M window. Today the
code assumes DeepSeek: the key is only read from `DEEPSEEK_API_KEY`, unknown models are billed at DeepSeek prices (which
trips the dollar fuses), the gateway always injects `thinking: {"type":"disabled"}`, peak pricing is applied, and rate
limits are never retried. The GitHub repo is PUBLIC: no real endpoint or key may ever end up in a tracked file, log,
report, job directory or portal page.

## 1. `src/ases/models.py` — model profiles
Frozen dataclass `ModelProfile`:
- `name` (`[A-Za-z0-9._-]{1,64}`), `base_url` (http/https, optional path such as `/v1`; same validation as the gateway's
  `_url_upstream`), `model` (upstream id, may contain `/` and `:`), `context_window` (int), `max_output` (int, optional),
  `label` (display text), `free` / prices (`price_cache_hit`, `price_input`, `price_output` USD per 1M, all default 0),
- `api_key_env` (name of an environment variable) or `api_key_file` (path to a file holding only the key); both optional
  (some internal endpoints need no key). The key itself is never a field and never in `repr`.
- `extra_body` (JSON object merged into chat requests, request fields win... except keys listed in `drop_params`),
  `drop_params` (list of request fields to remove, e.g. `response_format`, `temperature`, `stream_options`),
- `extra_headers` (values may be `env:NAME` so secrets stay in the environment),
- `token_param`: `"max_tokens"` (default) or `"max_completion_tokens"`,
- `ca_file` (PEM for an internal CA), `verify_tls` (default true), `timeout_s` (default 600),
- `max_retries` (default 4), `max_concurrency` (default 0 = unlimited).

Profiles are loaded from JSON: `--models-file`, else `$ASES_MODELS_FILE`, else `<repo>/models.local.json` (gitignore it),
else `~/.config/ases/models.json`. Unknown fields are errors with a clear message naming the profile and field (never the
value). Provide `models.example.json` (tracked; placeholder host `https://model.example.internal/v1`), with two
profiles: one needing a key, one without. A built-in `deepseek-flash` profile reproduces today's behaviour exactly
(prices, peak multiplier, `thinking` disabled, `DEEPSEEK_API_KEY`, api.deepseek.com) and stays the default when nothing is
configured, so every existing test, frozen protocol and command keeps working. `ASES_MODEL`, `ASES_UPSTREAM_HOST`,
`ASES_UPSTREAM_BASE_URL`, `--upstream-base-url`, `--api-key-env` keep working.
Selection: `--model-profile NAME`, else `$ASES_MODEL_PROFILE`, else the file's `"default"`, else built-in.

Also detect DeepSeek peak pricing only for the built-in DeepSeek models. A model without a price is **$0**, never DeepSeek
prices (change `config.cost_usd` accordingly; keep DeepSeek results identical).

## 2. Gateway
`make_server` gains `profile: ModelProfile | None`. With a profile it: rewrites `model`, applies
extra_body/drop_params/token_param/headers/CA, omits `Authorization` when there is no key, and:
- **Retries** 429 (unless it is our own budget response), 502, 503, 504 and connection failures up to `max_retries`, with
  exponential backoff + `Retry-After` (cap 60 s), interruptible by `cancelled`. A retried request is one ledger entry with
  `retries: n`; the final status is recorded. Built-in DeepSeek profile keeps zero retries (frozen protocol).
  Do not hold the per-family lock longer than today's behaviour requires; do not count retries against the call caps.
- **Concurrency**: at most `max_concurrency` upstream requests at a time across the server.
- **Missing usage**: if a 2xx reply has no usable `usage`, estimate prompt/completion tokens with `ases.tokens.estimate`
  over the request messages/tools and the reply text, enforce the window with the estimate, and mark
  `usage_estimated: true` (as well as the existing `unmetered`) so reports can say so. Built-in profile unchanged.
- **OpenAI-style cache accounting**: `usage.prompt_tokens_details.cached_tokens` counts as cache_hit when the DeepSeek
  fields are absent.
- **Context-length errors from upstream** (400/413 whose body mentions `context_length_exceeded`, "maximum context
  length", "context window", "too long", "exceeds" + "token"): normalise to our `_overflow` response so the client raises
  `ContextOverflow`. Only with a non-built-in profile.
- **json_mode unsupported**: if upstream answers 400 and the body mentions `response_format`, retry once without
  `response_format` and remember that for the server's lifetime.
- Reasoning models: replies may contain `reasoning_content` or inline `<think>…</think>`. The gateway stays transparent;
  `ProxyClient` strips a leading `<think>…</think>` block (also an unterminated one → empty text) from `text`. An empty
  text with `finish_reason == "length"` must surface in the run as a clear error/hint ("reply was cut off before any
  answer; raise max_output or disable thinking"), not as a wrong answer silently. Provide `min_output` on the profile
  (default 0): `max_tokens` is raised to at least this value, but never beyond what fits in the route's window.
- HTTP proxies: internal endpoints are reached directly (as now). No change.
Dollar fuses stay; with a $0 model the per-task **call** caps remain the fuse. `--budget 0` with a free model must not
block (budget checks apply only if the model has a price). Keep DeepSeek semantics identical.

## 3. Wire it everywhere
`ases run`, `ases compare`, `ases portal serve`, `ases solve`, `ases proxy` (whatever the proxy command is called), and the Pi runners
(`model`, window ≤ `context_window`). `--models-file/--model-profile` on each. A requested window larger than the
profile's `context_window` is refused up front with a clear message naming the group, the window and the limit.
`ases run` also gains `--small-window`, `--big-window`, and `--index-profile {code,knowledge}` (defaults = today's).
`exp.json` / job.json record `model`, `model_profile` (name only) and `context_window`; resuming an experiment with a
different model or profile is refused as today for `model`. The Redactor must also redact the active profile's key,
base_url host and extra header values in job artifacts and API responses.
Do not touch `src/ases/bench/formal.py` frozen-protocol behaviour or `bench/protocols/ecc-v1.json`.

## 4. `ases models`
- `ases models list` — name, label, model id, window, price (“free”), key configured yes/no. Never prints the key or URL
  credentials.
- `ases models test NAME [--full]` — via an in-process gateway: (1) a short completion; (2) usage present?; (3) json mode;
  (4) tool calling (one function tool; the reply must contain a tool call) — needed by the Pi kernel; (5) streaming (SSE) with usage; `--full` adds (6)
  a long-context probe at 50% and 90% of `context_window` with a needle question (prints exactly how many tokens are sent;
  ask nothing). Print one line per check in plain Chinese: ✓/✗/! + what it means + how to fix. Exit non-zero if a
  required check (1, 4) fails. `--json` for machine output.
Also `ases models init` — write `models.local.json` from prompts or flags (`--name --base-url --model --window
--api-key-env`), refusing to overwrite without `--force`.

## Tests
Hermetic: an in-process fake upstream HTTP server on 127.0.0.1 is fine. Cover each behaviour above, including: no secret
or base_url in exp.json, job.json, results, reports, ledger, stderr; DeepSeek default unchanged byte-for-byte for the
request rewrite; $0 model with budget 0; 429 retry with Retry-After; missing usage; json_mode fallback; `<think>` stripping.

## Out of scope
Docker-free runners (task 23), portal UI (task 24). Do not edit docs except adding `docs/10-公司内部运行指南.md` §"模型接入"
(short, plain Chinese: copy the example, fill in 4 fields, `ases models test`).
