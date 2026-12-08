import json

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.handoff import HandoffRecorder, read_events
from ases.core.messages import Claim, ContextMessage
from ases.core.techniques import Techniques
from ases.gateway.client import BudgetExhausted, FakeClient
from ases.index.partition import Region

QUESTION = "List the functions that return an amount other than 7."
RULE = "rule.amount"


def _act(action, **args):
    return json.dumps({"action": action, "args": args})


def _note(text, polarity, address, item=RULE):
    return _act("board", op="note", text=text, addresses=[address], item=item, polarity=polarity)


def _run(root, client, *, task=None, techniques=None, max_calls=None, idx=None, window=6000):
    idx = idx or orchestrator.build_index(root, llm=None, run_id="review", window=window)
    recorder = HandoffRecorder(root / "handoffs/review.jsonl", "review")
    out = orchestrator.solve_qa(task or Task("audit", "T6", 0, 0, QUESTION), root, idx, llm=client,
                                run_id="review", window=window, recorder=recorder, max_calls=max_calls,
                                techniques=techniques or Techniques(protocol="v2", resolve="on", verify="off"))
    for call in client.calls:
        assert sum(tokens.estimate(msg["content"]) for msg in call["messages"]) + call["max_tokens"] <= call["window"]
    board = root / ".ases/board/review.json"
    return out, json.loads(board.read_text(encoding="utf-8"))["entries"] if board.is_file() else [], read_events(recorder.path)


def _steps(value=None, **args):
    return iter([_note("Violates the rule", "positive", "rule.py:L2-2"),
                 _note("Complies with the rule", "negative", "sym:rule.amount"),
                 _act("answer", value=[RULE] if value is None else value, **args)])


@pytest.mark.parametrize(("verdict", "quote", "attempts"), [
    ("X", "return 11", 1), ("Y", "return 11", 1), ("both-wrong", "return 11", 1),
    ("undecidable", "", 2), ("X", "Violates the rule", 2), ("Y", "return 110", 2),
])
def test_adjudication_decisions_and_proof_validation(tmp_path, verdict, quote, attempts):
    (tmp_path / "rule.py").write_text("def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    steps = _steps()
    blinded = []

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("Independently adjudicate"):
            assert all(value not in user for value in ["c000001", "c000002", "confidence", "inferred", "orchestrator"])
            assert "Claim X:" in user and "Claim Y:" in user and "return 11" in user
            blinded.append(user.splitlines()[:2])
            return json.dumps({"verdict": verdict, "quote": quote})
        return next(steps)

    client = FakeClient(responder=respond)
    out, board, events = _run(tmp_path, client)
    resolved = int(attempts == 1)
    assert out.meta["conflicts"] == {"found": 1, "resolved": resolved, "undecided": 1 - resolved}
    assert len(blinded) == attempts
    assert len(client.calls) == 3 + attempts
    if resolved and verdict in {"X", "Y"}:
        winning_text = json.loads(blinded[0]["XY".index(verdict)].partition(": ")[2])["claim"]
        include = winning_text == "Violates the rule"
        assert out.answer == ([RULE] if include else [])
        assert [row["status"] for row in board] == (["verified", "refuted"] if include else ["refuted", "verified"])
        assert all("return 11" in row["reason"] for row in board)
    elif resolved:
        assert out.answer == [] and all(row["status"] == "refuted" for row in board)
    else:
        assert out.answer == [] and "未决" in out.answer_text
        assert blinded[0][0].partition(": ")[2] == blinded[1][1].partition(": ")[2]
        assert all(row["status"] == "conflict" for row in board)
    assert any(event.kind == "claim" and event.src == "adjudicate" for event in events)


def test_blinding_is_repeatable_with_different_experts_and_confidence(tmp_path):
    files = ("rule.py", "summary.py")
    (tmp_path / files[0]).write_text("def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    (tmp_path / files[1]).write_text("SUMMARY = 'it complies'\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000)
    idx.regions = [Region(f"r{i}", [file], 30) for i, file in enumerate(files)]
    prompts = []
    for _ in range(2):
        steps = iter([*[_act("ask_region", region=region.id, question=QUESTION) for region in idx.regions],
                      _act("answer", value=[RULE])])

        def respond(messages):
            system, user = (msg["content"] for msg in messages)
            if "read-only region expert" in system:
                positive = "def amount()" in user
                claim = Claim("c", "Violates" if positive else "Complies", ["sym:rule.amount"],
                              "low" if positive else "high", "read", RULE, "positive" if positive else "negative")
                return ContextMessage("ignored", "ignored", "finding", [claim]).to_json()
            if system.startswith("Independently adjudicate"):
                assert all(value not in user for value in ("expert:", '"confidence"', '"basis"', '"author"', "summary.py"))
                prompts.append(user)
                label = "X" if 'Claim X: {"claim": "Violates"' in user else "Y"
                return json.dumps({"verdict": label, "quote": "return 11"})
            return next(steps)

        out, _, _ = _run(tmp_path, FakeClient(responder=respond), idx=idx)
        assert out.answer == [RULE]
    assert prompts[0] == prompts[1]


@pytest.mark.parametrize("max_calls", [3, 4, 10])
def test_cap_and_gateway_denial_leave_conflict_undecided(tmp_path, max_calls):
    (tmp_path / "rule.py").write_text("def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    steps = _steps()

    def respond(messages):
        if messages[0]["content"].startswith("Independently adjudicate"):
            if max_calls == 10:
                raise BudgetExhausted("spent")
            return '{"verdict":"undecidable"}'
        return next(steps)

    client = FakeClient(responder=respond)
    out, board, _ = _run(tmp_path, client, max_calls=max_calls)
    assert len(client.calls) == min(4, max_calls)
    assert out.answer == [] and out.meta["conflicts"] == {"found": 1, "resolved": 0, "undecided": 1}
    assert all(entry["status"] == "conflict" for entry in board)


@pytest.mark.parametrize("decision", ["resolved", "undecidable"])
def test_cited_numeric_conflict_forces_a_direct_source_read(tmp_path, decision):
    (tmp_path / "rule.py").write_text("def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    steps = _steps(7, evidence=["rule.py:2"], derivation="Use the disputed amount.")

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("Independently adjudicate"):
            if decision == "undecidable":
                return '{"verdict":"undecidable"}'
            choice = "X" if 'Claim X: {"claim": "Violates' in user else "Y"
            return json.dumps({"verdict": choice, "quote": "return 11"})
        if system.startswith("You are the orchestrator. Before finalizing"):
            assert "Primary source" in user and "return 11" in user and "Use the disputed amount." in user
            return '{"expression":"11 * 2", "derivation":"The source at rule.py:2 gives 11."}'
        return next(steps)

    client = FakeClient(responder=respond)
    task = Task("numeric", "T2", 0, 0, "What is twice the amount?")
    out, _, events = _run(tmp_path, client, task=task)
    assert out.answer == 22 and out.answer_text.endswith("ANSWER=22")
    assert ("未决" in out.answer_text) == (decision == "undecidable")
    [read] = [event for event in events if event.call_run_id == "review.recheck"]
    assert read.dst == "orchestrator" and str(read.addresses[0]) == "rule.py:2-2"


def test_large_conflict_reads_bounded_source_blocks_before_adjudication(tmp_path):
    (tmp_path / "rule.py").write_text("# other text\n" * 2100 + "def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    steps = iter([_note("Violates the rule", "positive", "rule.py"),
                  _note("Complies with the rule", "negative", "sym:rule.amount"), _act("answer", value=[RULE])])

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("Locate primary evidence"):
            return json.dumps({"quotes": ["return 11"] if "return 11" in user else []})
        if system.startswith("Independently adjudicate"):
            assert "return 11" in user and "# other text" not in user
            label = "X" if 'Claim X: {"claim": "Violates' in user else "Y"
            return json.dumps({"verdict": label, "quote": "return 11"})
        return next(steps)

    client = FakeClient(responder=respond)
    out, board, _ = _run(tmp_path, client)
    assert out.answer == [RULE] and [entry["status"] for entry in board] == ["verified", "refuted"]
    assert sum(call["run_id"] == "review.conflict-source" for call in client.calls) >= 2
    assert sum(call["run_id"] == "review.adjudicate" for call in client.calls) == 1


@pytest.mark.parametrize("kind", ["T6", "T7", "R6"])
def test_verification_checks_least_certain_first_and_keeps_unchecked_items(tmp_path, kind):
    file = tmp_path / "rule.py"
    file.write_text("def high():\n    return 11\n\ndef medium():\n    return 7\n\ndef low():\n    return 10\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000)
    high, medium, low = "rule.high", "rule.medium", "rule.low"
    claims = [Claim(name, "Might violate", [f"sym:{item}"], name, "read", item, "positive")
              for name, item in (("high", high), ("medium", medium), ("low", low))]
    initial = _act("ask_region", region=idx.regions[0].id, question=QUESTION)
    steps = iter([initial, _act("answer", value=[high, medium, low, "absent.item"])])
    order = []

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if "read-only region expert" in system:
            return ContextMessage("expert", "board", "finding", claims).to_json()
        if system.startswith("Verify this single"):
            assert QUESTION in user
            item = user.partition("\nItem\n")[2].splitlines()[0]
            order.append(item)
            quote = "return 7" if item == medium else "return 10"
            assert quote in user
            return json.dumps({"verdict": "refuted" if item == medium else "verified", "quote": quote})
        return next(steps)

    out, board, _ = _run(tmp_path, FakeClient(responder=respond), task=Task("audit", kind, 0, 0, QUESTION),
                         techniques=Techniques(protocol="v2", verify="on", resolve="off"), max_calls=5, idx=idx)
    assert order == [low, medium]
    assert out.answer == [high, low, "absent.item"]
    assert out.meta["verification"] == {"checked": 2, "kept": 3, "dropped": 1, "unverified": 2}
    assert out.meta["unverified_items"] == [high, "absent.item"]
    assert [entry["status"] for entry in board] == ["proposed", "refuted", "verified"]


@pytest.mark.parametrize(("profile", "protocol", "regions", "enabled"), [
    ("code", "v1", 1, False), ("code", "v2", 13, False), ("knowledge", "v2", 12, False),
    ("knowledge", "v2", 13, True),
])
def test_auto_resolution_is_frozen_outside_eligible_runs(tmp_path, profile, protocol, regions, enabled):
    (tmp_path / "rule.py").write_text("def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000, profile=profile)
    idx.regions.extend(Region(f"r{i}", [], 0) for i in range(1, regions))
    steps = _steps()

    def respond(messages):
        if messages[0]["content"].startswith("Independently adjudicate"):
            assert enabled
            return '{"verdict":"both-wrong", "quote":"return 11"}'
        return next(steps)

    out, _, _ = _run(tmp_path, FakeClient(responder=respond), idx=idx,
                     techniques=Techniques(protocol=protocol, verify="on"))
    assert out.answer == ([] if enabled else [RULE])
    assert ("conflicts" in out.meta) == enabled
    assert ("verification" in out.meta) == enabled


def test_unrelated_conflicts_are_left_on_the_board(tmp_path):
    (tmp_path / "rule.py").write_text("def amount():\n    return 11\n\ndef other():\n    return 7\n", encoding="utf-8", newline="\n")
    client = FakeClient([_note("Violates the rule", "positive", "rule.py:L2-2"),
                         _note("Complies with the rule", "negative", "sym:rule.amount"),
                         _act("answer", value=["rule.other"])])
    out, board, _ = _run(tmp_path, client)
    assert out.answer == ["rule.other"] and len(client.calls) == 3
    assert out.meta["conflicts"] == {"found": 0, "resolved": 0, "undecided": 0}
    assert [entry["status"] for entry in board] == ["conflict", "conflict"]


def test_eligible_auto_run_with_already_verified_answer_keeps_legacy_result(tmp_path):
    (tmp_path / "rule.py").write_text("def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000, profile="knowledge")
    idx.regions.extend(Region(f"r{i}", [], 0) for i in range(1, 13))
    client = FakeClient([_note("Violates the rule", "positive", "rule.py:L2-2"),
                         _act("read", address="rule.py:L2-2"),
                         _act("board", op="verify", id="c000001", reason="Returns 11."),
                         _act("answer", value=[RULE])])
    out, board, _ = _run(tmp_path, client, idx=idx, techniques=Techniques(protocol="v2", verify="on"))
    assert out.answer == [RULE] and len(client.calls) == 4
    assert board[0]["status"] == "verified" and out.meta["unverified_items"] == []
    assert "conflicts" not in out.meta and "verification" not in out.meta


def test_t7_verifies_an_unposted_configuration_key(tmp_path):
    (tmp_path / "settings.toml").write_text("[test]\nlimit = 3\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000, profile="knowledge")
    key = "key:settings.toml#test.limit"
    task = Task("audit", "T7", 0, 0, "The test limit must be 7. List the invalid keys.")

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("Verify this single"):
            assert key in user and task.prompt in user and "limit = 3" in user
            return '{"verdict":"verified", "quote":"limit = 3"}'
        return _act("answer", value=[key])

    client = FakeClient(responder=respond)
    out, board, _ = _run(tmp_path, client, idx=idx, task=task,
                         techniques=Techniques(protocol="v2", resolve="on"))
    assert out.answer_text.endswith(f'ANSWER=["{key}"]') and out.meta["unverified_items"] == []
    assert len(client.calls) == 2 and board[0]["status"] == "verified"


def test_explicit_resolve_is_inert_on_protocol_v1(tmp_path):
    (tmp_path / "rule.py").write_text("def amount():\n    return 11\n", encoding="utf-8", newline="\n")
    first, second = (FakeClient([_act("answer", value=[RULE])]) for _ in range(2))
    baseline, _, _ = _run(tmp_path, first, techniques=Techniques(protocol="v1", verify="on"))
    selected, board, _ = _run(tmp_path, second, techniques=Techniques(protocol="v1", resolve="on", verify="on"))
    assert first.calls == second.calls and baseline.answer_text == selected.answer_text
    assert not board and "conflicts" not in selected.meta and "verification" not in selected.meta


@pytest.mark.parametrize(("filler", "valid_quote"), [(1, True), (900, True), (1, False)])
def test_log_range_conflict_uses_overlapping_aliases_and_checks_only_delivered_quotes(tmp_path, filler, valid_quote):
    quote = "WARN settlement returned eleven"
    hidden = "INFO first line outside both claims"
    (tmp_path / "service.log").write_bytes(f"{hidden}\r\n".encode() + b"INFO heartbeat\r\n" * filler +
                                           f"{quote}\r\nINFO after range\r\n".encode())
    last = filler + 2
    left = f"log:service.log#L2-L{last}"
    right = f"service.log:L{last}-{last}"
    evidence = "log:service.log#L2-L2"
    steps = iter([_note("The audit found an issue", "positive", left),
                  _note("The audit passed", "negative", right), _act("answer", value=7, evidence=[evidence])])
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000, profile="knowledge")

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        assert hidden not in user and "after range" not in user
        if system.startswith("Locate primary evidence"):
            return json.dumps({"quotes": [quote] if quote in user else []})
        if system.startswith("Independently adjudicate"):
            assert quote in user
            if filler > 1:
                assert "INFO heartbeat" not in user
            label = "X" if 'Claim X: {"claim": "The audit found' in user else "Y"
            return json.dumps({"verdict": label, "quote": quote if valid_quote else hidden})
        if system.startswith("You are the orchestrator. Before finalizing"):
            assert quote in user
            return '{"value":11}'
        return next(steps)

    client = FakeClient(responder=respond)
    task = Task("numeric", "T2", 0, 0, "What amount was returned?")
    out, board, events = _run(tmp_path, client, task=task, idx=idx)
    assert out.answer == 11
    assert out.meta["conflicts"] == {"found": 1, "resolved": int(valid_quote), "undecided": int(not valid_quote)}
    assert [entry["status"] for entry in board] == (["verified", "refuted"] if valid_quote else ["conflict"] * 2)
    if valid_quote:
        assert all(f"log:service.log#L{last}-L{last}: {quote}" in entry["reason"] for entry in board)
    assert any(event.call_run_id == "review.conflict-source" for event in events) == (filler > 1)
    assert sum(call["run_id"] == "review.adjudicate" for call in client.calls) == (1 if valid_quote else 2)


@pytest.mark.parametrize("source", ["raw", "summary"])
def test_conflict_citations_distinguish_log_summary_offsets_from_raw_offsets(tmp_path, source):
    (tmp_path / "service.log").write_text("WARN id=job-01 settlement stalled " + "extra " * 70 +
                                         "\nINFO dispatch succeeded\n", encoding="utf-8", newline="\n")
    summary = "log:service.log#summary"
    quote = "<level> id=<id> settlement stalled"
    evidence = "log:service.log#L1-L1" if source == "raw" else "log:service.log#template/2"
    steps = iter([_note("The audit found an issue", "positive", summary),
                  _note("The audit passed", "negative", "log:service.log#template/1"),
                  _act("answer", value=7, evidence=[evidence])])
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000, profile="knowledge")

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("Independently adjudicate"):
            assert source == "summary" and quote in user
            assert "job-01" not in user and "WARN" in user
            return json.dumps({"verdict": "both-wrong", "quote": quote})
        if system.startswith("You are the orchestrator. Before finalizing"):
            assert "### log:service.log#template/1" in user
            return '{"value":11}'
        return next(steps)

    client = FakeClient(responder=respond)
    out, board, _ = _run(tmp_path, client, task=Task("numeric", "T2", 0, 0, "What amount was returned?"), idx=idx)
    if source == "summary":
        assert out.answer == 11 and out.meta["conflicts"] == {"found": 1, "resolved": 1, "undecided": 0}
        assert all(entry["status"] == "refuted" and "#template/1:" in entry["reason"] for entry in board)
    else:
        assert out.answer == 7 and out.meta["conflicts"] == {"found": 0, "resolved": 0, "undecided": 0}
        assert all(entry["status"] == "conflict" for entry in board)


_STRUCTURED_FILES = {
    "orders.yaml": "openapi: 3.0.0\npaths:\n  /orders:\n    get:\n      operationId: listOrders\n",
    "orders.sql": "CREATE TABLE billing.orders (\n    id INTEGER PRIMARY KEY\n);\n"
                  "ALTER TABLE billing.orders ADD COLUMN total INTEGER;\n",
    "orders.log": "WARN id=raw-101 settlement stalled\nINFO dispatch succeeded\n",
}
_STRUCTURED_EVIDENCE = {
    "api:orders.yaml#GET /orders": "operationId: listOrders",
    "table:orders.sql#billing.orders": "ALTER TABLE billing.orders ADD COLUMN total INTEGER;",
    "log:orders.log#summary": "<level> id=<id> settlement stalled",
    "log:orders.log#template/2": "<level> dispatch succeeded",
    "log:orders.log#L1-L1": "WARN id=raw-101 settlement stalled",
}


@pytest.mark.parametrize(("address", "lines"), [
    ("api:orders.yaml#GET /orders", "orders.yaml:L5-5"),
    ("table:orders.sql#billing.orders", "orders.sql:L4-4"),
])
def test_adjudication_reads_structured_declarations_and_their_physical_aliases(tmp_path, address, lines):
    for name, text in _STRUCTURED_FILES.items():
        (tmp_path / name).write_text(text, encoding="utf-8", newline="\n")
    quote = _STRUCTURED_EVIDENCE[address]
    task = Task("audit", "T7", 0, 0, "List the declarations that violate the rule.")
    steps = iter([_note("Violates the rule", "positive", address, address),
                  _note("Complies with the rule", "negative", lines, address),
                  _act("answer", value=[address])])

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("Independently adjudicate"):
            assert quote in user and address in user
            label = "X" if 'Claim X: {"claim": "Violates' in user else "Y"
            return json.dumps({"verdict": label, "quote": quote})
        return next(steps)

    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000, profile="knowledge")
    out, board, _ = _run(tmp_path, FakeClient(responder=respond), task=task, idx=idx)
    assert out.answer == [address] and out.meta["unverified_items"] == []
    assert out.meta["conflicts"] == {"found": 1, "resolved": 1, "undecided": 0}
    assert [entry["status"] for entry in board] == ["verified", "refuted"]


def test_item_verification_uses_canonical_structured_addresses_without_prior_claims(tmp_path):
    for name, text in _STRUCTURED_FILES.items():
        (tmp_path / name).write_text(text, encoding="utf-8", newline="\n")
    task = Task("audit", "T7", 0, 0, "List the items that violate the rule.")
    items = list(_STRUCTURED_EVIDENCE)

    def respond(messages):
        system, user = (msg["content"] for msg in messages)
        if system.startswith("Verify this single"):
            item = user.partition("\nItem\n")[2].splitlines()[0]
            quote = _STRUCTURED_EVIDENCE[item]
            assert task.prompt in user and quote in user
            if item.endswith("#summary"):
                assert "raw-101" not in user
            return json.dumps({"verdict": "verified", "quote": quote})
        return _act("answer", value=items)

    idx = orchestrator.build_index(tmp_path, llm=None, run_id="review", window=6000, profile="knowledge")
    out, board, _ = _run(tmp_path, FakeClient(responder=respond), task=task, idx=idx,
                         techniques=Techniques(protocol="v2", verify="on", resolve="off"))
    assert out.answer == items and out.meta["unverified_items"] == []
    assert out.meta["verification"] == {"checked": len(items), "kept": len(items), "dropped": 0, "unverified": 0}
    assert [(entry["item"], entry["addresses"], entry["status"]) for entry in board] == [
        (item, [item], "verified") for item in items
    ]
