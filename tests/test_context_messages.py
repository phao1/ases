import json

from ases import tokens
from ases.core import orchestrator
from ases.core.experts import ask_region
from ases.core.handoff import HandoffRecorder, read_events
from ases.core.messages import Claim, ContextMessage, Coverage
from ases.gateway.client import FakeClient
from ases.index.partition import Region


def test_schema_round_trip_and_malformed_reply():
    claim = Claim("a", "A rule", ["rule.py:L2-4", "sym:pkg.module.fn"], "medium", "read",
                  "pkg.module.fn", "negative")
    message = ContextMessage("expert:r1", "orchestrator", "refute", [claim],
                             Coverage(["rule.py"], ["docs/a%23b.md"]), ["key:settings.toml#rules.limit"])
    assert Claim.from_json(claim.to_json()) == claim
    assert ContextMessage.from_json(message.to_json()) == message

    for raw in ["{" * 900, '{"kind": "finding", "claims": [1], "requests": []}', "[]"]:
        result = ContextMessage.from_model(raw, src=message.src, dst=message.dst, coverage=message.coverage)
        assert result.kind == "finding" and result.coverage == message.coverage
        assert result.claims == [Claim("raw", raw[:300], [], "low", "inferred")]


def test_render_elides_text_first_and_always_preserves_unseen_and_requests():
    claims = [Claim(name, f"{name}-detail " * 300, ["rules.py:L1-1"], confidence, "read")
              for name, confidence in [("less", "low"), ("more", "high")]]
    message = ContextMessage("expert:r1", "orchestrator", "finding", claims,
                             Coverage(["rules.py"], ["omitted.py", "doc.md#details"]),
                             ["sym:outside.need", "key:config.toml#default"])
    medium = message.render(80)
    assert "- less" in medium and "- more" in medium and "less-detail " * 30 not in medium
    small = message.render(55)
    assert "Claims cut: 1" in small and "- more" in small and "- less" not in small
    assert tokens.estimate(small) <= 55
    for budget in (0, 30, 60, 80, 500):
        rendered = message.render(budget)
        assert all(address in rendered for address in message.coverage.unseen + message.requests)
        if budget == 0:
            assert "Claims cut: 2" in rendered


def test_expert_coverage_uses_the_loaded_source_and_downgrades_other_claims(tmp_path):
    (tmp_path / "visible.py").write_text("def rule():\n    return 2\n", encoding="utf-8", newline="\n")
    (tmp_path / "big.py").write_text("X = 3\n# " + "x" * 33_000, encoding="utf-8", newline="\n")
    (tmp_path / "other.py").write_text("Y = 4\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="coverage", window=10_000)
    idx.regions = [Region("r1", ["visible.py", "big.py"], 11_000)]
    raw = {
        "src": "fake", "dst": "fake", "kind": "answer", "coverage": {"seen": ["big.py", "other.py"], "unseen": []},
        "claims": [
            {"id": ident, "text": ident, "addresses": [address], "confidence": "high", "basis": "read"}
            for ident, address in [("visible", "sym:visible.rule"), ("skipped", "big.py:L1-1"),
                                   ("other", "other.py"), ("out_of_range", "visible.py:L3-3")]
        ],
        "requests": [],
    }
    llm = FakeClient(replies=[json.dumps(raw)])
    result = ask_region(idx, tmp_path, "r1", "What can you see?", llm=llm, run_id="coverage",
                        window=10_000, protocol="v2", for_sweep=True)
    msg = result.message
    assert msg is not None
    assert (msg.src, msg.dst) == ("expert:r1", "sweep")
    assert msg.coverage == Coverage(["visible.py"], ["big.py"])
    assert [claim.basis for claim in msg.claims] == ["read", "inferred", "inferred", "inferred"]


def test_one_hop_limits_source_and_forwards_remaining_requests(tmp_path):
    names = ["large.py", "a.py", "b.py", "c.py", "d.py", "e.py"]
    for n, name in enumerate(["local.py", *names]):
        (tmp_path / name).write_text(f"VALUE = {n}\n", encoding="utf-8", newline="\n")
    (tmp_path / "large.py").write_text("LARGE = 1\n# " + "x" * 32_000, encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="hop", window=10_000)
    idx.regions = [Region("r1", ["local.py"], 7)]
    first = ContextMessage("expert", "orchestrator", "request", requests=names[:-1])
    second = ContextMessage("expert", "orchestrator", "request", requests=["e.py", "a.py"])
    llm = FakeClient(replies=[first.to_json(), second.to_json()])
    recorder = HandoffRecorder(tmp_path / "handoffs" / "hop.jsonl", "hop")
    answer = ask_region(idx, tmp_path, "r1", "Find the values.", llm=llm, run_id="hop", window=10_000,
                        protocol="v2", recorder=recorder)
    assert answer.message is not None
    assert answer.message.coverage == Coverage(["local.py", "a.py", "b.py", "c.py"], [])
    assert answer.message.requests == ["large.py", "d.py", "e.py"]
    assert [call["run_id"] for call in llm.calls] == ["hop.expert", "hop.expert"]
    for call in llm.calls:
        assert sum(tokens.estimate(message["content"]) for message in call["messages"]) + call["max_tokens"] <= 10_000
    assert "### large.py" not in llm.calls[1]["messages"][1]["content"]
    assert [event.kind for event in read_events(recorder.path)] == ["load", "query", "load"]

    exhausted = FakeClient(replies=[ContextMessage("expert", "orchestrator", "request", requests=["large.py"]).to_json()])
    answer = ask_region(idx, tmp_path, "r1", "Read the rest.", llm=exhausted, run_id="hop", window=10_000,
                        protocol="v2")
    assert answer.message is not None and answer.message.requests == ["large.py"]
    assert len(exhausted.calls) == 1
