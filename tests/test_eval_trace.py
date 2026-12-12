import json

from ases.eval_trace import parse


def _record(role, *blocks, **fields):
    return {"type": role, "message": {"content": list(blocks), **fields}}


def _tool(name, ident, **args):
    return {"type": "tool_use", "id": ident, "name": name, "input": args}


def _result(ident, value, *, error=False):
    return {"type": "tool_result", "tool_use_id": ident, "content": value, "is_error": error}


def test_cc_trace_matches_tools_across_messages_and_reads_final_usage():
    telemetry = {"abilities": ["map", "experts"], "regions": 13, "calls": {"main": 3, "expert": 2}, "splits": 1}
    rows = [_record("assistant", {"type": "thinking", "thinking": "\x1b[32mPlan\x1b[0m"},
                    _tool("Grep", "find", pattern="example"), _tool("ask_region", "expert")),
            _record("user", _result("expert", "See value.py:L1-1"),
                    _result("find", [{"type": "text", "text": "Nothing found"}], error=True)),
            _record("assistant", _tool("board", "review", op="refute"), {"type": "text", "text": "Done"}),
            {"type": "result", "num_turns": 3, "duration_ms": 2300, "is_error": False,
             "usage": {"input_tokens": 90, "output_tokens": 40, "cache_read_input_tokens": 15}, "ases": telemetry}]
    log = "noise\n" + "\ninfo\n".join("\x1b[0m" + json.dumps(row) for row in rows) + '\n{"type":"'
    result = parse(log)
    assert result["events_total"] == 5 and not result["clipped"]
    thinking, grep, expert, board, say = result["events"]
    assert thinking == {"kind": "think", "n": 1, "text": "Plan"}
    assert grep == {"kind": "tool", "n": 2, "tool": "Grep", "input": {"pattern": "example"},
                    "result": "Nothing found", "error": True, "pending": False, "clipped": False}
    assert expert["result"] == "See value.py:L1-1" and not expert["pending"]
    assert board["pending"] and not board["error"] and say["text"] == "Done"
    assert result["summary"] == {"turns": 3, "tools": {"Grep": 1, "ask_region": 1, "board": 1}, "errors": 1,
                                 "input_tokens": 90, "output_tokens": 40, "cached_tokens": 15, "seconds": 2.3,
                                 "total_input_tokens": 105, "cache_write_tokens": None,
                                 "failed": False, "abilities": {"experts": 1, "board": 1, "verify": 1, "recursive": 1},
                                 "ases": telemetry}


def test_opencode_array_handles_updates_tokens_and_an_error():
    rows = [{"type": "step_start", "timestamp": 500, "part": {}},
            {"type": "reasoning", "part": {"text": "First inspect the file"}},
            {"type": "tool_use", "part": {"tool": "Grep", "callID": "find", "state": {"status": "pending"}}},
            {"type": "tool_use", "part": {"tool": "Grep", "callID": "find", "state": {
                "status": "error", "input": {"pattern": "value", "nested": {"a": ["b"]}}, "error": "No files"}}},
            {"type": "text", "part": {"text": "Checked"}},
            {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {"input": 4, "output": 1, "cache": {"read": 2, "write": 5}}}},
            {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 7, "output": 3, "cache": {"read": 1}}}},
            {"type": "error", "timestamp": 3000, "error": {"name": "went wrong"}}]
    trace = parse("noise before\n" + json.dumps(rows, indent=2) + "\nnoise after")
    assert [row["kind"] for row in trace["events"]] == ["think", "tool", "say"]
    tool = trace["events"][1]
    assert tool["error"] and tool["result"] == "No files" and tool["input"] == {"pattern": "value", "nested": {"a": ["b"]}}
    assert not tool["pending"]
    assert trace["summary"] == {"turns": 2, "tools": {"Grep": 1}, "errors": 1, "input_tokens": 11,
                                "output_tokens": 4, "cached_tokens": 3, "total_input_tokens": 19, "cache_write_tokens": 5, "seconds": 2.5, "failed": True,
                                "abilities": {}, "ases": None}


def test_limits_keep_ends_and_count_clipped_middle_events():
    rows = [_record("assistant", _tool("read_symbol", str(i), text="长" * 2002, nested=["a" * 1000] * 3))
            for i in range(500)]
    rows += [_record("user", _result("374", "missing", error=True), _result("0", "长" * 4002))]
    result = parse("\n".join(json.dumps(row, ensure_ascii=False) for row in rows))
    assert result["clipped"] and result["events_total"] == 500
    assert [row["n"] for row in result["events"]] == [*range(1, 301), *range(401, 501)]
    tool = result["events"][0]
    assert tool["clipped"] and len(tool["result"]) == 4000 and len(tool["input"]["text"]) == len(tool["input"]["nested"]) == 2000
    assert result["summary"]["tools"] == {"read_symbol": 500}
    assert result["summary"]["abilities"] == {"map": 500} and result["summary"]["errors"] == 1


def test_noise_and_odd_fields_are_tolerated():
    empty = parse('junk\n{"type":{},"part":[]}\n{"type":"result","num_turns":"many","usage":[]}\n{"type":')
    assert not empty["events"] and empty["summary"]["turns"] is None and empty["summary"]["failed"] is None
    odd = parse(r'{"type":"tool_use","id":"x","name":"Read","input":{"list":["\udcff"],"value":1e3000}}')
    assert odd["events"][0]["input"] == {"list": ["?"], "value": None}


def test_cache_creation_is_included_in_total_input():
    result = parse(json.dumps({"type": "result", "usage": {"input_tokens": 11, "cache_read_input_tokens": 7,
                                                            "cache_creation_input_tokens": 5}}))
    summary = result["summary"]
    assert summary["total_input_tokens"] == 23
    assert [summary[key] for key in ("input_tokens", "cached_tokens", "cache_write_tokens")] == [11, 7, 5]


def test_parse_preserves_cache_creation_and_only_known_experiment_fields():
    fields = {"opencode": "scout", "opencode_steps": 2, "requested_window": 200_000,
              "expert_claims": 4, "retained_claims": 2, "board_claims": 7, "reviewed_claims": 3}
    cc = {"type": "result", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 3},
          "ases": {**fields, "window": -5, "unmetered": False, "opencode_status": "bad",
                   "opencode_version": "not a version", "unexpected": "discard me"}}
    opencode = {"type": "step_finish", "part": {"tokens": {"input": 10, "cache": {"write": 3}}, "ases": fields}}
    for row in (cc, opencode):
        result = parse(json.dumps(row))["summary"]
        assert result["ases"] == fields
        assert result["input_tokens"] == 10 and result["cache_write_tokens"] == 3
