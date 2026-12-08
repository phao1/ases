import json
import re
from pathlib import Path

import pytest

from ases import tokens
from ases.bench.fidelity_code import trace_addresses
from ases.bench.schema import Task
from ases.core import index_cache, orchestrator as orch, repository_tools, tools
from ases.core.handoff import Address, HandoffRecorder, read_events
from ases.core.handoff_context import OrchestratorHandoff, PromptView, source_addresses
from ases.core.protocol import Action
from ases.core.protocol_run import ProtocolRun, ToolResult
from ases.gateway.client import FakeClient
from ases.index import codegraph


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _addresses(text: str) -> tuple[Address, ...]:
    return source_addresses("grep", text)


def _action(action: str, **args: object) -> str:
    return json.dumps({"action": action, "args": args}, ensure_ascii=False)


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = tmp_path_factory.mktemp("wide-grep")
    counts = {"shop/audit.py": 880, "shop/regions.py": 50, "shop/returns.py": 70,
              **{f"shop/zone{i:03}/策略.py": 40 for i in range(200)}}
    wanted = {"shop/regions.py": 18, "shop/returns.py": 43}
    for path, count in counts.items():
        _write(root, path, "".join(
            f"def {'wanted' if line == wanted.get(path) else 'rule'}_{line}(): pass  # 审计\n"
            for line in range(1, count + 1)))
    expected = [Address(path, line, line) for line in range(1, 881)
                for path in sorted(counts) if line <= counts[path]]
    return root, expected


@pytest.mark.parametrize("window", [10_000, 100_000, 200_000])
def test_wide_grep_pages_cover_all_hits_in_file_rotation(shop, window):
    root, expected = shop
    budgets = orch.Budgets.for_window(window)
    state = orch.LoopState("")
    pattern = r"^(def |class )"
    page = 1
    delivered = []
    while True:
        args = {"pattern": pattern} if page == 1 else {"page": page, "pattern": pattern}
        action = Action("grep", args)
        result = orch.grep_observation(action, root, budgets)
        heading, *body = result.text.splitlines()
        shown = _addresses(result.text)
        first, last, current, pages = map(int, re.search(r"Showing (\d+)-(\d+) \(page (\d+) of (\d+)\)", heading).groups())
        assert heading.startswith("9000 matches in 203 files.")
        assert (first, last, current) == (len(delivered) + 1, len(delivered) + len(shown), page)
        assert (f"Next: page={page + 1}, or narrow with path=..." in heading) is (page < pages)
        orch._observe(state, action, result.text, budgets)
        full = orch._observation_head(action) + result.text
        assert state.observations[-1] == full
        size = tokens.estimate(full)
        assert size <= budgets.obs_max
        if page == 1:
            assert size <= budgets.obs_max // 3
            overview = body[:len(body) - len(shown)]
            assert overview[0] == "Top matches by file and directory:"
            assert tokens.estimate("\n".join(overview)) <= size // 3
            for path in ("shop/regions.py", "shop/returns.py"):
                assert any(row.endswith((path, "  shop/")) for row in overview)
            assert "shop/audit.py" in overview[2]
            assert len({address.location for address in shown}) > 1
            assert result == orch.grep_observation(Action("grep", {"page": 1, **args}), root, budgets)
        elif page == 2:
            assert size > budgets.obs_max // 3
            assert "Top matches" not in result.text
        delivered.extend(shown)
        if page == pages:
            break
        page += 1
    assert delivered == expected
    out_of_range = orch.grep_observation(Action("grep", {"pattern": pattern, "page": page + 1}), root, budgets)
    assert f"Use page=1 through page={page}." in out_of_range.text and not out_of_range.hits


def test_narrow_and_files_output_find_late_matches(shop):
    root, _ = shop
    pattern = r"^(def |class )"
    narrowed = tools.grep(root, pattern, path="./shop/returns.py")
    assert "shop/returns.py:43: def wanted_43" in narrowed
    assert narrowed.splitlines()[0] == "70 matches in 1 files. Showing 1-70."
    assert len(_addresses(narrowed)) == 70
    files = tools.grep(root, pattern, output="files", max_tokens=9750)
    assert files.splitlines()[:4] == ["9000 matches in 203 files. Showing files 1-203.",
                                     "  880  shop/audit.py", "  70  shop/returns.py", "  50  shop/regions.py"]
    assert not _addresses(files)


def test_file_counts_page_by_count_then_path(tmp_path):
    counts = [(i % 5 + 1, f"counts/{i:03}.py") for i in range(65)]
    for count, name in counts:
        _write(tmp_path, name, "match\n" * count)
    page = 1
    rows = []
    while True:
        result = tools.grep(tmp_path, "match", output="files", page=page, max_tokens=180)
        assert result.startswith("195 matches in 65 files. Showing files ")
        assert not _addresses(result) and tokens.estimate(result) <= 180
        rows.extend(line.strip().split(maxsplit=1) for line in result.splitlines()[1:])
        if "Next: " not in result:
            break
        page += 1
    assert [(int(count), path) for count, path in rows] == sorted(counts, key=lambda item: (-item[0], item[1]))


@pytest.mark.parametrize("grep", [tools.grep, repository_tools.grep])
def test_scope_with_paths_globs_and_exclusions(tmp_path, grep):
    names = ("shop/returns.py", "shop/regions.py", "shop/ext_01/one.py", "shop/ext_01/inner/deep.py",
             "shop/ext_02/two.py", "shop/ext_03/three.py")
    for name in names:
        _write(tmp_path, name, "MaTcH\nother\n")
    assert not _addresses(grep(tmp_path, "match", path="./shop/returns.py"))
    result = grep(tmp_path, "match", ignore_case=True, path=["./shop/returns.py", "shop/ext_0*/", "**/one.py"],
                  exclude=["shop/ext_02", "**/three.py"])
    assert result.startswith("3 matches in 3 files.")
    assert {address.location for address in _addresses(result)} == {names[i] for i in (0, 2, 3)}
    assert {address.location for address in _addresses(grep(tmp_path, "MaTcH", path="shop/*.py"))} == set(names[:2])
    miss = grep(tmp_path, "match", path="./shop/retunrs.py")
    assert "No searchable paths matched path" in miss and "shop/returns.py" in miss


def test_repository_policy_applies_to_search_and_suggestions(tmp_path):
    root = tmp_path / "repo"
    visible = _write(root, "src/visible.py", "match\n")
    outside = _write(tmp_path, "outside/outside.py", "match outside\n")
    hidden = _write(root, ".visible.py", "match\n")
    omitted = _write(root, "src/omitted.py", "match omitted\n")
    _write(root, "restricted/deep.toml", "match restricted\n")
    for name in (".env", ".env.local.py", ".env.backup/nested.py", "node_modules/hidden.py"):
        _write(root, name, "match private fixture\n")
    _write(root, "logs/trace.txt", "match log\n")
    _write(root, "src/exclude.py", "match excluded\n")
    (root / "external.py").symlink_to(outside)
    (root / "internal.py").symlink_to(visible)
    (root / "link-dir").symlink_to(outside.parent, target_is_directory=True)

    options = {"omit": (omitted, Path("restricted")), "exclude": "src/exclude.py"}
    code = tools.grep(root, "match", **options)
    assert {address.location for address in _addresses(code)} == {"src/visible.py"}
    result = repository_tools.grep(root, "match", skip_logs=True, **options)
    assert {address.location for address in _addresses(result)} == {hidden.name, "src/visible.py"}
    assert "logs/trace.txt:1" in repository_tools.grep(root, "match", **options)
    for name in (".env*", "src/omitted.py", "restricted/", "**/trace.txt", "node_modules/",
                 "link-dir/**", "external.py", "internal.py", "src/exclude.py"):
        result = repository_tools.grep(root, "match", path=name, skip_logs=True, **options)
        assert result.startswith("0 matches in 0 files. No searchable paths matched path.")
        assert "src/visible.py" in result
        assert all(secret not in result for secret in (".env", "restricted", "omitted", "trace.txt",
                                                       "exclude.py", "node_modules", "external.py", "internal.py"))


@pytest.mark.parametrize(("args", "message"), [
    ({}, "pattern must be"), ({"pattern": 4}, "regular expression string"),
    ({"pattern": "["}, "valid regular expression"), ({"pattern": "x{99999999999999}"}, "valid regular expression"),
    ({"page": 0}, "positive integer"), ({"page": -2}, "positive integer"),
    ({"page": "2"}, "positive integer"), ({"page": True}, "positive integer"),
    ({"path": ["src/", 4]}, "repository-relative"), ({"path": "../outside.py"}, "repository-relative"),
    ({"path": "source/../test.py"}, "repository-relative"), ({"path": "/outside.py"}, "repository-relative"),
    ({"path": "C:/outside.py"}, "repository-relative"), ({"exclude": "../outside.py"}, "repository-relative"),
    ({"exclude": "src/\0"}, "repository-relative"), ({"path": None}, "repository-relative"),
    ({"ignore_case": "true"}, "true or false"), ({"output": ["list"]}, '"lines" or "files"'),
    ({"max_hits": 2}, "Use pattern, path, exclude"),
])
def test_invalid_arguments_explain_valid_forms(tmp_path, args, message):
    args = {"pattern": "test", **args} if args else args
    for grep in (tools.grep, repository_tools.grep):
        assert message in grep(tmp_path, **args)


def test_empty_repo_and_zero_width_patterns(tmp_path):
    assert tools.grep(tmp_path, "") == "0 matches in 0 files."
    _write(tmp_path, "rows.py", "abc\n\nrest")
    assert _addresses(tools.grep(tmp_path, "^", path="./")) == tuple(Address("rows.py", i, i) for i in (1, 2, 3))
    assert _addresses(tools.grep(tmp_path, "(?=bc)")) == (Address("rows.py", 1, 1),)
    assert "Use page=1" in tools.grep(tmp_path, "^", page=2)


def test_long_lines_show_the_match_and_cap_the_excerpt(tmp_path):
    _write(tmp_path, "huge.py", "x" * 600_000 + "NEEDLE" + "例" * 170_000 + "\n")
    _write(tmp_path, "long.txt", "例" * 20_000 + "NEEDLE" + "字" * 20_000 + "\n")
    for grep, name in ((tools.grep, "huge.py"), (repository_tools.grep, "long.txt")):
        for pattern in ("NEEDLE", "(?=NEEDLE)"):
            result = grep(tmp_path, pattern, path=name)
            line = result.splitlines()[1].removeprefix(f"{name}:1: ")
            assert len(line) == 160 and line.startswith("…") and line.endswith("…")
            assert 60 < line.index("NEEDLE") < 100


def test_java_and_knowledge_use_their_searchable_sources(tmp_path):
    _write(tmp_path, "java/Rule.java", "class Rule {} // needle\n")
    _write(tmp_path, "java/pom.xml", "<version>needle</version>\n")
    _write(tmp_path, "java/target/gen/Rule.java", "// needle\n")
    _write(tmp_path, "settings.toml", "value = 'needle'\n")
    _write(tmp_path, "config/nested/limits.toml", "value = 'needle'\n")
    _write(tmp_path, "docs/manual.md", "# Rules\nneedle\n")
    _write(tmp_path, "logs/raw.txt", "needle\n")
    private = _write(tmp_path, "config/omitted.toml", "value = 'needle'\n")
    code = tools.grep(tmp_path, "needle", path=["**/*.java", "java/pom.xml", "**/*.toml"])
    assert {addr.location for addr in _addresses(code)} == {"java/Rule.java", "java/pom.xml"}
    task = Task("grep-knowledge", "T2", 0, 0, "Find the settings.")
    index = orch.build_index(tmp_path, llm=None, run_id="knowledge", window=10_000, profile="knowledge",
                             omit=(private,))
    client = FakeClient([_action("grep", pattern="needle", path=["**/*.toml", "docs/", "logs/"]),
                         _action("answer", value=1)])
    recorder = HandoffRecorder(tmp_path / "run.jsonl", "knowledge")
    outcome = orch.solve_qa(task, tmp_path, index, llm=client, run_id="knowledge", window=10_000,
                            recorder=recorder, multi_agent=False)
    expected = {Address(name, line, line) for name, line in
                [("settings.toml", 1), ("config/nested/limits.toml", 1), ("docs/manual.md", 2)]}
    loads = {address for event in read_events(recorder.path) if event.src == "tool:grep" for address in event.addresses}
    assert loads == expected
    assert trace_addresses(outcome.meta["trace"], index.graph, 10_000, tools_version=outcome.meta["tools_version"],
                           all_sources=True, skip_logs=True, omit=(private,)) == expected


def test_unversioned_replay_keeps_first_25_hits(tmp_path):
    _write(tmp_path, "a.py", "# match\n" * 40)
    _write(tmp_path, "b.py", "# MATCH\n")
    graph = codegraph.build(tmp_path)
    trace = [{"action": "grep", "args": {"pattern": "match", "path": ["b.py"], "ignore_case": True}}]
    assert trace_addresses(trace, graph, 10_000) == {Address("a.py", i, i) for i in range(1, 26)}
    assert trace_addresses(trace, graph, 10_000, tools_version=2) == {Address("b.py", 1, 1)}


def test_user_file_grep_carries_omissions_from_cached_code_index(tmp_path):
    _write(tmp_path, "public.txt", "visible sample\n")
    omitted = _write(tmp_path, "private.txt", "omitted sample\n")
    state = tmp_path / "state"
    _write(state, "output.txt", "omitted sample\n")
    options = {"omit": (omitted,), "run_id": "scope", "window": 10_000}
    index_cache.load_or_build(tmp_path, state, **options)
    idx = index_cache.load_or_build(tmp_path, state, **options)
    client = FakeClient([_action("grep", pattern="sample"),
                         _action("grep", pattern="sample", path="private.txt"),
                         _action("answer", value="found")])
    task = Task("user-grep", "U2", 0, 0, "Find a sample.")
    orch.solve_qa(task, tmp_path, idx, llm=client, run_id="scope", window=10_000, multi_agent=False)
    last = client.calls[-1]["messages"][1]["content"]
    assert "public.txt:1: visible sample" in last
    assert "Nearest searchable paths: public.txt" in last
    assert "omitted sample" not in last and "state/output.txt" not in last


def test_orchestrator_narrows_pages_and_records_loaded_lines(tmp_path):
    path = "shop/returns.py"
    _write(tmp_path, path, "".join(f"def rule_{i:03}(): return {i}  # MATCH\n" for i in range(1, 401)))
    _write(tmp_path, "shop/regions.py", "# MATCH\n")
    task = Task("grep-qa", "T2", 0, 0, "Find the returns rules.")
    idx = orch.build_index(tmp_path, llm=None, run_id="grep", window=10_000)
    scope = [path, *(f"shop/unused_folder_{i}/file.py" for i in range(20))]
    narrowed = {"pattern": "match", "path": scope, "ignore_case": True}
    assert len(str(scope)) > 300
    first = orch.grep_observation(Action("grep", narrowed), tmp_path, idx.budgets)
    second = orch.grep_observation(Action("grep", {**narrowed, "page": 2}), tmp_path, idx.budgets)
    first_lines, second_lines = _addresses(first.text), _addresses(second.text)
    assert tokens.estimate(first.text) > idx.budgets.obs_max // 3
    assert first_lines[-1].end + 1 == second_lines[0].start and second_lines[-1].end < 400
    visible = f"{path}:L{second_lines[0].start}-{second_lines[0].end}"
    unseen = f"{path}:L400-400"
    client = FakeClient([
        _action("grep", pattern="MATCH", output="files"),
        _action("grep", **narrowed), _action("grep", **narrowed, page=2),
        _action("board", op="note", addresses=[visible], text="A rule on the second page."),
        _action("board", op="verify", id="c000001", reason="Observed the full rule line."),
        _action("board", op="note", addresses=[unseen], text="A rule outside the shown pages."),
        _action("board", op="verify", id="c000002", reason="Check coverage."),
        _action("answer", value=1),
    ])
    state = tmp_path / ".ases"
    recorder = HandoffRecorder(state / "run.jsonl", "grep")
    outcome = orch.solve_qa(task, tmp_path, idx, llm=client, run_id="grep", window=10_000, protocol="v2",
                            state_dir=state, recorder=recorder, multi_agent=False)
    assert outcome.answer == 1 and outcome.meta["tools_version"] == 2
    prompts = [call["messages"][1]["content"] for call in client.calls]
    assert "Showing files 1-2." in prompts[1] and first.text in prompts[2] and second.text in prompts[3]
    assert "Read the primary source covering every address" in prompts[-1]
    entries = json.loads((state / "board/grep.json").read_text())["entries"]
    assert [entry["status"] for entry in entries] == ["verified", "proposed"]
    loads = [event.addresses for event in read_events(recorder.path) if event.src == "tool:grep"]
    assert loads == [first_lines, second_lines]
    trace = json.loads(json.dumps(outcome.meta["trace"]))
    assert trace[1]["args"]["path"] == trace[2]["args"]["path"] == scope
    assert trace_addresses(trace, idx.graph, 10_000, tools_version=2) == set(first_lines + second_lines)


def test_only_complete_delivered_rows_load_and_edits_invalidate_board_coverage(tmp_path):
    source = _write(tmp_path, "a.py", "# hit ordinary\n# hit " + "x" * 500 + "\n")
    _write(tmp_path, "b.py", "# hit second file\n")
    graph = codegraph.build(tmp_path)
    recorder = HandoffRecorder(tmp_path / "handoff.jsonl", "grep")
    handoff = OrchestratorHandoff(recorder)
    run = ProtocolRun(tmp_path, recorder, omit=(), large_python=True)
    budgets = orch.Budgets.for_window(10_000)
    action = Action("grep", {"pattern": "hit"})
    page = orch.grep_observation(action, tmp_path, budgets)
    heading = orch._observation_head(action)
    state = orch.LoopState("")
    orch._observe(state, action, ToolResult(page.text, grep=page), budgets, handoff, run)
    end, _ = page.hits[0]
    view = PromptView([heading + page.text[:end + 7] + "\n[...truncated]"])
    run.delivered(view, 1, 0, graph=graph)
    handoff.prompt(view, 1, 0)
    assert run._read == {"a.py": ((0, len("# hit ordinary\n")),)}
    assert [e.addresses for e in read_events(recorder.path)] == [(Address("a.py", 1, 1),)]

    watched = run.watch()
    source.write_text("# changed\n# hit " + "x" * 500 + "\n", encoding="utf-8")
    run.invalidate(run.changed(watched), graph, step=2)
    view = PromptView(state.observations)
    run.delivered(view, 3, 0, graph=graph)
    handoff.prompt(view, 3, 0)
    assert run._read == {"b.py": ((0, len("# hit second file\n")),)}
    assert [e.addresses for e in read_events(recorder.path)] == [
        (Address("a.py", 1, 1),), (Address("b.py", 1, 1), Address("a.py", 2, 2)),
    ]


def test_glob_without_a_slash_matches_at_any_depth(tmp_path):
    for name in ("top.py", "a/one.py", "a/b/two.py", "a/b/three.txt"):
        _write(tmp_path, name, "match\n")
    found = {address.location for address in _addresses(repository_tools.grep(tmp_path, "match", path="*.py"))}
    assert found == {"top.py", "a/one.py", "a/b/two.py"}
    assert "a/b/two.py" not in repository_tools.grep(tmp_path, "match", path="./*.py")


def test_minified_lines_are_searched_in_bounded_windows(tmp_path):
    _write(tmp_path, "min.js", "xy" * 30_000 + "END")
    assert "0 matches" in repository_tools.grep(tmp_path, "xy.*NOT_THERE")
    for pattern in ("END$", "yEND", "^x"):
        assert "1 matches in 1 files" in repository_tools.grep(tmp_path, pattern)


def test_multiline_pattern_explains_why_nothing_matched(tmp_path):
    _write(tmp_path, "a.py", "one\ntwo\n")
    assert "cannot span lines" in tools.grep(tmp_path, r"one\ntwo")
    assert tools.grep(tmp_path, "absent") == "0 matches in 0 files."
