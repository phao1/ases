"""An unbindable declaration falls back to the control source check, not to silence."""

import json

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient

_RULE = "List configuration keys or functions that violate the policy."
_BASE = "protocol=v2,index=knowledge,verify=on,resolve=off"


def _act(action, **args):
    return json.dumps({"action": action, "args": args})


def _note(item, address):
    return _act("board", op="note", item=item, text="possible violation", polarity="positive", addresses=[address])


def _solve(tmp_path, steps, review, *, mode="item", calls=20):
    replies = iter(steps)

    def respond(messages):
        system, user = [message["content"] for message in messages]
        if system.startswith("Verify this single"):
            return json.dumps(review(system, user))
        return next(replies)

    llm = FakeClient(responder=respond)
    idx = orchestrator.build_index(tmp_path, llm=None, run_id=mode, window=10_000, profile="knowledge")
    out = orchestrator.solve_qa(Task("audit", "T7", 0, 0, _RULE), tmp_path, idx, llm=llm,
                                techniques=Techniques.from_flags([_BASE, f"merge={mode}"]),
                                run_id=mode, window=10_000, max_calls=calls)
    for call in llm.calls:
        assert sum(tokens.estimate(message["content"]) for message in call["messages"]) + call["max_tokens"] <= 10_000
    rows = json.loads((tmp_path / f".ases/board/{mode}.json").read_text(encoding="utf-8"))["entries"]
    return out, rows, [call for call in llm.calls if call["run_id"].endswith(".verify")]


@pytest.mark.parametrize(("status", "answer", "unverified"), [
    ("verified", ["missing.fn"], []),
    ("refuted", [], []),
])
def test_missing_declaration_falls_back_to_control_verification(tmp_path, status, answer, unverified):
    (tmp_path / "guide.md").write_text("# Rate\nAllowed value is 7.\n", encoding="utf-8")
    steps = [_note("missing.fn", "guide.md#rate"), _act("answer", value=["missing.fn"])]

    def judge(system, user):
        assert system.startswith("Verify this single proposed audit item against the rule in the question and")
        assert "missing.fn" in user and "Allowed value is 7." in user
        return {"verdict": status, "quote": "Allowed value is 7."}

    out, board, calls = _solve(tmp_path, steps, judge)
    assert len(calls) == 1
    assert out.answer == answer and out.meta["unverified_items"] == unverified
    assert out.meta["item_proof"] == {
        "pending": 1, "no_target": 0, "invalid_proof": 0,
        "accepted": int(status == "verified"), "refuted": int(status == "refuted"),
        "undecided": 0, "not_called": 0,
    }
    assert [entry["status"] for entry in board] == [status]
    assert "guide.md:L2-2" in board[0]["reason"]


def test_fallback_rejects_an_ungrounded_quote(tmp_path):
    (tmp_path / "guide.md").write_text("# Rate\nAllowed value is 7.\n", encoding="utf-8")
    steps = [_note("missing.fn", "guide.md#rate"), _act("answer", value=["missing.fn"])]

    out, board, calls = _solve(
        tmp_path, steps, lambda system, user: {"verdict": "verified", "quote": "Allowed value is 11."})
    assert len(calls) == 1 and out.answer == out.meta["unverified_items"] == ["missing.fn"]
    assert out.meta["item_proof"]["invalid_proof"] == 1
    assert [entry["status"] for entry in board] == ["proposed"]


def test_bindable_declaration_never_falls_back_after_an_invalid_strict_proof(tmp_path):
    (tmp_path / "rate.py").write_text("def bad():\n    return 11\n", encoding="utf-8")
    steps = [_note("rate.bad", "sym:rate.bad"), _act("answer", value=["rate.bad"])]

    out, board, calls = _solve(
        tmp_path, steps, lambda system, user: {"verdict": "verified", "quote": "return 11"})
    assert len(calls) == 1 and out.answer == out.meta["unverified_items"] == ["rate.bad"]
    assert out.meta["item_proof"]["invalid_proof"] == 1
    assert out.meta["item_proof"]["no_target"] == 0
    assert [entry["status"] for entry in board] == ["proposed"]
