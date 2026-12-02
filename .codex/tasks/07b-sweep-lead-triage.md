# Codex task 07b — follow-up to 07 (you are on branch codex/07, task 07 is committed): make the sweep lead useful

Review finding (architect): in `src/ases/core/sweep.py` the lead call can neither add nor drop candidates and
`_reduce` re-appends everything the lead omitted, so the lead's output always equals the deterministic `_union` of
its input — it costs money and changes nothing. Also the budget check in the reduction loop uses the raw candidate
list instead of the deduplicated union, so leads are called even when the union already fits.

Change the design to:
1. **Deterministic first.** Always `_union` before every budget check. If the union fits the observation budget,
   make no lead call.
2. **Compact rendering second (still no LLM).** If it does not fit, render candidates with at most the first 2
   evidence locations each; if still too large, go to 3.
3. **Lead = triage (filter, never invent).** Pack candidates into batches as now. The lead prompt
   (`LEAD_SYSTEM`) asks it to keep only candidates whose evidence describes a concrete deviation (a line that
   behaves differently from its docstring / its sibling helpers) and to drop duplicates, vague or evidence-free
   items; output `{"keep": ["exact candidate name", ...], "drop": [{"candidate": "...", "reason": "<= 12 words"}]}`.
   Validation: names not present in the batch input are ignored (counted as `invented`); input names that
   appear in neither list are **kept** (fail-safe). Repeat level by level (depth ≤ `MAX_LEAD_DEPTH`) on the kept
   set until it fits.
4. **Nothing silently lost.** The observation ends with `Dropped by lead (N): name1, name2, …` (names only,
   truncated with "… and K more" if needed) so the orchestrator can still `read_symbol` them, and reports
   `invented` counts under Failures if > 0.
5. Tests (FakeClient): union fits → 0 lead calls; compact rendering fits → 0 lead calls; triage drops with a
   scripted lead → dropped names listed, invented names ignored, omitted names kept; multi-level reduction under a
   tiny window; every call ≤ window; `.lead` run ids. Keep the ≤ 12-region byte-identical fixture test green.
6. Update `docs/02` §5.6 to describe this (Chinese, 2–4 lines).

All tests must pass. Do not commit. Summarize.
