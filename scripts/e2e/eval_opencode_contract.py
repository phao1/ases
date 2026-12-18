#!/usr/bin/env python3
"""Exercise packaged Linux x64 OpenCode and ASES agents with real Git edits and loopback model replies.

Run from the repository root with PYTHONPATH=src python3 scripts/e2e/eval_opencode_contract.py.
TMPDIR must allow execution of the packaged binaries.
"""

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from eval_agent_contract import EDIT, MODEL, PREFIX, Contract, Responder, call, completion, require

from ases.agent_package import build
from ases.eval_bundle import VERSION
from ases.eval_experiments import preview
from ases.eval_metrics import experiment_metrics
from ases.eval_trace import parse

PLAN = "OpenCode found the original assignment in value.py:1."


def git(root: Path, *args: str) -> str:
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(root.parent / "home"), "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                                   cwd=root, env=env, text=True)


def checkout(root: Path) -> dict[str, str | None]:
    git(root, "init", "-q")
    git(root, "add", "value.py")
    git(root, "commit", "-qm", "base")
    return {"TMPDIR": str(root.parent.resolve()), "PYTHONPATH": None}


def fixture(scout: bool, anthropic: bool, create: bool) -> Responder:
    def respond(number: int, body: dict, root: Path) -> dict:
        require(number <= (5 if scout else 3), "Unexpected additional request")
        require(body["model"] == MODEL.removeprefix("myai/"), "Wrong model route")
        tools = {item.get("function", item)["name"] for item in body.get("tools", [])}
        messages = str(body["messages"])
        path = root.resolve() / ("added.py" if create else "value.py")
        name, args, text = "", {}, "Updated value"
        if "done" in tools:
            require(scout and PLAN in messages, "ASES did not receive the OpenCode handoff")
            if path.exists() and path.read_text() == "value = 2\n":
                name, args = "done", {"summary": text}
            elif create:
                name, args = "Write", {"file": path.name, "content": "value = 2\n"}
            else:
                name, args = "Edit", EDIT
        elif tools and scout:
            require(tools == {"read", "glob", "grep"}, "Scout permissions changed")
            if "value = 1" in messages:
                text = PLAN
            else:
                name, args = "read", {"filePath": str(root.resolve() / "value.py")}
        elif tools and not path.exists():
            name, args = "write", {"filePath": str(path), "content": "value = 2\n"}
        elif tools and path.read_text() == "value = 1\n":
            name, args = "edit", {"filePath": str(path), "oldString": "value = 1", "newString": "value = 2"}
        # OpenCode also asks for a title without advertising tools.
        ident = f"call-{number}"
        if not anthropic:
            return completion(call(name, args, ident)) if name else completion(text=text)
        block = ({"type": "tool_use", "id": ident, "name": name, "input": args}
                 if name else {"type": "text", "text": text})
        return {"content": [block], "stop_reason": "tool_use" if name else "end_turn",
                "usage": {"input_tokens": 100, "output_tokens": 10}}

    return respond


def check(binary: Path, mode: str, window: int, protocol: str, create: bool) -> None:
    scout, anthropic = mode == "scout", protocol == "anthropic"
    target = "added.py" if create else "value.py"
    env = {"OPENAI_BASE_URL": None, "OPENAI_API_KEY": None,
           "ANTHROPIC_BASE_URL": "http://127.0.0.1:{PORT}" + PREFIX} if anthropic else {}
    with Contract(binary).run(fixture(scout, anthropic, create), prepare=checkout, env=env) as run:
        route = PREFIX + ("/messages" if anthropic else "/chat/completions")
        require(all(path == route for path, _ in run.requests), "Wrong proxy path")
        stats = parse(run.stdout)["summary"]["ases"]
        require(stats["requested_window"] == stats["window"] == window, "Wrong context window")
        require(stats["opencode"] == mode and stats["opencode_version"] == VERSION, "Wrong OpenCode role or version")
        require(stats["opencode_status"] == "succeeded" and stats["opencode_steps"] == 2, "OpenCode did not finish")
        require(stats["calls"]["opencode"] == 3 and stats["calls"]["main"] == (2 if scout else 0), "Wrong call split")
        require(stats["unmetered"] == stats["rejected"] == 0, "Incomplete model accounting")
        count, usage = len(run.requests), run.result["usage"]
        require(usage["input_tokens"] == 100 * count and usage["output_tokens"] == 10 * count, "Wrong usage totals")
        require(run.result["num_turns"] == 2, "Wrong turn count")
        if not scout:
            require(stats["new_files"] == int(create), "Wrong native OpenCode new file count")
        tool = "read" if scout else "write" if create else "edit"
        require(any(block.get("name") == f"opencode_{tool}" for event in run.events if event["type"] == "assistant"
                    for block in event["message"]["content"]), "OpenCode tool missing from agent log")
        require(git(run.root, "diff", "--name-only").strip() == target, "Wrong files visible to grader")
        require("+value = 2" in git(run.root, "diff") and not git(run.root, "diff", "--cached"), "Wrong Git patch")
    print(f"PASS {mode} {window // 1000}K {protocol} {'create' if create else 'edit'}", flush=True)


def check_scout_handoff(binary: Path) -> None:
    """A model which keeps searching while tools are offered must still hand off to ASES."""
    reads = 0

    def respond(number: int, body: dict, root: Path) -> dict:
        nonlocal reads
        tools = {item["function"]["name"] for item in body.get("tools", [])}
        if "done" in tools:
            require(PLAN in str(body["messages"]), "Missing final scout plan")
            if (root / "value.py").read_text() == "value = 1\n":
                return completion(call("Edit", EDIT))
            return completion(call("done", {"summary": "Updated"}))
        if not tools:
            if "search budget is over" in str(body["messages"]):
                require(reads == 5, "Wrong number of exploration rounds")
                return completion(text=PLAN)
            return completion(text="Fixture title")
        reads += 1
        require(reads <= 5, "Still offered tools on the handoff request")
        return completion(call("grep", {"pattern": f"value|test{reads}"}, f"search-{number}"))

    with Contract(binary).run(respond, prepare=checkout) as run:
        stats = parse(run.stdout)["summary"]["ases"]
        require(stats["opencode_status"] == "succeeded" and stats["scout_handoff"] == "rounds", "No handoff")
        require(stats["opencode_steps"] == 6 and stats["calls"]["main"] == 2, "Main agent failed to take over")
        require(stats["calls"]["opencode"] + 2 == len(run.requests), "Unmetered handoff")
        require("+value = 2" in git(run.root, "diff"), "Missing main agent edit")
    print("PASS scout bounded search, metered handoff and main edit", flush=True)


def check_parallel_opening(binary: Path) -> None:
    # Force five real index partitions and require five overlapping requests
    # at the loopback provider. A serial implementation cannot pass the barrier.
    files = {f"part{i}.py": f"block{i} = {i}\n#" + "x" * 180_000 + "\n" for i in range(5)}
    responding = threading.Barrier(5, timeout=12)
    scout = fixture(True, False, False)

    def respond(number: int, body: dict, root: Path) -> dict:
        messages = str(body["messages"])
        tools = {item["function"]["name"] for item in body.get("tools", [])}
        if "done" in tools:
            require(number in (9, 10) and PLAN in messages, "Main started before the opening finished")
            require(all(f"lead for {file}" in messages for file in files), "Missing evidence in the main prompt")
            return completion(call("Edit", EDIT)) if number == 9 else completion(call("done", {"summary": "Updated"}))
        if "[ASES opening]" in messages:
            require(not tools and PLAN in messages, "Opening should be read-only and include the handoff")
            matches = [file for file in files if f"### {file}" in messages]
            require(len(matches) == 1, "Each expert must see one distinct partition")
            responding.wait()
            file = matches[0]
            claim = {"id": "fact", "text": f"lead for {file}", "addresses": [file + ":L1-1"],
                     "confidence": "high", "basis": "read"}
            return completion(text=json.dumps({"kind": "finding", "claims": [claim], "requests": []}))
        return scout(number, body, root)

    with Contract(binary).run(respond, prepare=checkout, files=files) as run:
        summary = parse(run.stdout)["summary"]
        stats = summary["ases"]
        require(stats["opening_peak"] == stats["opening_evidence"] == stats["opening_replies"] == 5,
                "Did not receive five concurrent, source-backed reviews")
        require(stats["opening_tokens"] == 550 and stats["opening_calls"] == stats["calls"]["expert"] == 5,
                "Bad opening ledger")
        require(stats["calls"]["main"] == summary["turns"] == 2 and stats["window"] == 200_000,
                "Opening counted as a main turn or changed the window")
        require(len(run.requests) == sum(stats["calls"].values()) == 10 and summary["total_input_tokens"] == 1000,
                "Bad total usage")
        require(summary["abilities"]["experts"] == 5 and "ask_region" not in summary["tools"],
                "Missing opening coverage or spurious tool calls")
        require(git(run.root, "diff", "--name-only").strip() == "value.py", "Unexpected patch")
    print("PASS scout, 5 concurrent regional experts, metered evidence, main edit and finish", flush=True)


def check_length_recovery(binary: Path) -> None:
    main = 0
    scout = fixture(True, False, False)

    def respond(number: int, body: dict, root: Path) -> dict:
        nonlocal main
        tools = {item["function"]["name"] for item in body.get("tools", [])}
        messages = str(body["messages"])
        if "done" not in tools:
            if "[ASES automatic recovery]" in messages:
                require(not tools, "Recovery expert received write tools")
                return completion(text='{"kind":"finding","claims":[],"requests":[]}')
            return scout(number, body, root)
        main += 1
        require(PLAN in messages, "Recovery lost the scout handoff")
        if main in (1, 2):
            return completion(call("Read", {"file": "other.py" if main == 1 else "value.py"}))
        if main in (3, 4):
            limit = 16_384 if main == 3 else 32_768
            require(body["max_tokens"] == limit, "Expected exactly one extended retry")
            reply = completion(reason="length")
            reply["choices"][0]["message"]["reasoning_content"] = "private-reasoning-marker"
            reply["usage"].update(completion_tokens=limit, output_tokens_details={"reasoning_tokens": limit})
            return reply
        if main == 5:
            require("temporarily hidden" in messages and "ask_region" in messages, "Missing compact recovery turn")
            require(body["max_tokens"] == 16_384, "Extended allowance persisted past retry")
            return completion(call("Edit", EDIT))
        require(main == 6, "Unexpected additional main turn")
        return completion(call("done", {"summary": "Updated"}))

    with Contract(binary).run(respond, prepare=checkout, files={"other.py": "other = 0\n"}) as run:
        stats = parse(run.stdout)["summary"]["ases"]
        require(stats["reasoning_cutoffs"] == 2 and stats["resumed_after_cutoff"] == 1, "Missing recovery evidence")
        require("private-reasoning-marker" not in run.stdout + run.stderr + str(run.requests), "Replayed hidden text")
        require(stats["calls"]["expert"] == 1 and stats["calls"]["main"] == 6, "Incorrect expert accounting")
        require(sum(stats["calls"].values()) == len(run.requests), "Unmetered recovery")
        require("+value = 2" in git(run.root, "diff"), "Main agent failed to edit after a length stop")
    print("PASS scout, two output cutoffs, metered recovery expert, main edit and finish", flush=True)


def check_quick() -> None:
    class Suite:
        base_url = "https://example.invalid/eval"

        def tasks(self, suite):
            return [{"short_id": "expr-try-catch-errors"}]

        def model_windows(self):
            return {MODEL: 200_000}

    plan = preview(Suite(), {"suite": "perf-acceptance", "key": "quick", "model": MODEL})
    arm = plan["arms"][0]
    with TemporaryDirectory(prefix="ases-quick-") as directory:
        binary = build(Path(directory), opencode=arm["opencode"], window=arm["window"],
                       abilities=arm["abilities"], time_limit_s=arm["time_limit_s"]).path
        with Contract(binary).run(fixture(True, False, False), prepare=checkout) as run:
            stats = parse(run.stdout)["summary"]
            stats["patch"] = "nonempty" if git(run.root, "diff").strip() else "empty"
            attempt = {"id": 7, "short_id": plan["tasks"][0], "status": "done",
                       "resolved": (run.root / "value.py").read_text() == "value = 2\n"}
            data = [{"id": "local", "status": "done", "rounds": [
                {"rep": 1, "evaluation_id": 1, "attempts": [attempt]}]}]
            result = experiment_metrics(plan, data, {"local": {(1, "7"): stats}})["check"]
            require(result["passed"] and result["verified"], "Quick check could not verify the real binary's trace")
        print("PASS quick 200K real scout, main edit, patch and execution checks", flush=True)
        # Deliberately stall the model for an abbreviated deadline. The runner must get a terminal record.
        def stalled(number: int, body: dict, root: Path) -> dict:
            time.sleep(4)
            return completion(text=PLAN)

        limited = build(Path(directory), opencode="scout", window=200_000, time_limit_s=2).path
        with Contract(limited).run(stalled, prepare=checkout, status=1) as run:
            summary = parse(run.stdout)["summary"]
            require(summary["failed"] and summary["ases"].get("timed_out"), "Missing quick timeout record")
            require(not git(run.root, "diff"), "The failed scout unexpectedly changed the worktree")
        print("PASS quick timeout reports failure and leaves no patch", flush=True)


def main() -> None:
    check_quick()
    for mode, window in (("scout", 200_000), ("native", 1_000_000), ("native", 200_000)):
        with TemporaryDirectory(prefix="ases-opencode-") as directory:
            binary = build(Path(directory), opencode=mode, window=window).path
            check(binary, mode, window, "openai", create=window == 1_000_000)
            if mode == "scout":
                check_scout_handoff(binary)
                check_parallel_opening(binary)
                check_length_recovery(binary)
            if mode == "scout" or window == 1_000_000:
                check(binary, mode, window, "anthropic", create=mode == "scout")


if __name__ == "__main__":
    main()
