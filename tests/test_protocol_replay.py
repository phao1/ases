"""Offline mechanism replays using the same scripted decisions on v1 and v2."""

import json
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.handoff import HandoffRecorder, read_events
from ases.core.messages import Claim, ContextMessage
from ases.gateway.client import FakeClient
from ases.index.partition import Region

WINDOW = 10_000
Decision = dict | Callable[[str], dict]


def _act(action: str, **args: object) -> dict:
    return {"action": action, "args": args, "scratchpad": "Continue the plan."}


def _client(steps: list[Decision], experts: Callable[[str, bool], str]) -> FakeClient:
    actions = iter(steps)

    def reply(messages: list[dict]) -> str:
        system, user = (message["content"] for message in messages)
        if system.startswith(("You are a region expert", "You are a read-only region expert")):
            return experts(user, "read-only region expert" in system)
        decision = next(actions)
        return json.dumps(decision(user) if callable(decision) else decision)

    return FakeClient(responder=reply)


def _finding(v2: bool, text: str, address: str, *, item: str = "", polarity=None) -> str:
    if v2:
        claim = Claim("claim", text, [address], "high", "read", item, polarity)
        return ContextMessage("expert", "orchestrator", "finding", [claim]).to_json()
    return json.dumps({"answer": text, "evidence": [address], "outside_dependencies": []})


def _index(root: Path, *region_files: tuple[str, ...]) -> orchestrator.Index:
    index = orchestrator.build_index(root, llm=None, run_id="replay", window=WINDOW)
    index.regions = [Region(f"r{i}", list(files), sum(index.graph.files[file] for file in files))
                     for i, files in enumerate(region_files, 1)]
    return index


def _qa(root: Path, protocol, client: FakeClient, *region_files: tuple[str, ...],
        audit: bool = False) -> orchestrator.SolveOutcome:
    task = Task("replay", "T6" if audit else "T2", 0, 0, "Read the repository and answer the question.")
    return orchestrator.solve_qa(task, root, _index(root, *region_files), llm=client, run_id="replay",
                                 window=WINDOW, protocol=protocol)


def _ask(region: str = "r1") -> dict:
    return _act("ask_region", region=region, question="Find the applicable repository rule.")


def test_finding_survives_scratchpad_and_observation_eviction(tmp_path):
    (tmp_path / "rules.py").write_text("def amount():\n    return 47\n")
    fact = "Recorded regional amount is 47"

    def answer(user: str) -> dict:
        assert fact not in user.partition("# BOARD\n")[0]
        return _act("answer", value=47 if fact in user else 0)

    for protocol, expected in [("v1", 0), ("v2", 47)]:
        client = _client([_ask(), *[_act("calc", expr="1+1")] * 3, answer],
                         lambda _, v2: _finding(v2, fact, "sym:rules.amount"))
        assert _qa(tmp_path, protocol, client, ("rules.py",)).answer == expected


def test_edited_claim_leads_to_reading_and_verifying_the_new_source(tmp_path):
    for protocol, expected in [("v1", "Quota was 7"), ("v2", "Quota is 8")]:
        root = tmp_path / protocol
        root.mkdir()
        file = root / "rules.py"
        before = "def quota():\n    return 7\n"
        file.write_text(before)
        read = _act("read_symbol", symbol="rules.quota")
        verify = _act("board", op="verify", id="c000001", reason="The quota is stated in the original source.")

        def after_edit(user: str) -> dict:
            return read if "Stale: 1" in user else _act("done", summary="Quota was 7")

        def note(user: str) -> dict:
            assert "[read_symbol" in user and "    return 8" in user
            return _act("board", op="note", id="c000001", text="Quota is 8", addresses=["sym:rules.quota"])

        client = _client([_ask(), read, lambda user: verify if "# BOARD\n" in user else _act("calc", expr="7"),
                          _act("replace", file="rules.py", old="return 7", new="return 8"), after_edit, note,
                          _act("board", op="verify", id="c000002", reason="The edited source returns 8."),
                          _act("done", summary="Quota is 8")],
                         lambda _, v2: _finding(v2, "Quota was 7", "sym:rules.quota"))
        recorder = HandoffRecorder(root / "handoffs" / "edit.jsonl", "edit")
        task = Task("edit", "T3", 0, 0, "Update the quota from 7 to 8.")
        result = orchestrator.solve_edit(task, root, _index(root, ("rules.py",)), llm=client, pi=None,
                                         run_id="edit", window=WINDOW, standalone=True, protocol=protocol,
                                         recorder=recorder)
        assert result.answer_text == expected
        assert file.read_text() == before.replace("7", "8")
        assert [event["action"] for event in result.meta["trace"]].count("read_symbol") == (2 if protocol == "v2" else 1)
        snapshot = root / ".ases" / "board" / "edit.json"
        if protocol == "v2":
            old, new = json.loads(snapshot.read_text())["entries"]
            assert old["status"] == "stale"
            assert old["address_hashes"]["sym:rules.quota"] == sha256(before.encode()).hexdigest()
            assert new["status"] == "verified" and new["supersedes"] == old["id"]
            assert new["version"] > old["version"]
            assert new["address_hashes"]["sym:rules.quota"] == sha256(file.read_bytes()).hexdigest()
            writes = [event.claims[0].verdict for event in read_events(recorder.path) if event.dst == "board"]
            assert writes == ["proposed", "verified", "stale", "proposed", "verified"]
        else:
            assert not snapshot.exists()


def test_conflicting_experts_trigger_source_review(tmp_path):
    (tmp_path / "rule.py").write_text("def check():\n    return False\n")
    (tmp_path / "summary.py").write_text("SUMMARY = 'check always returns True'\n")

    def experts(user: str, v2: bool) -> str:
        if "SUMMARY =" in user:
            return _finding(v2, "No exception in the rule", "sym:rule.check", item="**RULE.CHECK**", polarity="negative")
        return _finding(v2, "The check is an exception", "rule.py:L2-2", item="rule.check", polarity="positive")

    def reconcile(user: str) -> dict:
        board = user.partition("# BOARD\n")[2].partition("\n\n")[0]
        if not board:
            return _act("answer", value=[])
        rows = board.splitlines()
        assert rows[0].startswith("c000001 [conflict/positive]")
        assert rows[1].startswith("c000002 [conflict/negative]")
        return _act("read_symbol", symbol="rule.check")

    for protocol, expected in [("v1", []), ("v2", ["rule.check"])]:
        client = _client([_ask(), _ask("r2"), reconcile,
                          _act("board", op="refute", id="c000002", reason="The original returns False."),
                          _act("board", op="verify", id="c000001", reason="The original returns False."),
                          _act("answer", value=["rule.check"])], experts)
        result = _qa(tmp_path, protocol, client, ("rule.py",), ("summary.py",), audit=True)
        assert result.answer == expected
        if protocol == "v2":
            assert result.meta["unverified_items"] == []


def test_unseen_file_survives_and_prompts_a_follow_up(tmp_path):
    (tmp_path / "visible.py").write_text("DEFAULT = 0\n")
    (tmp_path / "overlooked.py").write_text("def amount():\n    return 89\n# " + "x" * 32_500)

    def experts(user: str, v2: bool) -> str:
        assert "return 89" not in user
        if v2:
            return ContextMessage("expert", "orchestrator", "finding").to_json()
        return json.dumps({"answer": "no findings", "evidence": [], "outside_dependencies": []})

    def follow_up(user: str) -> dict:
        assert "Files the expert could not see:" not in user  # the observation has already rotated out
        if "Unseen (expert:r1): overlooked.py" in user:
            return _act("read_symbol", symbol="overlooked.amount")
        return _act("answer", value=0)

    for protocol, expected in [("v1", 0), ("v2", 89)]:
        client = _client([_ask(), _act("calc", expr="1"), _act("calc", expr="2"), follow_up,
                          lambda user: _act("answer", value=89 if "    return 89" in user else 0)], experts)
        assert _qa(tmp_path, protocol, client, ("visible.py", "overlooked.py")).answer == expected


def test_request_loads_outside_source_and_reasks_once(tmp_path):
    (tmp_path / "local.py").write_text("from dependency import price\n")
    (tmp_path / "dependency.py").write_text("def price():\n    return 67\n")

    def experts(user: str, v2: bool) -> str:
        if "return 67" in user:
            return _finding(v2, "Resolved price is 67", "sym:dependency.price")
        if v2:
            return ContextMessage("expert", "orchestrator", "request", requests=["sym:dependency.price"]).to_json()
        return json.dumps({"answer": "Price depends on another region", "evidence": [],
                           "outside_dependencies": ["dependency.price"]})

    for protocol, expected in [("v1", 0), ("v2", 67)]:
        client = _client([_ask(), lambda user: _act("answer", value=67 if "Resolved price is 67" in user else 0)], experts)
        assert _qa(tmp_path, protocol, client, ("local.py",), ("dependency.py",)).answer == expected
        calls = [call for call in client.calls if call["run_id"] == "replay.expert"]
        assert len(calls) == (2 if protocol == "v2" else 1)
        if protocol == "v2":
            assert "### sym:dependency.price" in calls[1]["messages"][1]["content"]
