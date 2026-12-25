"""Exercise pending item verification through real QA dispatch and scripted review calls."""

import json
import re
from dataclasses import replace

import pytest

from ases import tokens
from ases.bench import ablation, formal_v2
from ases.bench.runners import run_techniques
from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.item_proof import item_blocks, proof_address
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index import codegraph
from ases.knowledge.spans import SourceReader

_RULE = "List functions returning a value other than 7."
_BASE = "protocol=v2,index=knowledge,verify=on,resolve=off"


def _act(action, **args):
    return json.dumps({"action": action, "args": args})


def _note(item, address):
    return _act("board", op="note", item=item, text="possible violation", polarity="positive", addresses=[address])


def _solve(tmp_path, steps, review, *, mode="item", kind="T6", calls=20):
    replies = iter(steps)

    def respond(messages):
        system, user = [m["content"] for m in messages]
        if system.startswith("Verify this single"):
            return json.dumps(review(user))
        return next(replies)

    llm = FakeClient(responder=respond)
    idx = orchestrator.build_index(tmp_path, llm=None, run_id=mode, window=10_000, profile="knowledge")
    out = orchestrator.solve_qa(Task("audit", kind, 0, 0, _RULE), tmp_path, idx, llm=llm,
                                techniques=Techniques.from_flags([_BASE, f"merge={mode}"]),
                                run_id=mode, window=10_000, max_calls=calls)
    for call in llm.calls:
        assert sum(tokens.estimate(msg["content"]) for msg in call["messages"]) + call["max_tokens"] <= 10_000
    rows = json.loads((tmp_path / f".ases/board/{mode}.json").read_text(encoding="utf-8"))["entries"]
    return out, rows, [call for call in llm.calls if call["run_id"].endswith(".verify")]


def test_crossed_witnesses_paired_same_rule_and_budget(tmp_path):
    (tmp_path / "rate.py").write_bytes(b"def bad():\r\n    return 11\r\ndef good():\r\n    return 7\r\n")
    steps = [_note("rate.bad", "sym:rate.good"), _note("rate.good", "sym:rate.bad"),
             _act("answer", value=["rate.bad", "rate.good"])]

    def judge(user):
        # This verifier obeys the question on the first implementation it actually sees.
        line, quote = re.search(r"(\d+)\|\s+(return \d+)", user).groups()
        return {"verdict": "refuted" if quote == "return 7" else "verified", "line": int(line), "quote": quote}

    old, _, before = _solve(tmp_path, steps, judge, mode="off")
    new, board, after = _solve(tmp_path, steps, judge)
    assert old.answer == ["rate.good"] and new.answer == ["rate.bad"]
    assert len(before) == len(after) == 2
    assert "item_proof" not in old.meta
    assert new.meta["item_proof"] == {
        "pending": 2, "no_target": 0, "invalid_proof": 0,
        "accepted": 1, "refuted": 1, "undecided": 0, "not_called": 0,
    }
    assert new.meta["unverified_items"] == []
    assert [e["status"] for e in board] == ["proposed", "proposed", "verified", "refuted"]
    assert board[2]["addresses"][0] == "sym:rate.bad" and "rate.py:L2-2" in board[2]["reason"]


@pytest.mark.parametrize(("line", "quote"), [
    (4, "return 7"), (2, "return 1"), (2, "11"), (1, "return 11"), (True, "def bad():"),
    ("2", "return 11"), (2, None), (2, "return 11\n"), (2, "return 11\nreturn 7"),
])
@pytest.mark.parametrize("status", ["verified", "refuted"])
def test_foreign_partial_or_ambiguous_proof_neither_promotes_nor_deletes(tmp_path, line, quote, status):
    (tmp_path / "rate.py").write_text("def bad():\n    return 11\ndef good():\n    return 7\n", encoding="utf-8")
    steps = [_note("rate.bad", "sym:rate.good"), _act("answer", value=["rate.bad"])]
    out, board, calls = _solve(tmp_path, steps, lambda _: {"verdict": status, "line": line, "quote": quote})
    assert out.answer == out.meta["unverified_items"] == ["rate.bad"]
    assert out.meta["item_proof"]["invalid_proof"] == 1
    assert len(calls) == len(board) == 1 and board[0]["status"] == "proposed"
    assert "return 7" in calls[0]["messages"][1]["content"]


def test_same_json_line_disjoint_keys_and_attached_policy(tmp_path):
    (tmp_path / "settings.json").write_text('{"actual":11,"neighbor":7}\n', encoding="utf-8")
    (tmp_path / "guide.md").write_text("# Rate\nAllowed value is 7.\n", encoding="utf-8")
    key = "key:settings.json#actual"
    steps = [_note(key, "guide.md#rate"), _act("answer", value=[key])]

    def judge(user):
        assert f'### {key}\n   1| "actual":11' in user and "Allowed value" in user and "neighbor" not in user
        return {"verdict": "verified", "line": 1, "quote": '"actual":11'}

    out, board, calls = _solve(tmp_path, steps, judge, kind="T7")
    assert len(calls) == 1 and out.meta["unverified_items"] == []
    assert board[-1]["addresses"] == [key, "guide.md#rate"]
    blocks = item_blocks(SourceReader(tmp_path, None), key, (), 1_000)
    assert proof_address(blocks[0], 1, '"neighbor":7') is None
    assert proof_address(blocks[0], 1, '"actual":11') == "settings.json:L1-1"
    assert not item_blocks(SourceReader(tmp_path, None), key, (), blocks[0].cost - 1)


def test_no_call_for_missing_or_ambiguous_target_or_exhausted_budget(tmp_path):
    for name in ("one", "two"):
        (tmp_path / f"{name}.py").write_text("def value():\n    return 11\n", encoding="utf-8")
    items = ["value", "absent.fn", "one.value"]
    out, _, calls = _solve(tmp_path, [_act("answer", value=items)], lambda _: {"verdict": "undecidable"})
    assert out.answer == out.meta["unverified_items"] == items
    assert len(calls) == 1 and out.meta["item_proof"]["no_target"] == 2
    assert out.meta["item_proof"]["undecided"] == 1
    out, _, calls = _solve(tmp_path, [_act("answer", value=items)], lambda _: {}, calls=1)
    assert not calls and out.meta["item_proof"]["not_called"] == 3


def test_unique_suffix_requires_complete_declaration_and_uses_exact_row(tmp_path):
    (tmp_path / "price.py").write_text("def amount():\n    return 71\n", encoding="utf-8")
    reader = SourceReader(tmp_path, codegraph.build(tmp_path))
    primary, = item_blocks(reader, "amount", [("missing.md",)], 200)
    assert primary.address == "sym:price.amount"
    assert proof_address(primary, 2, " return 71 ") == "price.py:L2-2"
    assert not item_blocks(reader, "price", (), 200)
    assert not item_blocks(reader, "price.py:L1", (), 200)
    assert not item_blocks(reader, "price.amount", [("price.py:L2",)], primary.cost - 1)


def test_cli_flags_round_trip_and_reject_inactive_experiments():
    selected = Techniques.from_flags([_BASE, "merge=item"])
    assert "merge" not in Techniques().to_dict() and "merge" not in Techniques.options()
    assert Techniques.parse(selected.to_dict()) == selected
    assert run_techniques(selected, "C", Task("audit", "T7", 0, 0, "")).merge == "item"
    for override in [{"verify": "off"}, {"protocol": "v1"}, {"merge": "unknown"}, {"resolve": "auto"}]:
        with pytest.raises(ValueError, match="merge"):
            replace(selected, **override)
    with pytest.raises(ValueError, match="merge"):
        run_techniques(selected, "C", Task("calc", "T8", 0, 0, ""))
    with pytest.raises(ValueError, match="merge"):
        formal_v2._selected_techniques(selected)
    with pytest.raises(ValueError, match="merge"):
        ablation._arms(["merge"], [], "C")
