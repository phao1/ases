import pytest

from ases import tokens


def test_estimate_is_monotonic_and_cjk_weighs_more():
    text = "total += 2\n你好、カナ 한글"
    estimates = [tokens.estimate(text[:length]) for length in range(len(text) + 1)]
    assert estimates[0] == 0
    assert estimates == sorted(estimates)
    assert tokens.estimate("abcdef") == 2
    assert tokens.estimate("日本語한국어") == 5
    assert tokens.estimate("abcdef日本語한국어") == 7


@pytest.mark.parametrize("text", ["abc " * 100, "中文 " * 100])
def test_truncate_to_fits_the_marker_and_prefix(text):
    marker = "\n[cut]"
    result = tokens.truncate_to(text, 12, marker=marker)
    assert result.endswith(marker)
    prefix = result.removesuffix(marker)
    assert text.startswith(prefix)
    assert tokens.estimate(result) <= 12
    assert tokens.estimate(text[:len(prefix) + 1] + marker) > 12
    assert tokens.estimate(tokens.truncate_to(text, 1)) <= 1
    assert tokens.truncate_to(text, 0) == ""
    assert tokens.truncate_to(text, tokens.estimate(text)) == text


def test_calibrate_uses_aggregate_ratio_and_preserves_cjk_weight(monkeypatch):
    monkeypatch.setattr(tokens, "CHARS_PER_TOKEN", 3.2)
    old_cjk = tokens.estimate("汉字" * 5)
    assert tokens.calibrate([(12, 2), (28, 8)]) == 4.0
    assert tokens.CHARS_PER_TOKEN == 4.0
    assert tokens.estimate("a" * 12) == 3
    assert tokens.estimate("汉字" * 5) == old_cjk
    assert tokens.calibrate([]) == 4.0


def test_head_lines_preserves_line_endings():
    text = "abc\r\n中文\nlast"
    assert tokens.head_lines(text, 2) == "abc\r\n中文\n"
    assert tokens.head_lines(text, 5) == text
    assert tokens.head_lines(text, 0) == ""
