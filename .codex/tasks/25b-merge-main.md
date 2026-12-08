# Codex task 25b — resolve the merge of `main` into `codex/25`

The worktree contains an in-progress `git merge main` (main brings tasks 22 model profiles, 23 source mode/kernels, 26 Java index, 28 export/import). Specs: `.codex/tasks/{22,23,25,26,28}*.md`.
Resolve every conflict (pi.py, cli_run.py, runners.py, cli.py, compare/engine.py, compare/spec.py, core/orchestrator.py, knowledge/resolve.py) so that **all** behaviour of both sides is kept; also fix semantic conflicts that git did not flag (e.g. `ases ablate` must offer and forward the same model / kernel / isolation / window options as `ases run`, record them, refuse mismatched resumes; techniques must also reach Java/knowledge index paths; free models and budget 0).
Drop code on the 25 side that main has superseded (e.g. a `model=` parameter for PiRunner if the profile does it). Keep "auto = byte-identical prompts" tests and "Python-only byte-identical index" tests passing.
`ases ablate` with a free model must not split or block on the budget.
Remove all conflict markers and `git add` is not necessary. Run the complete test suite until it passes. Do not commit.
