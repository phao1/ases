import pytest

from ases.core.protocol import Evidence, Note, parse_action


@pytest.mark.parametrize("text,name,args,pad", [
    ('{"action":"read_symbol","symbol":"tax.rate"}', "read_symbol", {"symbol": "tax.rate"}, ""),
    ('thought\n```json\n{"action":"answer","value":-7,"scratchpad":"carry 12"}\n```',
     "answer", {"value": -7}, "carry 12"),
    ('{"unrelated":1} then {"action":"run_tests"}', "run_tests", {}, ""),
    ('text {oops} {"action":"delegate","args":{"file":"shop.py"}}', "delegate", {"file": "shop.py"}, ""),
    ('{"action":"a_future_tool"}', "a_future_tool", {}, ""),
])
def test_action_forms(text, name, args, pad):
    action = parse_action(text)
    assert (action.action, action.args, action.scratchpad) == (name, args, pad)


@pytest.mark.parametrize("text", ["", "no object", '{"action":', '{"value":42}', '{"action":" "}',
                                   '{"action":null}'])
def test_invalid_actions_are_recoverable(text):
    action = parse_action(text)
    assert action.action == "invalid" and action.args["error"]


def test_render_evidence():
    note = Note("read_symbol", "Tax rate found", [Evidence("tax.py", 4, "RATE = 7")])
    assert "Tax rate found" in note.render() and "tax.py:4 RATE = 7" in note.render()
