# Codex task 27 — Multi-SWE-bench Java (128 tasks) without Docker

Read `AGENTS.md`, `src/ases/bench/*.py`, `src/ases/bench/real/*.py`, `src/ases/bench/synth/tasks.py` (`prepare_workdir`), `src/ases/compare/{artifacts,source}.py`, `src/ases/core/{orchestrator,tools}.py`, `src/ases/cli.py`.
Reference, read-only, not a dependency and not to be copied wholesale (Apache-2.0; if you port a regex or a table, credit it in a comment): the official harness at `/tmp/msb/multi_swe_bench/harness/` —
`report.py`, `test_result.py`, `gen_report.py`, `repos/java/{fasterxml,google,alibaba,apache,elastic,googlecontainertools,mockito}/*.py`.
Dataset files (do not commit them): `~/.cache/ases-msb/*_dataset.jsonl` — 9 files, 128 rows (databind 42, logstash 38, core 18, fastjson2 6, mockito 6, gson 5, jib 5, dataformat-xml 5, dubbo 3).
Fields: org, repo, number, title, body, base{ref,sha}, resolved_issues[{number,title,body}], fix_patch, test_patch, fixed_tests, p2p_tests, f2p_tests, s2p_tests, n2p_tests, run_result, test_patch_result, fix_patch_result, instance_id, hints.

## Why
The user's company cannot use Docker, but has Linux, JDK/Maven, and internet or mirrors. The official evaluation is Docker-only. We want the same decision rule with locally installed JDKs. These scores are for our own C-vs-B comparison and are **not official leaderboard scores**; every report must say so.

## 1. Module `src/ases/bench/msb/`
- `dataset.py`: parse/validate rows; `ases msb fetch [--repos …] [--mirror URL]` downloads from `https://huggingface.co/datasets/ByteDance-Seed/Multi-SWE-bench/resolve/main/java/<file>` (urllib; `HF_ENDPOINT`/`--mirror` honoured; or `--from DIR` for files brought by hand)
  into `$ASES_MSB_DIR` (default `~/.cache/ases/msb`), and clones the 9 repos as bare mirrors (`git clone --mirror`, `--git-mirror URL` prefix override). Record sha256 of each dataset file in a manifest; pinned checksums for the files I have → tracked `bench/data/msb-java/manifest.json` (ids, repo, number, base sha, file sha256, build tool, JDK; **no** patches or issue text).
- `recipes.py`: per repo (and per PR where the official harness differs): JDK major (jackson-* 8, gson 11, dubbo 17, fastjson2 8, logstash 11, jib 11, mockito 21), build command (exactly the official test command), the SNAPSHOT-version `sed` fix-ups in pom.xml (jackson), env (`JAVA_TOOL_OPTIONS` UTF-8 + timezone where official), log parser kind, timeout.
- `logparse.py`: pure functions porting the official parsers (surefire "Tests run… in X", gson's older format, Gradle `> Task :x` / `A > b PASSED`). Must tolerate surefire variations across versions ("Time elapsed: 0.1 s - in X" / "-- in X", ANSI).
- `jdk.py`: find JDKs from `ASES_JDK_<N>` / `ASES_JDK_DIR/<N>` / `JAVA_HOME` / `/usr/lib/jvm/*`; Maven from `ASES_MAVEN`/PATH/`mvnw`; settings file `ASES_MAVEN_SETTINGS`, Gradle init script `ASES_GRADLE_INIT`; extra args `ASES_MAVEN_ARGS`. `ases msb doctor` lists in plain Chinese what is found/missing per repo and how many of the 128 tasks can run.
  (On this machine: JDK 8/11/17 in `~/.cache/ases-java/jdk/{8,11,17}`, Maven in `~/.cache/ases-java/maven`; no network in your sandbox, so builds will probably not resolve dependencies there. I will run real validation myself.)
- `workspace.py`: create a workdir from the mirror at `base.sha` **without git history that would leak the fix** (export tree, then fresh `git init` + one commit with neutral identity); apply the recipe's version fix-up before that commit. Never include test_patch, fix_patch, hints, or the PR body in anything the model sees.
- `grade.py` (in msb/, not the existing grade.py): model patch = diff of non-ignored files vs. base commit; changes to files touched by test_patch are dropped (recorded in meta), binary/build outputs excluded; in a **fresh** checkout apply the model patch then test_patch (test_patch must win; report `test_patch_conflict` as infra/invalid if it can't apply on the pristine tree), run the official test command, parse.
  Decision = the official rule, with `run`/`test` stages taken from the dataset's recorded results: (1) some test results were captured; (2) no test that the dataset records as PASS in the `test` stage is FAIL now; (3) every test in `fixed_tests` (f2p+s2p+n2p) must PASS now — check how the official `gen_report.py`/`report.py` decide "resolved" for a model patch, implement exactly that, and document it.
  Output success + detail (missing/failed tests, log tail) + log file path. Distinguish `infra:` (no JDK, dependency download failed, build timeout on the pristine fix) from model failure (compilation error in the patched code, failing tests).
- `ases msb validate --ids … [--stage test|fix] [--jobs N]`: run the *gold* patch (must be resolved) and the *empty* patch (must be unresolved) for tasks on this machine and write `validated.json` (environment fingerprint, per id: gold ok / empty ok / seconds). `ases msb run`/task conversion uses only ids whose gold run validated here, unless `--include-unvalidated`. This is
  how we make non-Docker scores trustworthy: tasks whose environment can't be reproduced are excluded for all groups alike, and the report lists how many were excluded and why.
- Optional speed: `--tests relevant` restricts Maven/Gradle to test classes from `fixed_tests` ∪ those touched by test_patch (`-Dtest=`), as a clearly labelled approximate mode ("快速判分，不检查其他测试是否被改坏"). Default = full official command.

## 2. Integration
- A new task type `J4` (edit task, real Java repo, graded by msb grader) in `schema.py`; `Task.repo = {"kind":"msb","id":…,"sha":…}`; nothing answer-bearing in `prompt`/`meta`/JSONL on disk (patches are looked up by id in the dataset dir only while grading).
- Prompt: repo name, issue title(s) + bodies from `resolved_issues` (official input), and an instruction to fix it, not to modify tests. Plain, identical for all groups.
- `ases msb tasks --out tasks.jsonl [--repos jackson-core,…] [--ids …] [--limit N]`; then plain `ases run --tasks tasks.jsonl --groups C,B …` works, including resume, infra handling and reports. `prepare_workdir` and `grade` dispatch on `repo.kind == "msb"` (dispatch only; do not change existing grading semantics).
- Group C in edit mode must work on these repos: `run_tests` inside the loop runs a *compile + existing relevant tests* command for the repo (never the hidden tests), with a bounded timeout and trimmed output (compiler errors first). Cap on runs per task configurable.
- Groups: C, B, A, C1 (B0/R are QA only).
- Report: per-repo table and overall, excluded tasks, and the sentence that these are not official scores.
- Pi/OpenCode (groups A/B) need `JAVA_HOME`, `PATH` (mvn), `HOME`-independent Maven cache in their environment to be a fair control: put it in the runner's env in an explicit allowlist (`Task`-level env), same as C's `run_tests`.

## 3. Docs
`docs/12-Java评测集.md`: short, plain Chinese: what the 128 tasks are, prerequisites, 5 commands (fetch → doctor → validate 5 → run 5 → run all), how the score is decided, limitations.

## Tests
Hermetic: tiny synthetic dataset rows + local git repo fixture + a fake `mvn` script that prints surefire-like logs depending on file contents. Cover: leak checks (no fix/test patch text, no git history, no PR body visible to the agent or in tasks.jsonl), parser samples for all kinds, decision rule (gold, empty, regressions, missing class), model editing test files, infra vs model failure, JDK discovery, download checksum mismatch, resume.
If the real dataset dir exists, do one non-test sanity script run: parse all 128 rows, print per-repo counts, and check that applying the *recorded* `fix_patch_result` through your decision function says resolved for 128/128 and the recorded `test_patch_result` says unresolved for 128/128. Report any exceptions.
