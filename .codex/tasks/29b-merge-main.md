# Codex task 29b — merge `main` into `codex/29`

The worktree contains an in-progress `git merge main` (main brings Task 30: interface/table/log knowledge types, `Techniques.split`, the 1M edit suite). Specs: `.codex/tasks/29-*.md`, `.codex/tasks/30-*.md`.
Resolve every conflict keeping **all** behaviour of both sides, and fix the semantic conflicts git does not flag, in particular:
- `SourceReader.read` may now return a `LogRange` (no `.file`), and coverage is keyed by `reader.coverage_key(address)` with `reader.covered(...)`: audit every use in `recursive_expert.py`, `answer_review.py`, `review_source.py`, `source_blocks.py`, `experts.py`, `blackboard.py` (`cites`, `can_review`). A log file in a region must enter the recursive split as its bounded summary/template view, never as the whole file; `Coverage` must be honest about it; a quote from a log range must be verifiable in an adjudication.
- Virtual sources (log summaries, `api:`/`table:` addresses) must work as evidence in adjudication and in item verification.
- `recursive` × `split=question`: the question-specific regions must be recursively splittable; region ids resolve.
- `Techniques.to_dict`/`for_resume`/`parse`: one coherent mechanism (both branches added one): old results without the new keys resume; byte-identical result rows for all-auto runs.
- sub-experts must append `STRUCTURED_ADDRESSES` under the same condition as ordinary experts.
Add tests for these interactions (hermetic). Keep the frozen-prompt and byte-identical-index tests unchanged and passing.
Run the complete test suite until it passes, remove all conflict markers. Do not commit, do not abort the merge.
