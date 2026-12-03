# Codex task 18 — Context communication protocol + shared blackboard with versions and dependency invalidation

Read `AGENTS.md`, `docs/08-ASES总体设计与路线.md` (key techniques 4 上下文间通信协议, 5 共享状态与一致性 — binding intent),
`docs/02-端到端设计.md` §3–§4.8, `src/ases/core/{protocol,experts,sweep,orchestrator,tools,handoff}.py`,
`src/ases/bench/{runners,fidelity}.py`, `src/ases/cli_solve.py`, `src/ases/compare/*`.

## Why
Today contexts talk through free text: an expert returns `answer/evidence/outside_dependencies` JSON that the orchestrator
reads once and then must squeeze into a ≤250-word scratchpad; older observations are dropped. Consequences (research
questions 8 and 9): findings get lost between contexts, nobody knows what an expert did *not* see, a claim made at step 3
is not invalidated when the file is edited at step 12, and two experts can contradict each other silently. Related work
(blackboard multi-agent systems, MemGPT-style memory, multi-agent memory consistency) keeps a shared store but without
addresses with content versions; that is what we add here. Harness only, no model changes.

**Hard constraint:** opt-in via `protocol="v2"` (default `"v1"` = today). With v1 everything is byte-identical (42K prompt
fixture, ecc-v1 hashes, all existing tests). `ases solve` / `ases compare` / `ases run` get `--protocol {v1,v2}`;
results rows record `meta.protocol`. Group letters do not change; the variant is a run option (like window).

## 1. Message protocol (technique 4) — `src/ases/core/messages.py`
- `Claim{id, text, addresses: list[str], confidence: "high"|"medium"|"low", basis: "read"|"inferred"}` and
  `ContextMessage{src, dst, kind: "finding"|"answer"|"request"|"refute", claims, coverage: {seen: [address], unseen:
  [address]}, requests: [address]}` with `to_json/from_json` and a compact `render(budget_tokens)` for prompts that never
  drops `unseen` and `requests` (they are the anti-loss signal) — truncates claim text first, then low-confidence claims,
  and states how many were cut.
- Addresses: use the address grammar of task 19 if merged (`src/ases/knowledge/address.py`), else `path:Lx-y` /
  `sym:dotted` and keep it in one small module so it can be switched later.
- v2 expert prompts (normal + sweep) ask for this schema; `coverage.seen/unseen` are **filled by the harness** from what was
  actually loaded (never trusted from the model); claims whose addresses lie outside `seen` are downgraded to `inferred`.
  Robust parsing: malformed → one `finding` with the raw text truncated, `confidence: low`.
- `requests`: an expert may name addresses it needs (outside its region). The harness resolves up to N (default 3)
  automatically within the expert's remaining budget and re-asks once (one hop, metered, run_id `<run>.expert`);
  otherwise requests are forwarded to the orchestrator.

## 2. Shared blackboard (technique 5) — `src/ases/core/blackboard.py`
- Entries `{id, claim, addresses, address_hashes, author, step, status: proposed|verified|refuted|stale|conflict,
  version, supersedes}`; `address_hashes` = sha256 of the exact text span at write time (file + line range, or symbol
  source) so validity can be checked later.
- Writes: experts' claims → `proposed`; orchestrator tools that read primary source covering a claim's address
  (`read_symbol`, `read`) → orchestrator may `verify`/`refute` via a tool `board {"op": "verify"|"refute"|"note", "id":
  ..., "reason": ...}`; edits (`replace`, delegate diffs) → every entry whose span hash changed becomes `stale`
  (dependency invalidation, recompute hashes on the changed files only).
- Conflicts: two non-stale entries on overlapping addresses with contradicting verdicts (e.g. one says function X
  violates the rule, another says it does not; detect via normalised item names + polarity fields in the claim schema,
  not NLP) → both `conflict`, surfaced at the top of the board view until resolved.
- Prompt view: in v2 the orchestrator prompt gets a budgeted `BOARD` section (conflicts, then verified, then proposed,
  then counts of stale/refuted), rendered deterministically by id order within each class; the scratchpad stays but its
  rules say facts belong on the board. `board {"op": "query", "filter": "..."}` pages the rest.
- Answer gate (v2): when the orchestrator answers a list question, items with no `verified` entry are reported in
  `meta.unverified_items` (no behaviour change to the answer itself; the fidelity tool reads it).
- Persistence: board snapshot JSON at the end of each run in the run's state/job dir (`board/<run_id>.json`), small
  (addresses + hashes, claim text ≤300 chars). Handoff recorder (task 16) logs board writes as `claim` events with
  verdicts.

## 3. Evaluation without spending
- `python -m ases fidelity` (task 16) must accept v2 runs and report per-stage losses split by protocol.
- Replay harness `tests/` + `scripts/`: a FakeClient scenario set (≥5 scripted multi-step stories) showing the problems the
  protocol prevents: (a) expert finding dropped from the scratchpad later still reaches the answer via the board; (b)
  edit invalidates a stale claim and the orchestrator re-reads; (c) two experts conflict → surfaced; (d) unseen files of a
  region are visible to the orchestrator and lead to a follow-up; (e) expert request resolved by one hop. Each asserts
  the outcome differs between v1 and v2 in the expected direction. These are mechanism tests, not benchmark claims.

## 4. Tests (hermetic)
Schema round-trip; render budget never drops `unseen`/`requests`; harness-filled coverage overrides model claims;
downgrade to `inferred`; request one-hop with budget; hashes & stale on edit; conflict detection; board view budget and
determinism; answer gate; v1 byte-identical (prompt fixture, ecc-v1 hashes); the 5 scenarios above.

## 5. Docs
`docs/02` new §4.9 "上下文间通信协议与共享黑板" (schema, board lifecycle, invalidation, how to run v2). Do not edit
docs/00, 01, 03, 05, 06, `docs/portal/*.json`; no portal code changes.

Disk is tight (~440 MB). All tests pass. Do not commit. Summarize, including deviations.
