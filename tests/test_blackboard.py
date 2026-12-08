import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.blackboard import Blackboard
from ases.core.handoff_context import PromptView
from ases.core.messages import Claim, ContextMessage
from ases.core.protocol_run import ProtocolRun
from ases.gateway.client import FakeClient, LLMError
from ases.index import codegraph
from ases.index.partition import Region
from ases.knowledge import spans


def _claim(text, *addresses, item="", polarity=None):
    return Claim("local", text, list(addresses), "high", "read", item, polarity)


def _action(action, **args):
    return json.dumps({"action": action, "args": args})


def test_hashes_are_exact_and_only_dependencies_on_edited_files_are_rehashed(tmp_path, monkeypatch):
    first = tmp_path / "first.py"
    first.write_bytes(b"# heading\r\ndef fn():\r\n    return 1\r\n")
    (tmp_path / "second.py").write_text("SECOND = 2\n", encoding="utf-8", newline="\n")
    (tmp_path / "README.md").write_text("# Title\nThe rule\n\n# Other\nUnrelated\n", encoding="utf-8", newline="\n")
    (tmp_path / "config.ini").write_text("[rule]\nlimit = 3\n", encoding="utf-8", newline="\n")
    board = Blackboard()
    reader = spans.SourceReader(tmp_path, codegraph.build(tmp_path))
    symbol = board.add(_claim("A function", "sym:first.fn"), reader, author="expert:r1", step=1)
    line = board.add(_claim("A return value", "first.py:L3-3"), reader, author="expert:r1", step=1)
    other = board.add(_claim("A constant", "second.py"), reader, author="expert:r2", step=2)
    doc = board.add(_claim("A documented rule", "README.md#title"), reader, author="expert:r3", step=3)
    key = board.add(_claim("A rule setting", "key:config.ini#rule.limit"), reader, author="expert:r3", step=3)
    assert symbol.address_hashes["sym:first.fn"] == sha256(b"def fn():\r\n    return 1\r\n").hexdigest()
    assert line.address_hashes["first.py:L3-3"] == sha256(b"    return 1\r\n").hexdigest()
    assert doc.address_hashes["README.md#title"] == sha256(b"# Title\nThe rule\n\n").hexdigest()
    assert key.address_hashes["key:config.ini#rule.limit"] == sha256(b"limit = 3\n").hexdigest()

    reads = []
    read_source = spans.read_source

    def track(path, **kwargs):
        reads.append(path.name)
        return read_source(path, **kwargs)

    monkeypatch.setattr(spans, "read_source", track)
    first.write_bytes(b"# heading\r\n# inserted\r\ndef fn():\r\n    return 1\r\n")
    board.invalidate({"first.py"}, spans.SourceReader(tmp_path, codegraph.build(tmp_path)), step=4)
    assert reads == ["first.py"]
    assert board.entries[symbol.id] == symbol  # symbol follows its unchanged source across a line insertion
    assert board.entries[other.id] == other
    assert board.entries[line.id].status == "stale"
    assert board.entries[line.id].address_hashes == line.address_hashes
    assert board.entries[line.id].version == line.version + 1

    first.unlink()
    board.invalidate({"first.py"}, spans.SourceReader(tmp_path, codegraph.build(tmp_path)), step=5)
    assert board.entries[symbol.id].status == "stale"
    assert reads == ["first.py"]


def test_board_preview_prioritizes_conflicts_then_verified_then_proposed_and_pages(tmp_path):
    (tmp_path / "a.py").write_text("def explain():\n    return 1\n\ndef other():\n    return 2\n", encoding="utf-8", newline="\n")
    reader = spans.SourceReader(tmp_path, codegraph.build(tmp_path))
    board = Blackboard()
    pending = board.add(_claim("Unreviewed", "a.py:L5-5"), reader, author="expert:r1", step=1)
    reviewed = board.add(_claim("Reviewed", "a.py:L2-2"), reader, author="expert:r1", step=1)
    board.review(reviewed.id, "verified", "I read the original.", {"a.py": ((0, 60),)}, step=2)
    left = board.add(_claim("Included", "sym:a.explain", item="a.explain", polarity="positive"),
                     reader, author="expert:r1", step=3)
    # Coincident names alone are insufficient. This claim points at a disjoint span.
    separate = board.add(_claim("Different span", "a.py:L5-5", item="a.explain", polarity="negative"),
                         reader, author="expert:r2", step=4)
    assert separate.status == "proposed" and board.entries[left.id].status == "proposed"
    right = board.add(_claim("Excluded", "a.py:L2-2", item="SYM:A.EXPLAIN", polarity="negative"),
                      reader, author="expert:r2", step=5)
    for i in range(10):
        board.add(_claim(f"More information {i} " * 30, "a.py"), reader, author="expert:r1", step=6)
    overview = board.render(320)
    assert overview == board.render(320) and tokens.estimate(overview.text) <= 320
    assert [entry.id for entry in overview.entries[:5]] == [left.id, right.id, reviewed.id, pending.id, separate.id]
    assert overview.text.endswith("Use board query for more (15 active entries).")
    for budget in (0, 2, 20, 80):
        assert tokens.estimate(board.render(budget).text) <= budget
    first = board.query("proposed", 1, 140)
    second = board.query("proposed", 2, 140)
    assert first.text != second.text and "Next page:" in first.text
    assert tokens.estimate(first.text) <= 140 and tokens.estimate(second.text) <= 140
    assert len(board.query("conflict", 1, 140).entries) == 2


def test_verification_waits_for_delivery_of_all_pages_and_discards_pre_edit_reads(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("def rule():\n    return '" + "x" * 800 + "'\n", encoding="utf-8", newline="\n")
    graph = codegraph.build(tmp_path)
    run = ProtocolRun(tmp_path, None, omit=(), large_python=True)
    note = {"op": "note", "text": "A long rule", "addresses": ["a.py:L2-2"]}
    run.tool(note, graph, step=0, budget=100)
    verify = {"op": "verify", "id": "c000001", "reason": "I checked the return expression"}
    heading = "[read]\n"
    page = 1
    while True:
        read = run.read("read", {"address": "a.py:L2-2", "page": page}, graph, 110)
        run.observe(page, "read", heading, read)
        if page == 1:
            assert "before reviewing" in run.tool(verify, graph, step=2, budget=100).text
        run.delivered(PromptView([heading + read.text], offset=page), step=2, ts=0)
        if "Next page" not in read.text:
            break
        assert "before reviewing" in run.tool(verify, graph, step=2, budget=100).text
        page += 1
    assert page > 1 and "[verified]" in run.tool(verify, graph, step=2, budget=100).text

    path.write_text(path.read_text(encoding="utf-8").replace("xxx", "yyy", 1), encoding="utf-8", newline="\n")
    run.invalidate({"a.py"}, graph, step=3)
    run.delivered(PromptView([heading + read.text], offset=page), step=4, ts=0)
    run.tool({**note, "id": "c000001", "text": "The rule changed"}, graph, step=4, budget=100)
    assert run.board.entries["c000001"].status == "stale"
    assert "before reviewing" in run.tool({**verify, "id": "c000002"}, graph, step=4, budget=100).text


def test_delegate_invalidates_secondary_file_changes(tmp_path):
    (tmp_path / "target.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    dependency = tmp_path / "rules.py"
    dependency.write_text("def fn():\n    return 1\n", encoding="utf-8", newline="\n")

    def delegate(root, _prompt, _config, *, run_id):
        assert root == tmp_path and run_id == "edit.w1"
        dependency.write_text("def fn():\n    return 2\n", encoding="utf-8", newline="\n")
        return SimpleNamespace(exit_code=0, final_text="Updated the rule.", timed_out=False)

    task = Task("edit", "T3", 0, 0, "Adjust the rule.")
    client = FakeClient(replies=[
        _action("board", op="note", text="The original value", addresses=["sym:rules.fn"]),
        _action("delegate", file="target.py", instruction="Adjust the target value."),
        _action("done", summary="Done"),
    ])
    outcome = orchestrator.solve(task, tmp_path, llm=client, pi=SimpleNamespace(run=delegate),
                                 run_id="edit", window=10_000, protocol="v2", standalone=True)
    assert outcome.answer_text == "Done"
    snapshot = json.loads((tmp_path / ".ases" / "board" / "edit.json").read_text(encoding="utf-8"))
    assert snapshot["entries"][0]["status"] == "stale"


def test_interrupted_run_preserves_the_board_and_a_retry_starts_empty(tmp_path):
    (tmp_path / "rules.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    task = Task("interrupted", "T2", 0, 0, "What is the value?")
    note = _action("board", op="note", text="A proposal", addresses=["sym:rules.VALUE"])
    state = tmp_path / "state"
    options = {"pi": None, "run_id": "interrupted", "window": 10_000, "protocol": "v2", "state_dir": state}
    with pytest.raises(LLMError, match="no reply queued"):
        orchestrator.solve(task, tmp_path, llm=FakeClient(replies=[note]), **options)
    snapshot = state / "board" / "interrupted.json"
    assert json.loads(snapshot.read_text(encoding="utf-8"))["entries"][0]["status"] == "proposed"

    orchestrator.solve(task, tmp_path, llm=FakeClient(replies=[_action("answer", value=1)]), **options)
    assert json.loads(snapshot.read_text(encoding="utf-8"))["entries"] == []


def test_answer_gate_matches_verified_items_without_changing_the_answer(tmp_path):
    (tmp_path / "audit.py").write_text("def one():\n    return 1\n\ndef two():\n    return 2\n", encoding="utf-8", newline="\n")
    client = FakeClient(replies=[
        _action("board", op="note", text="One matches the rule", addresses=["sym:audit.one"], item="AUDIT.one"),
        _action("board", op="note", text="Two could match", addresses=["sym:audit.two"], item="audit.two"),
        _action("read", address="audit.py:L1-2"),
        _action("board", op="verify", id="c000001", reason="The source matches the rule."),
        _action("answer", value=["audit.one", "audit.two", "audit.three"]),
    ])
    task = Task("audit", "T6", 0, 0, "List the matches.")
    out = orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="audit", window=10_000,
                             protocol="v2", multi_agent=False)
    assert out.answer_text == "\nANSWER=audit.one, audit.two, audit.three"
    assert out.meta["unverified_items"] == ["audit.two", "audit.three"]
    assert out.meta["protocol"] == "v2"


def test_parallel_sweep_stores_every_claim_in_region_order(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "3")
    files = [f"module{i:02d}.py" for i in range(13)]
    for path in files:
        (tmp_path / path).write_text("def run():\n    return True\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="sweep", window=10_000)
    idx.regions = [Region(f"r{i}", [path], 10) for i, path in enumerate(files)]

    def respond(messages):
        user = messages[1]["content"]
        if "This is a sweep." in messages[0]["content"]:
            file = user.splitlines()[0].removeprefix("### ")
            return ContextMessage("expert", "sweep", "finding", [_claim(f"Found in {file}", file)]).to_json()
        return _action("answer", value=13) if "13 claims on the board" in user else _action("sweep", question="Find it.")

    task = Task("sweep", "T2", 0, 0, "Count the findings.")
    first = b""
    for _ in range(2):
        llm = FakeClient(responder=respond)
        out = orchestrator.solve(task, tmp_path, llm=llm, pi=None, run_id="sweep", index=idx,
                                 window=10_000, protocol="v2")
        assert out.answer == 13 and out.meta["sweep_batches"] == 0
        board = (tmp_path / ".ases" / "board" / "sweep.json").read_bytes()
        assert [entry["addresses"][0] for entry in json.loads(board)["entries"]] == files
        assert [entry["author"] for entry in json.loads(board)["entries"]] == [f"expert:r{i}" for i in range(13)]
        assert not first or first == board
        first = board
