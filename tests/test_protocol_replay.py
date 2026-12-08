"""Offline mechanism replays using the same scripted decisions on v1 and v2."""

from hashlib import sha256

import pytest

from ases.core.protocol_stories import STORIES


@pytest.mark.parametrize(("story", "v1", "v2"), [
    ("eviction", 0, 47),
    ("conflicting_experts", [], ["rule.check"]),
    ("unseen_file", 0, 89),
    ("outside_request", 0, 67),
    ("recursive_split", 0, 89),
    ("automatic_review", ["rules.amount", "rules.default"], ["rules.amount"]),
])
def test_qa_story(tmp_path, story, v1, v2):
    for protocol, expected in [("v1", v1), ("v2", v2)]:
        root = tmp_path / protocol
        root.mkdir()
        replay = STORIES[story](root, protocol)
        assert replay.result.answer == expected
        assert (replay.board is not None) == (protocol == "v2")
        if story == "conflicting_experts" and protocol == "v2":
            assert replay.result.meta["unverified_items"] == []
        if story == "outside_request":
            calls = [call for call in replay.client.calls if call["run_id"] == "replay.expert"]
            assert len(calls) == (2 if protocol == "v2" else 1)
            if protocol == "v2":
                assert "### sym:dependency.price" in calls[1]["messages"][1]["content"]
        if story == "recursive_split" and protocol == "v2":
            assert not any(item["kind"] == "unseen" for item in replay.board["coverage"])
        if story == "automatic_review" and protocol == "v2":
            assert replay.result.meta["conflicts"]["resolved"] == 1
            assert replay.result.meta["verification"]["dropped"] == 1


def test_edited_claim_leads_to_reading_and_verifying_the_new_source(tmp_path):
    before = b"def quota():\n    return 7\n"
    for protocol, expected in [("v1", "Quota was 7"), ("v2", "Quota is 8")]:
        root = tmp_path / protocol
        root.mkdir()
        replay = STORIES["edited_claim"](root, protocol)
        assert replay.result.answer_text == expected
        file = root / "rules.py"
        assert file.read_bytes() == before.replace(b"7", b"8")
        actions = [event["action"] for event in replay.result.meta["trace"]]
        assert actions.count("read_symbol") == (2 if protocol == "v2" else 1)
        if protocol == "v2":
            old, new = replay.board["entries"]
            assert old["status"] == "stale"
            assert old["address_hashes"]["sym:rules.quota"] == sha256(before).hexdigest()
            assert new["status"] == "verified" and new["supersedes"] == old["id"]
            assert new["version"] > old["version"]
            assert new["address_hashes"]["sym:rules.quota"] == sha256(file.read_bytes()).hexdigest()
            writes = [event.claims[0].verdict for event in replay.events if event.dst == "board"]
            assert writes == ["proposed", "verified", "stale", "proposed", "verified"]
        else:
            assert replay.board is None
