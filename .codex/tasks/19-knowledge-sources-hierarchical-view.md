# Codex task 19 — Beyond code: generic knowledge sources + addresses, mixed knowledge graph, hierarchical global view

Read `AGENTS.md`, `docs/08-ASES总体设计与路线.md` (key techniques 1 虚拟上下文地址空间, 2 按结构切分, 3 分层全局视图 — binding
intent), `docs/02-端到端设计.md` §3, §5, `src/ases/index/{codegraph,repomap,partition,cards}.py`,
`src/ases/core/{orchestrator,region_directory,experts,tools,repository_tools,index_cache}.py`, `src/ases/repository.py`.

## Why
ASES is meant for general R&D knowledge — code, design docs, requirements, API specs, configs, logs — not only Python
repos, and must scale toward 10^8 tokens with a whole-project view. Today the index is a Python-only code graph with a
one-level map. This task generalises the index layer (still harness-only, still deterministic, no model calls unless
explicitly enabled).

**Hard constraint:** existing T*/R* benchmark behaviour stays byte-identical by default (the 42K prompt fixture, ecc-v1
hashes, every existing test). New behaviour is opt-in via an index profile: `profile="code"` (today, default for
benchmarks) vs `profile="knowledge"` (new). `ases solve` / `ases compare` get `--index-profile {code,knowledge}`
(default `code` for now).

## 1. Knowledge sources and addresses (technique 1)
`src/ases/knowledge/` (stdlib only):
- `Address`: one canonical string grammar, parse/format round-trip, documented in docs/02:
  `path:L10-42`, `path#heading/sub-heading` (Markdown/RST heading path), `sym:pkg.mod.func`, `key:path#a.b.c` (JSON/YAML/
  TOML key path; YAML via a tiny safe subset parser or treat as text if unsure — no deps), `path` (whole file).
- `Source` adapters with a common protocol `units(path, text) -> list[Unit]` where `Unit{address, kind, title, tokens,
  refs: list[str]}`:
  - Python → reuse `codegraph` symbols (address `sym:`), refs from imports/calls.
  - Markdown / RST / plain text docs → sections by heading (address `path#...`), refs = mentioned code symbols /
    file paths / other doc anchors (deterministic matching against the known symbol and path sets; inline code spans
    and links first).
  - JSON / TOML (stdlib) / YAML (subset) / INI configs → top-level keys; refs = mentioned paths/symbols.
  - Other text files (by extension allow-list, size cap as `scan_sources`) → whole-file units.
- `resolve(workdir, address) -> text` with line numbers, bounded by a token budget (pagination hint when larger).
- Tool for the orchestrator (knowledge profile only): `read {"address": "..."}` (works for every address kind); keep
  `read_symbol` etc. as they are.

## 2. Mixed knowledge graph + partition (technique 2)
- `KnowledgeGraph`: nodes = files (with their units), weighted edges from unit refs across kinds (doc→code, code→code
  imports/calls as today, config→code). PageRank over it (reuse the existing implementation pattern).
- Partition: reuse the heap-based greedy merge + bin packing on this graph (refactor `partition.regions` to accept a
  generic weighted file graph; the code profile must produce exactly the same regions as today — test it on the fixture).
- Optional halo (`halo_tokens`, default 0): for each region, append the *signatures/headings* (not bodies) of the
  strongest cross-region neighbours, marked as "neighbour context". Expert prompts in the knowledge profile include it.

## 3. Hierarchical global view (technique 3)
- Build a deterministic tree: level 0 units → level 1 regions → level 2 region clusters (merge regions by inter-region
  edge weight until ≤ ~12 children per node) → … → root. Each node gets a **deterministic outline** (no LLM): title,
  size, top-k units by rank with addresses, top cross-node links. Optional LLM summaries per node (`summaries=True`,
  metered, run_id `<run>.index`, cached by content hash like `cards.py`), always keeping the addresses.
- Render the top of the tree within `map_max` as the orchestrator's map (knowledge profile); tool
  `expand {"node": "n3.1"}` returns that node's children outlines (paged), down to regions and units; `read` on a unit
  address returns the source.
- Incremental: node ids and outlines are stable for unchanged files (content-hash keyed); a changed file only
  re-renders its ancestors (test it).
- Must scale: build on the 10M synthetic repo (`bench gen-embed` output if present, else generate a 2M one in a temp dir)
  and report time and peak memory; keep it near-linear.

## 4. Index cache
Extend `core/index_cache.py` to cache the knowledge index per tree hash + profile (version-tagged).

## 5. Tests (hermetic, small fixtures)
Address grammar round-trip; each adapter on tiny fixtures (Markdown with nested headings and code spans referencing
symbols; JSON/TOML/YAML subset; plain text); doc→code edges; code-profile partition identical to today; halo content;
tree invariants (each level fits its budget, every unit reachable, ≤ fan-out), `expand` paging, incremental rebuild
touches only ancestors; orchestrator in knowledge profile with FakeClient: map → expand → read → answer on a mixed
fixture (docs state a rule, code violates it) — prove the tool flow works end to end. Existing tests unchanged.

## 6. Docs
`docs/02` new §5.7 "知识源、地址与分层全局视图" (grammar, adapters, tree, profiles). Do not edit docs/00, 01, 03, 05,
06, `docs/portal/*.json`; no portal code changes.

Do not change the T*/R* defaults. Disk is tight (~460 MB): generate scale repos in temp dirs and delete them. All tests
pass. Do not commit. Summarize, including scale numbers and deviations.
