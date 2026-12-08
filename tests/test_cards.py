from hashlib import sha256

import pytest

from ases.gateway.client import FakeClient
from ases.index.cards import build_cards
from ases.index.codegraph import build
from ases.tokens import estimate


def test_cards_are_content_addressed(tmp_path):
    (tmp_path / "a.py").write_text("RATE = 7\n", encoding="utf-8", newline="\n")
    (tmp_path / "b.py").write_text("FEE = 11\n", encoding="utf-8", newline="\n")
    cache = tmp_path / "cache"
    graph = build(tmp_path)
    client = FakeClient(replies=["Rate constant used by tax.", "Fee constant for orders."])
    opts = dict(run_id="index", window=10000, cache_dir=cache, max_words=3)
    first = build_cards(graph, client, **opts)
    assert first == {"a.py": "Rate constant used", "b.py": "Fee constant for"}
    for call, file in zip(client.calls, ("a.py", "b.py"), strict=True):
        raw = (tmp_path / file).read_bytes()
        assert (cache / (sha256(raw).hexdigest() + ".txt")).read_text(encoding="utf-8") == first[file]
        prompt = call["messages"][-1]["content"]
        assert file in prompt and raw.decode() in prompt
    assert build_cards(graph, client, **opts) == first
    (tmp_path / "a.py").write_text("RATE = 9\n", encoding="utf-8", newline="\n")
    client.replies.append("Updated rate")
    second = build_cards(build(tmp_path), client, **opts)
    assert second == {**first, "a.py": "Updated rate"} and len(client.calls) == 3


def test_chunking_covers_large_definitions_and_merges_within_window(tmp_path):
    (tmp_path / "big.py").write_text(
        'def greet():\n    """' + "欢迎" * 2200 + '"""\n    return "hello"\n'
        "def farewell():\n    return 'goodbye'\n", encoding="utf-8", newline="\n"
    )
    graph = build(tmp_path)
    client = FakeClient(responder=lambda messages:
                        "Merged greeting card." if "Combine" in messages[-1]["content"] else "Greeting.")
    cards = build_cards(graph, client, run_id="cards", window=2000, cache_dir=tmp_path / "cache")
    assert cards["big.py"] == "Merged greeting card."
    parts = []
    for call in client.calls:
        prompt_tokens = sum(estimate(m["content"]) for m in call["messages"])
        assert prompt_tokens + call["max_tokens"] <= call["window"] == 2000
        assert call["run_id"] == "cards"
        prompt = call["messages"][-1]["content"]
        if prompt.startswith("File: big.py\n"):
            parts.append(prompt.removeprefix("File: big.py\n"))
    assert len(parts) > 1
    assert "".join(parts) == (tmp_path / "big.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("window", [8, 88])
def test_too_small_window_fails_before_call(tmp_path, window):
    (tmp_path / "a.py").write_text("X = 12345678\n", encoding="utf-8", newline="\n")
    client = FakeClient()
    with pytest.raises(ValueError, match="[Ww]indow"):
        build_cards(build(tmp_path), client, run_id="small", window=window, cache_dir=tmp_path / "cache")
    assert not client.calls
