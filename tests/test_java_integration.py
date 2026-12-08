import hashlib
import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from ases import cli, tokens
from ases.bench.schema import Task
from ases.core import index_cache, orchestrator, repository_tools, tools
from ases.core.experts import ask_region
from ases.gateway.client import FakeClient
from ases.index import codegraph, partition
from ases.knowledge import resolve


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _action(name, **args):
    return json.dumps({"action": name, "args": args})


def test_mixed_source_selection_and_config_grep(tmp_path):
    members = {
        "app/src/main/java/Calc.java": "package item; class Calc { int mark() { return 1; } }\n",
        "answer.py": "def mark():\n    return 2\n",
        "app/src/test/java/ByLocation.java": "// mark\nclass ByLocation {}",
        "app/UnitTest.java": "// mark\nclass UnitTest {}",
        "app/UnitTests.java": "class UnitTests {}",
        "app/ServerIT.java": "class ServerIT {}",
        "app/target/Ghost.java": "// mark\nclass Ghost {}",
        "out/Ghost.java": "// mark\nclass Ghost {}",
        "app/.gradle/Ghost.java": "// mark\nclass Ghost {}",
        "app/build/generated/Ghost.java": "// mark\nclass Ghost {}",
        "build/Normal.java": "class Normal {}",
        "app/pom.xml": "<version>mark</version>",
        "app/build.gradle": "// mark",
        "app/app.properties": "version=mark",
        "test/test_answer.py": "def test_mark(): pass",
    }
    for path, text in members.items():
        _write(tmp_path, path, text)
    expected = {"app/src/main/java/Calc.java", "answer.py", "build/Normal.java"}
    tests = {"app/src/test/java/ByLocation.java", "app/UnitTest.java",
             "app/UnitTests.java", "app/ServerIT.java", "test/test_answer.py"}
    graph = codegraph.build(tmp_path)
    assert set(graph.files) == expected
    assert "answer.mark" in graph.symbols and "item.Calc.mark" in graph.symbols
    assert {path.relative_to(tmp_path).as_posix() for path in codegraph.source_paths(tmp_path)} == expected
    assert set(codegraph.build(tmp_path, include_tests=True).files) == expected | tests
    explicit = codegraph.build(tmp_path, paths=[tmp_path / name for name in members])
    assert set(explicit.java_packages) == {"app/src/main/java/Calc.java", "build/Normal.java"}

    knowledge = orchestrator.build_index(tmp_path, llm=None, run_id="mixed", window=10_000, profile="knowledge")
    assert set(knowledge.graph.java_packages) == set(explicit.java_packages)
    for kind in ("app/pom.xml", "app/build.gradle", "app/app.properties"):
        assert kind not in knowledge.knowledge.graph.files
    for grep in (tools.grep, repository_tools.grep):
        result = grep(tmp_path, "mark")
        assert all(path in result for path in ("Calc.java:1", "answer.py:1", "pom.xml:1",
                                               "build.gradle:1", "app.properties:1", "ByLocation.java:1"))
        assert "Ghost.java" not in result


def test_mixed_qualified_id_collision_preserves_both_symbol_languages(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/Calc.py", "def mark():\n    return 8\n")
    _write(tmp_path, "pkg/use.py", "from .Calc import mark\ndef caller():\n    return mark()\n")
    _write(tmp_path, "java/Calc.java", "package pkg; class Calc { static int mark() { return 1; } }\n")
    graph = codegraph.build(tmp_path)
    assert graph.symbols["pkg.Calc"].kind == "class"
    java_id, python_id = "pkg.Calc.mark", "python:pkg/Calc.py:pkg.Calc.mark"
    assert graph.symbols[java_id].file == "java/Calc.java"
    assert graph.symbols[python_id].file == "pkg/Calc.py"
    assert graph.callees("pkg.use.caller") == [python_id]
    assert graph.imports["pkg.use"] == {"python:pkg/Calc.py:pkg.Calc"}


def test_regions_use_source_packages_and_keep_an_oversize_file_intact(tmp_path):
    for i, package in enumerate(["p", "q", "p", "q"]):
        _write(tmp_path, f"dir{i}/Small.java", f"package {package}; class Small{i} {{}}\n")
    big = _write(tmp_path, "Big.java", "package p;\nclass Big {\n    int f(){return 1;}\n}\n"
                 + "// Padding representing a large Java file.\n" * 5000)
    graph = codegraph.build(tmp_path)
    cap = 2 * max(count for name, count in graph.files.items() if name != big.name)
    regions = partition.regions(graph, cap)
    assert [r.files for r in regions] == [
        ["Big.java"], ["dir0/Small.java", "dir2/Small.java"], ["dir1/Small.java", "dir3/Small.java"],
    ]
    assert regions[0].oversized and regions[0].tokens > cap
    assert all(not r.oversized and r.tokens <= cap for r in regions[1:])
    assert partition.regions(codegraph.CodeGraph.from_json(graph.to_json()), cap) == regions
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="large", window=10_000, profile="knowledge")
    assert "int f(){return 1;}" in resolve(tmp_path, "sym:p.Big.f", graph=idx.graph)
    assert any(r.files == ["Big.java"] and r.oversized for r in idx.regions)


def test_knowledge_cache_and_address_resolution_include_java(tmp_path):
    source = _write(tmp_path, "java/Work.java", "package demo;\nclass Work {\n    int task() { return 2; }\n}\n")
    _write(tmp_path, "doc.md", "# Contract\nUse \x60demo.Work.task\x60.\n")
    _write(tmp_path, "helper.py", "def run():\n    return 2\n")
    options = {"run_id": "knowledge", "window": 10_000, "profile": "knowledge"}
    first = index_cache.load_or_build(tmp_path, tmp_path / ".ases", **options)
    graph = first.knowledge.graph
    assert "sym:demo.Work.task" in graph.targets
    assert graph.edges["doc.md"] == {"java/Work.java": 1}
    assert "3|     int task() { return 2; }" in resolve(tmp_path, "sym:demo.Work.task")
    cached = index_cache.load_or_build(tmp_path, tmp_path / ".ases", **options)
    assert cached.graph.to_json() == first.graph.to_json() and cached.regions == first.regions
    source.write_text("package demo;\nclass Work {\n    int revised() { return 4; }\n}\n", encoding="utf-8", newline="\n")
    new = index_cache.load_or_build(tmp_path, tmp_path / ".ases", **options)
    assert "sym:demo.Work.task" not in new.knowledge.graph.targets
    assert "sym:demo.Work.revised" in new.knowledge.graph.targets


def test_code_cache_indexes_untracked_java_and_rejects_older_version(tmp_path):
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    _write(tmp_path, "tool.py", "def task():\n    return 1\n")
    subprocess.run(["git", "add", "tool.py"], cwd=tmp_path, check=True)
    state = tmp_path / ".ases"
    options = {"run_id": "cache", "window": 10_000}
    first = index_cache.load_or_build(tmp_path, state, **options)
    assert not first.graph.java_packages
    source = _write(tmp_path, "Work.java", "class Work { int task() { return 2; } }\n")
    indexed = index_cache.load_or_build(tmp_path, state, **options)
    assert set(indexed.graph.files) == {"Work.java", "tool.py"}
    digest, _ = index_cache._tree(tmp_path, state, ())
    path = state / "index" / digest
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(version=1, repo_map="STALE")
    path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    again = index_cache.load_or_build(tmp_path, state, **options)
    assert again.repo_map == indexed.repo_map and "STALE" not in again.repo_map
    source.write_text("class Work { int revise() { return 3; } }\n", encoding="utf-8", newline="\n")
    revised = index_cache.load_or_build(tmp_path, state, **options)
    assert "Work.revise" in revised.graph.symbols and "Work.task" not in revised.graph.symbols


def test_index_and_regions_cli(tmp_path, capsys):
    _write(tmp_path, "Calc.java", "package demo; class Calc { int m() { return 2; } }\n")
    _write(tmp_path, "CalcTest.java", "class CalcTest {}\n")
    assert cli.main(["index", "--repo", str(tmp_path)]) == 0
    graph = codegraph.CodeGraph.from_json(capsys.readouterr().out)
    assert "demo.Calc.m" in graph.symbols and "CalcTest.java" not in graph.files
    assert cli.main(["regions", str(tmp_path), "--cap-tokens", "1", "--include-tests"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["files"] for r in rows] == [["Calc.java"], ["CalcTest.java"]]
    assert all(r["oversized"] for r in rows)


@pytest.mark.parametrize("protocol", ["v1", "v2"])
def test_orchestrator_java_qa_and_region_prompts(tmp_path, protocol):
    path = _write(tmp_path, "src/Calc.java",
                  "package demo;\nclass Calc {\n    int total() { return 3; }\n    int total(int i) { return i; }\n}\n")
    _write(tmp_path, "pom.xml", "<artifactId>marker</artifactId>\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="qa", window=10_000)
    llm = FakeClient(replies=[
        _action("grep", pattern="marker"),
        _action("read_symbol", symbol="demo.Calc.total"),
        _action("read_symbol", symbol="demo.Calc.total()"),
        _action("answer", value=3),
    ])
    task = Task("qa", "T2", 2, 0, "What is the default total?")
    outcome = orchestrator.solve_qa(task, tmp_path, idx, llm=llm, run_id="qa", window=10_000,
                                    protocol=protocol, state_dir=tmp_path / ".ases")
    assert outcome.answer == 3
    prompts = [[m["content"] for m in call["messages"]] for call in llm.calls]
    assert "repository with Java source" in prompts[0][0] and "pkg.Type.method" in prompts[0][0]
    assert '"pattern": "<regular expression>"' in prompts[0][0]
    assert "matching source and Java configuration lines file:line" in prompts[0][0]
    assert "pom.xml:1: <artifactId>marker</artifactId>" in prompts[1][1]
    assert "Overloads for 'demo.Calc.total'" in prompts[2][1] and "demo.Calc.total()" in prompts[2][1]
    assert "int total() { return 3; }" in prompts[3][1]

    reply = '{"answer":"3","evidence":["src/Calc.java:3"]}' if protocol == "v1" else '{"claims":[],"requests":[]}'
    expert = FakeClient(replies=[reply])
    ask_region(idx, tmp_path, idx.regions[0].id, "What is the default total?",
               llm=expert, run_id="qa", window=10_000, protocol=protocol, for_sweep=True)
    [call] = expert.calls
    system, user = [message["content"] for message in call["messages"]]
    assert "pkg.Type.method" in system and path.relative_to(tmp_path).as_posix() in user
    assert "int total() { return 3; }" in user
    assert tokens.estimate(system) + tokens.estimate(user) + call["max_tokens"] <= call["window"]


@pytest.mark.parametrize("profile", ["code", "knowledge"])
def test_replace_and_delegate_refresh_java_even_with_malformed_intermediate_source(tmp_path, profile):
    path = tmp_path / "Calc.java"
    path.write_bytes(b"package demo;\r\nclass Calc {\r\n    // Caf\xe9\r\n    int total() { return 1; }\r\n}\r\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="edit", window=10_000, profile=profile)
    assert "Café" in idx.graph.source("demo.Calc")
    assert "Calc.java:3: // Café" in tools.grep(tmp_path, "Café")
    assert "3:     // Café" in repository_tools.read_file(tmp_path, "Calc.java", 1, 5, 500)

    class Worker:
        def run(self, root, prompt, cfg, *, run_id):
            assert root == tmp_path and "Edit ONLY the file Calc.java" in prompt
            assert "demo.Calc.total: int total()" in prompt
            path.write_bytes(path.read_bytes().replace(b"return 2; }\r\n}\r\n", b"return 2; }\r\n"))
            return SimpleNamespace(exit_code=0, timed_out=False, final_text="Updated Java source.")

    def check(_root):
        ok = b"return 3; }\r\n}\r\n" in path.read_bytes()
        return tools.TestRun(ok, "expected total 3", "")

    def repair(messages):
        system, user = [message["content"] for message in messages]
        assert '"file": "relpath.java"' in system
        assert "Unknown symbol 'demo.Calc.total'" in user
        return _action("replace", file="Calc.java", old="    int total() { return 2; }\n",
                       new="    int total() { return 3; }\n}\n")

    replies = [
        _action("replace", file="Calc.java", old="    // Café\n    int total() { return 1; }",
                new="    // Café\n    int total() { return 2; }"),
        _action("delegate", file="Calc.java", instruction="Change the total."),
        _action("read_symbol", symbol="demo.Calc.total"),
    ]
    scripted = iter([*replies, repair, _action("read_symbol", symbol="demo.Calc.total"),
                     _action("done", summary="Fixed Java total.")])
    llm = FakeClient(responder=lambda messages: (act(messages) if callable(act := next(scripted)) else act))
    task = Task("edit", "U1", 0, 0, "Change the total to 3.")
    outcome = orchestrator.solve_edit(task, tmp_path, idx, llm=llm, pi=Worker(), standalone=True, run_check=check,
                                      run_id="edit", window=10_000, protocol="v2", state_dir=tmp_path / ".ases")
    assert "error" not in outcome.meta and outcome.answer_text == "Fixed Java total."
    assert b"// Caf\xe9\r\n    int total() { return 3; }\r\n}\r\n" in path.read_bytes()
    assert "return 3;" in idx.graph.source("demo.Calc.total")


def _snapshot(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@pytest.mark.parametrize(("profile", "expected"), [
    ("code", (
        "9b80a30f35cba3bf22b5061ccc250cfa3236ec339cc89ae5f25838ae42da1ab1",
        "fb6ef1cabcd060c80789295a3d7a5baa48bccea77e48b143b5ef92df9e3758b2",
        "872309d51020e84aa895bdeb38baf708f85c07e8dd2fef3d9ed0663c91c43dd8",
        "f889708b389bb370836e2a46895e5e9ed912a3704a54c46566e8f497f3e59cd6",
    )),
    ("knowledge", (
        "92cc28eee2d2d37cefe64285f3d219dddd245d4213d842e3ce44bdc9a31e963d",
        "30b936292d18a1b8f7c3d942f5d8e7c9a058f48d31e00017bce6fe84d4849417",
        "30ca621e10be197c1a8aee416a303abd71a95c06653e583818a1dd283d21e327",
        "b58a230691d56e2fbb570c6e2549751cef36af73d5dade068ea4fa72272cbaca",
    )),
])
def test_python_only_index_regions_map_and_prompts_match_baseline(tmp_path, profile, expected):
    _write(tmp_path, "shop/__init__.py", '"""Shop."""\n')
    _write(tmp_path, "shop/tax.py", 'RATE = 7\n\ndef fee(price: int):\n    """Compute tax."""\n    return price * RATE\n')
    _write(tmp_path, "shop/cart.py", "from .tax import fee\n\ndef total(price):\n    return price + fee(price)\n")
    _write(tmp_path, "shop/test_cart.py", "def test_ignored():\n    pass\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="frozen", window=10_000, profile=profile)
    graph_json = idx.graph.to_json().replace(f'"root": {json.dumps(str(tmp_path), ensure_ascii=False)}', '"root": "."')
    client = FakeClient(replies=[_action("read_symbol", symbol="shop.cart.total"), _action("answer", value=24)])
    task = Task("frozen", "T2", 2, 0, "What is the total for price 3?")
    orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="frozen", window=10_000, max_steps=3)
    old_grep = '- grep {"pattern": "<python regex>"}           -> matching lines file:line'
    messages = [[{**msg, "content": msg["content"].replace(orchestrator.GREP_TOOL, old_grep)}
                 for msg in call["messages"]] for call in client.calls]
    assert (hashlib.sha256(graph_json.encode()).hexdigest(),
            _snapshot([asdict(region) for region in idx.regions]), _snapshot(idx.repo_map),
            _snapshot(messages)) == expected
    if idx.knowledge is not None:
        assert _snapshot(idx.knowledge.graph.to_data()) == "c8d85df22c0b04017c61483de3be4dfeda9a6d2d142290334dd9f939ff594d62"
