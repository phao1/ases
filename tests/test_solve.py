"""The standalone command with a scripted upstream and a local Pi executable."""

import json
import re
import runpy
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler

import pytest

from ases import cli, tokens
from ases.core import orchestrator
from ases.ledger import Ledger

_KEY_ENV = "ASES_SOLVE_TEST_KEY"
_KEY = "solve-test-placeholder"
_SOURCE = "def value():\n    return 7\n"
_WINDOW = 10_000


def _git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=repo, check=check, capture_output=True, text=True, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(_KEY_ENV, _KEY)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "rules.py").write_text(_SOURCE, encoding="utf-8", newline="\n")
    _git(root, "add", "rules.py")
    return root


def _reply(content, *, input_tokens=100, output_tokens=20, cached_tokens=25):
    return 200, {
        "choices": [{"message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens,
                  "prompt_cache_hit_tokens": cached_tokens,
                  "prompt_cache_miss_tokens": input_tokens - cached_tokens},
    }


def _action(name, *, scratchpad="", **args):
    return _reply({"action": name, "args": args, "scratchpad": scratchpad})


@pytest.fixture
def upstream(loopback_http):
    @contextmanager
    def start(replies, observe=None):
        responses = iter(replies)
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers["Authorization"], data))
                if observe is not None:
                    observe()
                status, response = next(responses, (500, {"error": "The test has no reply queued"}))
                body = json.dumps(response).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with loopback_http(Handler) as port:
            yield f"http://127.0.0.1:{port}/gateway/v1/", calls

    return start


def _args(repo, url, *extra):
    return ["solve", "--workdir", str(repo), "--window", str(_WINDOW),
            "--upstream-base-url", url, "--api-key-env", _KEY_ENV, *extra]


def _events(text):
    return [json.loads(line) for line in text.splitlines()]


@pytest.mark.parametrize("model", ["deepseek-v4-pro", "sandbox-model"])
def test_edit_runs_pi_and_flushes_events_to_file(repo, tmp_path, monkeypatch, fake_pi, upstream, capsys, model):
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_rules.py").write_text("from rules import value\n\ndef test_value():\n    assert value() == 8\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "tests")
    staged = _git(repo, "ls-files", "--stage").stdout
    monkeypatch.setenv("ASES_TEST_PROMPT", "Make the test pass")
    fake_pi('''
        import json
        import os
        import sys
        from pathlib import Path

        assert "ASES_SOLVE_TEST_KEY" not in os.environ
        assert "Edit ONLY the file rules.py." in sys.stdin.read()
        assert sys.argv[sys.argv.index("--model") + 1] in {"deepseek-v4-pro", "sandbox-model"}
        path = Path("rules.py")
        path.write_text(path.read_text().replace("return 7", "return 8"))
        print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": "Changed the value"}}))
    ''')
    events_path = tmp_path / "events" / "turn.jsonl"
    live = []
    replies = [
        _action("delegate", file="rules.py", instruction="Update the return value. " * 20),
        _action("run_tests"),
        _action("done", summary="Changed the value to 8.", scratchpad="The tests pass."),
    ]
    with upstream(replies, lambda: live.append(_events(events_path.read_text(encoding="utf-8")))) as (url, calls):
        assert cli.main(_args(repo, url, "--prompt-env", "ASES_TEST_PROMPT", "--model", model,
                              "--events", str(events_path))) == 0
    assert capsys.readouterr() == ("", "")
    events = _events(events_path.read_text(encoding="utf-8"))
    assert live[0] == events[:2]
    assert live[1][-1]["kind"] == "pi_end"
    assert events[0]["type"] == "session_started"
    session_id = events[0]["session_id"]
    assert re.fullmatch(r"ases-[0-9a-f]{12}", session_id)
    activities = events[1:-3]
    assert [event["kind"] for event in activities] == [
        "run_tests", "delegate", "pi_start", "pi_end", "run_tests", "done", "run_tests",
    ]
    assert all(set(event) == {"type", "kind", "detail"} and event["type"] == "activity"
               and len(event["detail"]) <= 300 for event in activities)
    assert "rules.py" in activities[1]["detail"] and "exit=0" in activities[3]["detail"]
    assert events[-3] == {"type": "usage", "input_tokens": 300, "cached_input_tokens": 75, "output_tokens": 60}
    assert events[-2] == {"type": "message", "text": "Changed the value to 8."}
    assert events[-1]["source_metrics"]["retrievals"] == events[-1]["source_metrics"]["expansions"] == 0
    assert events[-1] == {"type": "turn_completed", "final_message": events[-2]["text"], "answer": None,
                          "source_metrics": events[-1]["source_metrics"], "source_steps": [],
                          "calls": 3, "cost_usd": events[-1]["cost_usd"], "max_delivered_tokens": 120,
                          "window": _WINDOW}
    assert len(calls) == 3
    for path, authorization, request in calls:
        assert path == "/gateway/v1/chat/completions"
        assert authorization == f"Bearer {_KEY}"
        assert request["model"] == model and request["thinking"] == {"type": "disabled"}

    state = repo / ".ases"
    ledger = Ledger(state / "ledger.jsonl")
    assert all(entry["window"] == _WINDOW and entry["status"] == 200 for entry in ledger.entries())
    assert events[-1]["cost_usd"] == ledger.total_cost()
    assert (ledger.total_cost() > 0) == (model == "deepseek-v4-pro")
    session = json.loads((state / "sessions" / f"{session_id}.json").read_text(encoding="utf-8"))
    assert session["turns"] == [{"prompt": "Make the test pass", "final_message": events[-2]["text"],
                                 "scratchpad": "The tests pass."}]
    assert (repo / "rules.py").read_text(encoding="utf-8") == _SOURCE.replace("7", "8")
    assert _git(repo, "ls-files", "--stage").stdout == staged
    assert _git(repo, "rev-parse", "--verify", "HEAD", check=False).returncode != 0


def test_qa_resume_reuses_index_and_bills_current_turn(repo, tmp_path, monkeypatch, upstream, capsys):
    excluded = repo / ".ases" / "ignored.py"
    excluded.parent.mkdir()
    excluded.write_text("ignored = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-f", ".ases/ignored.py")
    state = repo / "local-state"
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Original question\n" + "背景" * 500, encoding="utf-8", newline="\n")
    build = orchestrator.build_index
    builds = []

    def count_build(*args, **kwargs):
        builds.append(kwargs["window"])
        return build(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "build_index", count_build)
    replies = [
        _action("ask_region", region="r0", question="What value?"),
        _reply({"answer": "seven", "evidence": ["rules.py:2"]}, input_tokens=200),
        _action("answer", value=7, derivation="rules.py returns 7", scratchpad="Checked rules.py:2"),
        _action("answer", value="seven", derivation="Same source"),
        _action("answer", value=7, derivation="Same source at a different window"),
        _action("answer", value=8, derivation="The return value changed"),
    ]
    with upstream(replies) as (url, calls):
        qa = _args(repo, url, "--mode", "qa", "--state-dir", str(state), "--max-calls", "3")
        monkeypatch.setattr(sys, "argv", ["ases", *qa, "--prompt-file", str(prompt)])
        with pytest.raises(SystemExit) as exit_code:
            runpy.run_module("ases", run_name="__main__")
        assert exit_code.value.code == 0
        first = _events(capsys.readouterr().out)
        session_id = first[0]["session_id"]
        assert [event["type"] for event in first] == [
            "session_started", "activity", "activity", "usage", "message", "turn_completed",
        ]
        assert first[1]["kind"] == "ask_region" and first[2]["kind"] == "answer"
        assert first[-3] == {"type": "usage", "input_tokens": 400, "cached_input_tokens": 75, "output_tokens": 60}
        assert first[-1]["answer"] == 7 and first[-1]["calls"] == 3
        assert first[-1]["max_delivered_tokens"] == 220

        excluded.write_text("ignored = 2\n", encoding="utf-8", newline="\n")
        (repo / "untracked.py").write_text("untracked = 3\n", encoding="utf-8", newline="\n")
        assert cli.main([*qa, "--prompt", "Follow-up question", "--session-id", session_id]) == 0
        resumed = _events(capsys.readouterr().out)
        assert resumed[0] == first[0]
        assert resumed[-3] == {"type": "usage", "input_tokens": 100, "cached_input_tokens": 25, "output_tokens": 20}
        assert resumed[-1]["answer"] == "seven" and resumed[-1]["calls"] == 1
        messages = calls[3][2]["messages"]
        user = messages[-1]["content"]
        history, current = user.split("## Current request\n", 1)
        history = history.split("# Task\n", 1)[1]
        assert history.startswith("## Previous turns\nUser: Original question")
        assert "rules.py returns 7" in history and "Checked rules.py:2" in history
        assert tokens.estimate(history) <= _WINDOW // 20 and current.startswith("Follow-up question")
        assert builds == [_WINDOW]

        assert cli.main([*qa, "--prompt", "Same code", "--window", "20000"]) == 0
        assert _events(capsys.readouterr().out)[-1]["window"] == 20_000
        assert builds == [_WINDOW]

        (repo / "rules.py").write_text(_SOURCE.replace("7", "8"), encoding="utf-8", newline="\n")
        assert cli.main([*qa, "--prompt", "What changed?"]) == 0
        assert _events(capsys.readouterr().out)[-1]["answer"] == 8
    assert builds == [_WINDOW, _WINDOW]
    snapshots = list((state / "index").iterdir())
    assert len(snapshots) == 2 and all(re.fullmatch(r"[0-9a-f]{64}", path.name) for path in snapshots)
    assert {json.loads(path.read_text(encoding="utf-8"))["window"] for path in snapshots} == {_WINDOW, 20_000}
    turns = json.loads((state / "sessions" / f"{session_id}.json").read_text(encoding="utf-8"))["turns"]
    assert [turn["prompt"] for turn in turns] == [prompt.read_text(encoding="utf-8"), "Follow-up question"]
    assert turns[0]["scratchpad"] == "Checked rules.py:2"
    entries = Ledger(state / "ledger.jsonl").entries()
    assert len(entries) == 6 and entries[1]["run_id"] == entries[0]["run_id"] + ".expert"
    assert entries[3]["run_id"] != entries[0]["run_id"]


@pytest.mark.parametrize(("failure", "expected_code"), [
    ("overflow", 4), ("local_window", 4), ("max_calls", 3), ("usd", 3), ("upstream", 1),
])
def test_solve_failure_events_and_exit_codes(repo, upstream, capsys, failure, expected_code):
    flags = []
    if failure == "overflow":
        replies = [_reply({"action": "answer", "value": 7}, input_tokens=_WINDOW - 1, output_tokens=2)]
    elif failure == "local_window":
        replies = []
        flags = ["--window", "100"]
    elif failure == "max_calls":
        replies = [_action("grep", pattern="return")]
        flags = ["--max-calls", "1"]
    elif failure == "usd":
        replies = [_action("answer", value=7)]
        flags = ["--budget-usd", "0.000001"]
    else:
        replies = [(418, {"error": f"provider echoed {_KEY}"})]
    with upstream(replies) as (url, calls):
        assert cli.main(_args(repo, url, "--mode", "qa", "--prompt", "What value?", *flags)) == expected_code
    output = capsys.readouterr()
    assert _KEY not in output.out + output.err
    events = _events(output.out)
    assert events[0]["type"] == "session_started" and events[-2]["type"] == "usage"
    assert events[-1]["type"] == "error" and set(events[-1]) == {"type", "message"}
    state = repo / ".ases"
    assert not (state / "sessions" / f"{events[0]['session_id']}.json").exists()
    ledger = Ledger(state / "ledger.jsonl")
    entries = ledger.entries()
    if failure == "overflow":
        assert len(calls) == 1
        assert len(entries) == 1 and entries[0]["rejected"] and entries[0]["status"] == 400
        assert ledger.summary(entries[0]["run_id"])["max_delivered_tokens"] == 0
        assert events[-2]["input_tokens"] == _WINDOW - 1 and events[-2]["output_tokens"] == 2
    elif failure == "local_window":
        assert not calls and not entries and events[-2]["input_tokens"] == 0
    elif failure == "max_calls":
        assert len(calls) == 1 and len(entries) == 2
        assert entries[-1]["budget_exhausted"] and entries[-1]["status"] == 429
    elif failure == "upstream":
        assert "[REDACTED]" in events[-1]["message"]
