# Codex task 03 — ASES index layer: code graph, deterministic tools, repo map, regions, file cards

Read `AGENTS.md` and `docs/02-端到端设计.md` §5.1–5.2 first. Use `ases.gateway.client` (LLMClient/FakeClient) and `ases.tokens` if present (if `ases.tokens` does not exist yet in your worktree, create `src/ases/tokens.py` with `estimate(text) -> int` = ceil(len(ascii)/3.2 + cjk_chars/1.2) and `truncate_to(text, max_tokens, marker)`; keep that signature).

All of this must work for any pure-Python repository (tests use small fixture packages you create in tmp dirs).

## 1. `src/ases/index/codegraph.py`
- `@dataclass Symbol`: `id` (dotted, e.g. `shop.pricing.quote`, methods `shop.cart.Cart.total`), `kind` ∈ {module, function, class, method, const}, `file` (relpath), `lineno`, `end_lineno`, `signature` (e.g. `def quote(amount: int, ctx: Context) -> int`), `doc` (first docstring line), `tokens` (estimate of its source), `value` (repr of literal value for consts, else "").
- `@dataclass CodeGraph` with `root`, `symbols: dict[str, Symbol]`, `imports: dict[str, set[str]]` (module→modules), `calls: dict[str, set[str]]` (caller→callees, resolved ids only), `unresolved_calls: dict[str, set[str]]`, `const_reads: dict[str, set[str]]` (function→const ids), `files: dict[str, int]` (relpath→tokens).
- `build(root: Path, include_tests: bool = False) -> CodeGraph` using `ast` only. Module id from path relative to root (`shop/pricing.py` → `shop.pricing`, `__init__.py` → package). Resolve:
  `import shop.tax as t` / `from shop import tax` / `from shop.tax import apply_vat [as v]` / same-module calls / `self.m()` inside a class / `ClassName(...)` → class; attribute chains `mod.func`, `mod.CONST`; relative imports.
  Const reads: bare names that resolve to module-level constants (same module or imported) and `mod.CONST` attributes. Module-level constants = simple `NAME = <expr>` / annotated assignments at module top level (record `ast.unparse` of the value, max 200 chars).
- Methods on `CodeGraph`: `source(sym_id) -> str`; `callers(sym_id) -> list[str]`; `callees(sym_id) -> list[str]`; `consts_used(sym_id) -> list[Symbol]`; `impact(sym_id) -> list[str]` (transitive callers, sorted); `resolve(name) -> list[str]` (exact id, suffix match on `.name`, or case-insensitive substring; best first); `module_symbols(module_id)`; `pagerank(iterations=30) -> dict[str, float]` over call+import edges; `to_json()/from_json()`; and `save(path)/load(path)`.
- Everything sorted/deterministic.

## 2. `src/ases/core/tools.py` (deterministic, lossless context tools)
- `read_symbol(graph, sym_id, max_tokens=1500) -> str`: header `# <id>  (<file>:<lineno>-<end_lineno>)`, the source, then `Constants used:` lines `NAME = value   [<const id> @ file:line]`, then `Calls:` lines `<callee id> @ file:line — <signature>`; truncate (via tokens.truncate_to) to max_tokens. Unknown id → suggestions from `resolve`.
- `grep(root, pattern, max_hits=30, glob="*.py") -> str`: regex search, lines `relpath:lineno: text` (strip, max 160 chars each), plus `(N more hits)`.
- `run_tests(workdir, args=("tests",), timeout=180) -> TestRun` (`ok: bool`, `summary: str`, `raw_tail: str`): runs `sys.executable -m pytest -q -x -p no:cacheprovider <args>` in workdir; summary contains failing test ids and the last frames of each traceback (file:line + code + error), capped at ~1500 tokens.
- `list_files(graph) -> str`: relpath + tokens, sorted.

## 3. `src/ases/index/repomap.py`
`render(graph, cards: dict[str, str] | None = None, budget_tokens: int = 3500) -> str`: one block per module file: `## <relpath> (~N tok)` + card text (if any) + public top-level signatures (functions/classes, one per line, no bodies). If over budget, degrade progressively by lowest module pagerank: drop signatures to names-only, then to just the header+card. Must never exceed budget (assert in tests). Deterministic.

## 4. `src/ases/index/partition.py`
`@dataclass Region(id: str, files: list[str], tokens: int)`; `regions(graph, cap_tokens: int = 5500) -> list[Region]`: weighted file graph (weight = number of call + import + const-read edges between files); greedy agglomerative merging of the heaviest edges while the merged size ≤ cap; then bin-pack leftovers (first-fit decreasing) into regions ≤ cap; a single file larger than cap becomes its own region (flag `oversized=True` field). Region ids `r0..rn` ordered by first file path. Also `region_of(regions, relpath) -> str`.

## 5. `src/ases/index/cards.py`
`build_cards(graph, llm: LLMClient, *, run_id: str, window: int, cache_dir: Path, max_words: int = 60) -> dict[str, str]`:
- One call per file (system: "You summarize source files for a code map…"; user: file path + source), asking for ≤ max_words: responsibility, key public functions, notable constants/branches. If the file is larger than `window - 1500` tokens, summarize chunks (split on top-level defs) then merge with one more call.
- Cache: `cache_dir/<sha256(content)>.txt`; on cache hit no LLM call.
- Every call must satisfy `tokens.estimate(prompt) + max_tokens <= window` (assert before calling).

## 6. `src/ases/core/protocol.py`
Dataclasses used by the orchestrator: `Evidence(file: str, line: int, text: str = "")`, `Note(kind: str, content: str, evidence: list[Evidence])` with `render() -> str`, `Action` (parsed orchestrator JSON: `action` ∈ {read_symbol, grep, ask_region, callers, answer, plan, done}, plus `args: dict`) with `parse_action(text) -> Action` that tolerates code fences / leading prose and returns `Action("invalid", {"error": ...})` on failure.

## Tests (hermetic, fast)
Create fixture packages in tmp dirs (2–4 modules with cross-module calls via `from pkg import mod`, aliased imports, a class with methods, constants with the same name in two modules).
- `tests/test_codegraph.py`: symbols & kinds & linenos; call resolution for each import style; const reads incl. same-name constants resolved to the right module; impact/callers; resolve; JSON round-trip; determinism.
- `tests/test_tools.py`: read_symbol contents (constants with values, calls) & truncation; grep; run_tests ok/fail summary (fixture with a passing and a failing test).
- `tests/test_repomap.py`: budget never exceeded for several budgets; includes signatures when budget allows.
- `tests/test_partition.py`: every file in exactly one region; caps respected (except oversized); strongly coupled files land together; deterministic.
- `tests/test_cards.py`: FakeClient called once per file, cache hit avoids calls, chunking path for a big file, budget assertion.
- `tests/test_protocol.py`: parse_action variants.

Do not commit. Run the full suite at the end and report.

## Integration constraints (added by the lead; binding)
- `src/ases/core/orchestrator.py`, `src/ases/core/experts.py` and `tests/test_orchestrator.py` already exist on main and consume your APIs exactly as specified above
  (`codegraph.build(root)`, `tools.read_symbol(g, id, max_tokens=)`, `tools.grep(root, pattern, max_hits=)`, `tools.run_tests(workdir)` → `.ok/.summary`,
  `partition.regions(graph, cap_tokens=)` → `Region.id/.files/.tokens`, `repomap.render(graph, cards, budget_tokens=)`,
  `build_cards(graph, llm, run_id=, window=, cache_dir=)`, `protocol.parse_action(text) -> Action` with `.action` and `.args`).
  Do not change those files except to fix a genuine bug (report it). When you are done, `tests/test_orchestrator.py` must run (no longer skipped) and pass.
- `parse_action` must accept **any** non-empty string action name (the orchestrator also uses `impact`, `run_tests`, `replace`, `delegate`);
  the orchestrator itself rejects unknown actions. Return `Action("invalid", {"error": ...})` only when no JSON object / no `action` key can be parsed.
  It should also surface a `scratchpad` string if present (as `Action.scratchpad`, default "").
- Repos in experiments are ~180K tokens (≈ 60 modules); `build()` on such a repo must take < 2 s.
