import json
from string import ascii_letters
from threading import Barrier

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.call_budget import CallBudget
from ases.core.expert_messages import STRUCTURED_ADDRESSES
from ases.core.experts import ask_region, plan_split
from ases.core.messages import Claim, ContextMessage
from ases.core.source_blocks import Block, MAX_DEPTH, MAX_FAN_OUT, branches
from ases.core.techniques import Techniques
from ases.gateway.client import BudgetExhausted, FakeClient
from ases.index.partition import Region

WINDOW = 6_000
QUESTION = "Find the hidden amount and give the number."


def _index(root, files, profile="code", regions=1, window=WINDOW):
    idx = orchestrator.build_index(root, llm=None, run_id="split", window=window, profile=profile)
    idx.regions = [Region("r0", files, 30_000), *(Region(f"r{i}", [], 0) for i in range(1, regions))]
    return idx


def _act(action, **args):
    return json.dumps({"action": action, "args": args})


def _finding(address):
    claims = [Claim("c", "The hidden amount is 7913", [address], "high", "read")] if address else []
    return ContextMessage("expert", "board", "finding", claims).to_json()


def _window(client):
    for call in client.calls:
        assert sum(tokens.estimate(msg["content"]) for msg in call["messages"]) + call["max_tokens"] <= call["window"]


def _repo(root):
    files = [f"part{i}.py" for i in range(6)]
    for file in files:
        (root / file).write_text("# unrelated\n" * 700 + "def amount():\n    return 0\n", encoding="utf-8", newline="\n")
    (root / files[-1]).write_text("# unrelated\n" * 700 + "def amount():\n    return 7913\n", encoding="utf-8", newline="\n")
    return files


def _respond(messages):
    system, user = (msg["content"] for msg in messages)
    if system.startswith("You are the orchestrator"):
        if "# Observation" not in user:
            return _act("ask_region", question=QUESTION, region="r0")
        return _act("answer", value=7913 if "hidden amount is 7913" in user else 0)
    if system.startswith("Merge structured"):
        assert "# unrelated" not in user and "### part5.py:L702-702" in user
        assert user.count('"coverage"') == 1
    if "return 7913" in user:
        return _finding("part5.py:L702-702")
    return _finding(None)


def test_recursive_on_finds_the_last_of_five_windows_and_merges_only_findings(tmp_path, monkeypatch):
    files = _repo(tmp_path)
    idx = _index(tmp_path, files)
    task = Task("split", "T2", 0, 0, QUESTION)
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "2")
    first = None
    for mode, expected in [("off", 0), ("on", 7913), ("on", 7913)]:
        client = FakeClient(responder=_respond)
        result = orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="split", window=WINDOW,
                                       techniques=Techniques(protocol="v2", recursive=mode))
        snapshot = (tmp_path / ".ases/board/split.json").read_bytes()
        board = json.loads(snapshot)
        assert result.answer == expected
        assert len(client.calls) == (9 if mode == "on" else 3)
        assert [row["address"] for row in board["coverage"] if row["kind"] == "unseen"] == (
            files[1:] if mode == "off" else [])
        if mode == "on":
            assert next(entry for entry in board["entries"] if entry["basis"] == "read")["addresses"] == ["part5.py:L702-702"]
            if first is not None:
                assert snapshot == first
            first = snapshot
        _window(client)


def test_cap_includes_parent_turns_and_preserves_unread_ranges(tmp_path):
    path = tmp_path / "huge.py"
    path.write_text("def first():\n    return 1\n" + "# unrelated\n" * 3500 + "def last():\n    return 7913\n", encoding="utf-8", newline="\n")
    idx = _index(tmp_path, [path.name])

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("You are the orchestrator"):
            if "# Observation" not in user:
                return _act("ask_region", question=QUESTION, region="r0")
            assert "call cap reached" in user and "# Question" not in user
            return _act("answer", value=1)
        assert "def last" not in user
        return _finding("huge.py:L1-2")

    client = FakeClient(responder=respond)
    result = orchestrator.solve_qa(Task("split", "T2", 0, 0, QUESTION), tmp_path, idx, llm=client,
                                   run_id="split", window=WINDOW, max_calls=4,
                                   techniques=Techniques(protocol="v2", recursive="on"))
    assert result.answer == 1 and len(client.calls) == 4
    board = json.loads((tmp_path / ".ases/board/split.json").read_text(encoding="utf-8"))
    [seen, unseen] = board["coverage"]
    last_seen = int(seen["address"].rsplit("-", 1)[-1])
    assert unseen == {"kind": "unseen", "author": "expert:r0", "address": f"huge.py:L{last_seen+1}-3504",
                      "reason": "call cap reached"}
    _window(client)


def test_huge_file_splits_at_functions_and_reads_leaves_in_parallel(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "2")
    path = tmp_path / "huge.py"
    body = '    # explanatory comment\n' * 390
    path.write_text("".join(f"def fn{i}():\n{body}    return {i}\n" for i in range(4)), encoding="utf-8", newline="\n")
    barrier = Barrier(2, timeout=5)

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if "one sub-block" in system:
            assert user.count("def fn") == 1
            for i in range(4):
                if f"def fn{i}():" in user:
                    assert f"return {i}" in user
                    if i < 2:
                        barrier.wait()
            if "return 3" in user:
                return _finding("huge.py:L1568-1568")
        return _finding(None)

    client = FakeClient(responder=respond)
    result = ask_region(_index(tmp_path, [path.name]), tmp_path, "r0", QUESTION, llm=client,
                        run_id="split", window=WINDOW, protocol="v2", recursive=True)
    assert result.message.coverage.seen == [path.name] and result.message.coverage.unseen == []
    assert result.message.claims[0].basis == "read"
    assert len(client.calls) == 5
    _window(client)


def test_depth_and_fanout_bound_long_single_line_and_report_exact_gap(tmp_path):
    root = tmp_path
    path = root / "long.py"
    path.write_text("# " + "a" * 300_000, encoding="utf-8", newline="\n")
    window = 1_010
    idx = _index(root, [path.name], window=window)
    plan = plan_split(idx, root, idx.regions[0], QUESTION, run_id="split", window=window,
                      protocol="v2", for_sweep=False, recorder=None, step=0)
    client = FakeClient(responder=lambda _: _finding(None))
    limit = MAX_FAN_OUT ** MAX_DEPTH
    message = plan.ask(CallBudget(client, limit + 20), 4, reserve=0)
    assert len(client.calls) == limit
    assert message.coverage.seen == [] and message.coverage.unseen == ["long.py:L1-1"]
    prefix = sum(len(call["messages"][1]["content"].splitlines()[1].partition("| ")[2]) for call in client.calls)
    assert message.coverage.reasons == {
        "long.py:L1-1": f"depth/fan-out limit reached (source character offsets {prefix}–300002, end exclusive)",
    }

    def visit(tree, depth):
        assert len(tree) <= MAX_FAN_OUT and depth <= MAX_DEPTH
        return sum(1 if isinstance(child[0], Block) else visit(child, depth + 1) for child in tree)

    assert visit(branches([(plan.sources.blocks[0],)] * limit), 1) == limit
    _window(client)


def test_gateway_denial_returns_partial_coverage(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "1")
    files = _repo(tmp_path)
    idx = _index(tmp_path, files)

    def respond(messages):
        if "### part2.py" in messages[1]["content"]:
            raise BudgetExhausted("spent")
        return _finding(None)

    client = FakeClient(responder=respond)
    result = ask_region(idx, tmp_path, "r0", QUESTION, llm=client, run_id="split", window=WINDOW,
                        protocol="v2", recursive=True)
    assert len(client.calls) == 3
    assert result.message.coverage.seen == files[:2]
    assert result.message.coverage.unseen == files[2:]
    assert set(result.message.coverage.reasons.values()) == {"call cap or gateway budget reached"}
    _window(client)


def test_recursive_sweep_shares_parent_cap_with_other_regions(tmp_path):
    files = _repo(tmp_path)
    idx = _index(tmp_path, files[:2])
    idx.regions.append(Region("r1", files[2:3], 30))

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        assert "### part2.py" not in user
        if system.startswith("You are the orchestrator"):
            if "# Observation" not in user:
                return _act("sweep", question=QUESTION)
            assert "Unseen (expert:r1): part2.py (call cap or gateway budget reached)" in user
            return _act("answer", value=1)
        return _finding("part0.py:L702-702")

    client = FakeClient(responder=respond)
    task = Task("sweep", "T2", 0, 0, QUESTION)
    out = orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="split", window=WINDOW, max_calls=4,
                                techniques=Techniques(protocol="v2", recursive="on", sweep="on"))
    assert out.answer == 1 and len(client.calls) == 4
    _window(client)


@pytest.mark.parametrize(("name", "first", "last", "marker"), [
    ("Service.java", "class Service {\n    int first() {\n", "    int last() {\n", "return 7913;"),
    ("service.md", "# First\n", "\n# Last\n", "The value is 7913."),
])
def test_large_sources_keep_java_methods_and_document_sections_together(tmp_path, name, first, last, marker):
    java = name.endswith(".java")
    filler = ("        // filler\n" if java else "Additional prose.\n") * 750
    tail = "        return 7913;\n    }\n}\n" if java else "The value is 7913.\n"
    before_last = first + filler + ("        return 1;\n    }\n" if java else "")
    (tmp_path / name).write_text(before_last + last + tail, encoding="utf-8", newline="\n")
    idx = _index(tmp_path, [name], profile="knowledge")

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if marker in user and "sub-block" in system:
            assert last.strip() in user
            line = (before_last + last).count("\n") + 1
            return _finding(f"{name}:L{line}-{line}")
        return _finding(None)

    client = FakeClient(responder=respond)
    out = ask_region(idx, tmp_path, "r0", QUESTION, llm=client, run_id="split", window=WINDOW,
                     protocol="v2", recursive=True)
    assert out.message.coverage.unseen == [] and out.message.claims[0].basis == "read"
    _window(client)


@pytest.mark.parametrize(("profile", "protocol", "regions", "triggers"), [
    ("knowledge", "v2", 13, True), ("knowledge", "v2", 12, False),
    ("code", "v2", 13, False), ("knowledge", "v1", 13, False), ("code", "v1", 1, False),
])
def test_recursive_auto_only_changes_unseen_source_on_eligible_runs(tmp_path, profile, protocol, regions, triggers):
    files = _repo(tmp_path)
    idx = _index(tmp_path, files, profile, regions)
    task = Task("split", "T2", 0, 0, QUESTION)
    baseline = None
    for mode in ("off", "auto"):
        client = FakeClient(responder=_respond)
        result = orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="split", window=WINDOW,
                                       techniques=Techniques(protocol=protocol, recursive=mode))
        _window(client)
        result.meta["techniques"].pop("recursive", None)
        if mode == "off":
            baseline = client.calls, result
        elif triggers:
            assert result.answer == 7913
        else:
            assert (client.calls, result) == baseline


@pytest.mark.parametrize("max_calls", [1, 12])
def test_recursive_log_splits_only_the_summary_and_attests_template_coverage(tmp_path, max_calls):
    path = tmp_path / "settlement.log"
    path.write_text("".join(f"INFO id=raw-record-{letter} event_{letter} {'detail ' * 23}\n"
                            for letter in ascii_letters[:32]) * 30, encoding="utf-8", newline="\n")
    idx = _index(tmp_path, [path.name], profile="knowledge", window=3200)
    summary = "log:settlement.log#summary"
    template = "log:settlement.log#template/1"
    raw = "log:settlement.log#L1-L1"
    plan = plan_split(idx, tmp_path, idx.regions[0], QUESTION, run_id="log", window=3200,
                      protocol="v2", for_sweep=False, recorder=None, step=0)

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        assert "raw-record" not in user
        if system.startswith("Merge structured"):
            assert f"### {template}" in user and f"### {raw}" not in user
        else:
            assert "one sub-block" in system and STRUCTURED_ADDRESSES in system
            if "template/1:" in user:
                claims = [Claim("template", "The pattern is present", [template], "high", "read"),
                          Claim("raw", "The original line is present", [raw], "high", "read")]
                return ContextMessage("expert", "board", "finding", claims, requests=[template, raw]).to_json()
        return _finding(None)

    client = FakeClient(responder=respond)
    message = plan.ask(CallBudget(client, max_calls), 1, reserve=0)
    assert {claim.id for claim in message.claims}
    assert {claim.addresses[0]: claim.basis for claim in message.claims} == {template: "read", raw: "inferred"}
    assert message.requests == [raw]
    if max_calls == 1:
        assert len(client.calls) == 1
        assert template in message.coverage.seen
        assert summary not in message.coverage.seen and raw not in message.coverage.seen
        expected = {summary.replace("#summary", f"#template/{i}") for i in range(1, 33)}
        assert set(message.coverage.seen).isdisjoint(message.coverage.unseen)
        assert set(message.coverage.seen + message.coverage.unseen) == expected
        assert set(message.coverage.reasons.values()) == {"call cap reached"}
    else:
        assert message.coverage.seen == [summary] and not message.coverage.unseen
    _window(client)
