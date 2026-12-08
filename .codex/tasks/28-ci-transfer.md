# Codex task 28 — CI, and export/import of run results between machines

Read `AGENTS.md`, `.gitignore`, `src/ases/cli.py`, `src/ases/compare/privacy.py`, `src/ases/bench/{cli_run,report,runners}.py`,
`src/ases/portal.py`, `scripts/build_portal.py`, `scripts/portal_jobs.py`.

## 1. GitHub Actions `.github/workflows/test.yml`
On push to main and pull_request: ubuntu-latest, Python 3.12, `pip install pytest`, run the whole suite
(`python -m pytest -q`), `permissions: contents: read`, 20-minute timeout, pip cache not needed. Add a step that rebuilds
nothing and needs no secrets. Make sure the suite really passes in a clean clone without `.venv`, `runs/`, Docker images,
node, `.env` or git history (shallow clone, detached HEAD, git identity unset): fix tests that silently assume them. Verify by copying tracked files
(`git ls-files`) to a temp dir, `git init` + commit there, and running the suite.

## 2. `ases export` / `ases import`
Experiments will run on a company machine and results must be carried to another machine (and old results backed up), so:
- `ases export --out results.zip [PATH ...]` (default: everything under `runs/`): deterministic zip (sorted names, fixed
  timestamps) of result artifacts only: `results.jsonl`, `ledger.jsonl`, `exp.json`, `job.json`, `events.jsonl`,
  `report.*`, `fidelity.json`, `handoffs/*.jsonl`, `tasks.jsonl`, `pi-logs.tgz` (only with `--with-logs`). Never workdirs, `pristine`, repo snapshots, caches,
  `.env`, model files, symlinks. `manifest.json`: sha256 + size of every file, tool version/commit, counts per experiment.
- **Sanitising** (on by default): secrets (`sk-…`, `Bearer …`, long tokens, `*_API_KEY=` values, the values of configured
  key env vars), absolute home paths → `~`, hostnames/URLs/IPs other than `127.0.0.1`/`localhost`/well-known public hosts
  (github.com, huggingface.co, maven central, api.deepseek.com) → `<host>`, e-mail addresses → `<email>`. JSON stays
  valid JSON: sanitise decoded string values, not raw bytes. `--summary-only` drops answers, prompts, diffs, trace details and handoff texts and
  keeps only numbers, ids, groups, success, errors (class of error), token/time/cost series — for sharing results about private company code.
  `--check` reports what would be redacted and exits non-zero when something suspicious remains.
- `ases import results.zip [--into runs/imported/<zip-stem>]`: verify the manifest and hashes, refuse path traversal,
  absolute paths, symlinks, duplicate names, unexpected file names, > 2 GB total or > 1000:1 ratio; refuse to overwrite. Imported experiments work
  with `ases report` and the portal builder the same as local ones (the portal should find `runs/imported/**/exp.json`
  and compare jobs if this is a small change; otherwise say so).
Hermetic tests for all of it, including a secrets fixture that asserts none survive, determinism, and zip attacks.
Add a section "结果带回来" in a new file `docs/11-结果导出与导入.md` (short, plain Chinese).
