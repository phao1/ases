"""Scripted protocol scenarios shared by the offline portal and regression tests."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ases.bench.schema import Task
from ases.core import orchestrator
from ases.core.handoff import HandoffEvent, HandoffRecorder, read_events
from ases.core.messages import Claim, ContextMessage, Polarity, ProtocolVersion
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index.partition import Region

WINDOW = 10_000
type Decision = dict | Callable[[str], dict]


@dataclass(frozen=True)
class StoryRun:
    result: orchestrator.SolveOutcome
    board: dict | None
    client: FakeClient
    events: tuple[HandoffEvent, ...] = ()


def _act(action: str, **args: object) -> dict:
    return {"action": action, "args": args, "scratchpad": "Continue the plan."}


def _client(steps: list[Decision], experts: Callable[[str, bool], str],
            review: Callable[[str, str], str] | None = None) -> FakeClient:
    actions = iter(steps)

    def reply(messages: list[dict]) -> str:
        system, user = (message["content"] for message in messages)
        if system.startswith(("You are a region expert", "You are a read-only region expert", "Merge structured")):
            return experts(user, not system.startswith("You are a region expert"))
        if review is not None and not system.startswith("You are the orchestrator"):
            return review(system, user)
        decision = next(actions)
        return json.dumps(decision(user) if callable(decision) else decision)

    return FakeClient(responder=reply)


def _finding(v2: bool, text: str, address: str, *, item: str = "", polarity: Polarity | None = None) -> str:
    if v2:
        claim = Claim("claim", text, [address], "high", "read", item, polarity)
        return ContextMessage("expert", "orchestrator", "finding", [claim]).to_json()
    return json.dumps({"answer": text, "evidence": [address], "outside_dependencies": []})


def _index(root: Path, *region_files: tuple[str, ...]) -> orchestrator.Index:
    index = orchestrator.build_index(root, llm=None, run_id="replay", window=WINDOW)
    index.regions = [Region(f"r{i}", list(files), sum(index.graph.files[file] for file in files))
                     for i, files in enumerate(region_files, 1)]
    return index


def _finish(root: Path, run_id: str, result: orchestrator.SolveOutcome, client: FakeClient,
            recorder: HandoffRecorder | None = None) -> StoryRun:
    path = root / ".ases" / "board" / f"{run_id}.json"
    board = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    return StoryRun(result, board, client, tuple(read_events(recorder.path)) if recorder else ())


def _qa(root: Path, protocol: ProtocolVersion, client: FakeClient, *region_files: tuple[str, ...],
        audit: bool = False, techniques: Techniques = Techniques(), prompt: str = "Read the repository and answer the question.") -> StoryRun:
    task = Task("replay", "T6" if audit else "T2", 0, 0, prompt)
    result = orchestrator.solve_qa(task, root, _index(root, *region_files), llm=client, run_id="replay",
                                   window=WINDOW, protocol=protocol, techniques=techniques)
    return _finish(root, "replay", result, client)


def _ask(region: str = "r1") -> dict:
    return _act("ask_region", region=region, question="Find the applicable repository rule.")


def eviction(root: Path, protocol: ProtocolVersion) -> StoryRun:
    (root / "rules.py").write_text("def amount():\n    return 47\n", encoding="utf-8", newline="\n")
    fact = "Recorded regional amount is 47"

    def answer(user: str) -> dict:
        assert fact not in user.partition("# BOARD\n")[0]
        return _act("answer", value=47 if fact in user else 0)

    client = _client([_ask(), *[_act("calc", expr="1+1")] * 3, answer],
                     lambda _, v2: _finding(v2, fact, "sym:rules.amount"))
    return _qa(root, protocol, client, ("rules.py",))


def edited_claim(root: Path, protocol: ProtocolVersion) -> StoryRun:
    (root / "rules.py").write_text("def quota():\n    return 7\n", encoding="utf-8", newline="\n")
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
    return _finish(root, "edit", result, client, recorder)


def conflicting_experts(root: Path, protocol: ProtocolVersion) -> StoryRun:
    (root / "rule.py").write_text("def check():\n    return False\n", encoding="utf-8", newline="\n")
    (root / "summary.py").write_text("SUMMARY = 'check always returns True'\n", encoding="utf-8", newline="\n")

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

    client = _client([_ask(), _ask("r2"), reconcile,
                      _act("board", op="refute", id="c000002", reason="The original returns False."),
                      _act("board", op="verify", id="c000001", reason="The original returns False."),
                      _act("answer", value=["rule.check"])], experts)
    return _qa(root, protocol, client, ("rule.py",), ("summary.py",), audit=True)


def unseen_file(root: Path, protocol: ProtocolVersion) -> StoryRun:
    (root / "visible.py").write_text("DEFAULT = 0\n", encoding="utf-8", newline="\n")
    (root / "overlooked.py").write_text("def amount():\n    return 89\n# " + "x" * 32_500, encoding="utf-8", newline="\n")

    def experts(user: str, v2: bool) -> str:
        assert "return 89" not in user
        if v2:
            return ContextMessage("expert", "orchestrator", "finding").to_json()
        return json.dumps({"answer": "no findings", "evidence": [], "outside_dependencies": []})

    def follow_up(user: str) -> dict:
        assert "Files the expert could not see:" not in user  # The observation has rotated out.
        if "Unseen (expert:r1): overlooked.py" in user:
            return _act("read_symbol", symbol="overlooked.amount")
        return _act("answer", value=0)

    client = _client([_ask(), _act("calc", expr="1"), _act("calc", expr="2"), follow_up,
                      lambda user: _act("answer", value=89 if "    return 89" in user else 0)], experts)
    return _qa(root, protocol, client, ("visible.py", "overlooked.py"))


def outside_request(root: Path, protocol: ProtocolVersion) -> StoryRun:
    (root / "local.py").write_text("from dependency import price\n", encoding="utf-8", newline="\n")
    (root / "dependency.py").write_text("def price():\n    return 67\n", encoding="utf-8", newline="\n")

    def experts(user: str, v2: bool) -> str:
        if "return 67" in user:
            return _finding(v2, "Resolved price is 67", "sym:dependency.price")
        if v2:
            return ContextMessage("expert", "orchestrator", "request", requests=["sym:dependency.price"]).to_json()
        return json.dumps({"answer": "Price depends on another region", "evidence": [],
                           "outside_dependencies": ["dependency.price"]})

    client = _client([_ask(), lambda user: _act("answer", value=67 if "Resolved price is 67" in user else 0)], experts)
    return _qa(root, protocol, client, ("local.py",), ("dependency.py",))


def recursive_split(root: Path, protocol: ProtocolVersion) -> StoryRun:
    path = root / "amount.py"
    path.write_text("# unrelated\n" * 2200 + "def amount():\n    return 89\n", encoding="utf-8", newline="\n")

    def expert(user: str, v2: bool) -> str:
        if "return 89" in user:
            return _finding(v2, "The amount found at the end is 89", "amount.py:L2202-2202")
        if v2:
            return ContextMessage("expert", "board", "finding").to_json()
        return json.dumps({"answer": "no findings", "evidence": [], "outside_dependencies": []})

    client = _client([_ask(), lambda user: _act("answer", value=89 if "amount found at the end is 89" in user else 0)], expert)
    return _qa(root, protocol, client, (path.name,), techniques=Techniques(recursive="on" if protocol == "v2" else "off"))


def automatic_review(root: Path, protocol: ProtocolVersion) -> StoryRun:
    (root / "rules.py").write_text("def amount():\n    return 11\n\ndef default():\n    return 7\n", encoding="utf-8", newline="\n")

    def review(system: str, user: str) -> str:
        if system.startswith("Independently adjudicate"):
            verdict = "X" if 'Claim X: {"claim": "Amount differs from 7"' in user else "Y"
            return json.dumps({"verdict": verdict, "quote": "return 11"})
        assert "Verify this single" in system and "return 7" in user
        return json.dumps({"verdict": "refuted", "quote": "return 7"})

    def note(text: str, polarity: Polarity) -> dict:
        return _act("board", op="note", text=text, item="rules.amount", polarity=polarity,
                    addresses=["sym:rules.amount"])

    client = _client([note("Amount differs from 7", "positive"), note("Amount complies", "negative"),
                      _act("answer", value=["rules.amount", "rules.default"])], lambda *_: "", review=review)
    return _qa(root, protocol, client, ("rules.py",), audit=True,
               techniques=Techniques(resolve="on", verify="on"), prompt="List every function that returns an amount other than 7.")


STORIES = {
    "eviction": eviction,
    "edited_claim": edited_claim,
    "conflicting_experts": conflicting_experts,
    "unseen_file": unseen_file,
    "outside_request": outside_request,
    "recursive_split": recursive_split,
    "automatic_review": automatic_review,
}
