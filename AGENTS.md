# AGENTS.md — conventions for coding agents (Codex etc.) working on ASES

Read `docs/02-端到端设计.md` first; it is the spec. Interfaces there are binding.

## Rules
- Python 3.12, **standard library only** at runtime. Dev dependency: pytest. Do not add other deps.
- Code lives in `src/ases/`, tests in `tests/`. Run tests with `.venv/bin/python -m pytest` (or `python3 -m pytest` if a venv is not present).
- Tests must be hermetic: **no network, no Docker, no real LLM calls**. Use `ases.gateway.client.FakeClient` for LLM behaviour and temp dirs for files.
- Never read, print, or copy `.env` or any API key. Never write secrets into logs, fixtures, or docs.
- Do not modify files under `bench/data/**/heldout*`, and do not change grading semantics in `src/ases/bench/grade.py` unless the task spec says so.
- Keep modules small and typed (dataclasses + type hints). Prefer pure functions; isolate I/O.
- Deterministic: anything generated from a seed must be byte-identical across runs.
- Do not edit `docs/00-*` or `docs/01-*`. Update `docs/02-*` only if the task spec asks.
- When done: all tests pass, then summarize what you changed and any deviations from the spec.
