"""Token estimates for mixed code and CJK text."""

import re
from math import ceil

CHARS_PER_TOKEN = 3.2
_CJK_CHARS_PER_TOKEN = 1.2
_CJK = re.compile(
    "["
    "\u1100-\u11ff"  # Hangul jamo
    "\u3000-\u31ff"  # CJK punctuation, kana, bopomofo and compatibility jamo
    "\u3400-\u4dbf\u4e00-\u9fff"  # CJK unified ideographs
    "\ua960-\ua97f\uac00-\ud7ff"  # Hangul
    "\uf900-\ufaff"  # CJK compatibility ideographs
    "\uff01-\uff9f"  # Fullwidth forms and halfwidth katakana
    "\U0001b000-\U0001b16f"  # Kana supplements
    "\U00020000-\U0002fa1f\U00030000-\U000323af"  # Supplementary ideographs
    "]"
)


def estimate(text: str) -> int:
    return estimate_counts(len(text), cjk_count(text))


def cjk_count(text: str) -> int:
    return 0 if text.isascii() else sum(1 for _ in _CJK.finditer(text))


def estimate_counts(chars: int, cjk: int) -> int:
    return ceil((chars - cjk) / CHARS_PER_TOKEN + cjk / _CJK_CHARS_PER_TOKEN)


def calibrate(samples: list[tuple[int, int]]) -> float:
    """Set the ASCII ratio from the combined character and token counts."""
    global CHARS_PER_TOKEN
    chars = sum(chars for chars, _ in samples)
    tokens = sum(tokens for _, tokens in samples)
    if chars > 0 and tokens > 0:
        CHARS_PER_TOKEN = chars / tokens
    return CHARS_PER_TOKEN


def truncate_to(text: str, max_tokens: int, marker: str = "\n[...truncated]") -> str:
    """Keep the longest prefix that fits with the marker, omitting it if it cannot fit."""
    if max_tokens <= 0:
        return ""
    if estimate(text) <= max_tokens:
        return text
    if estimate(marker) > max_tokens:
        marker = ""

    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate(text[:mid] + marker) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + marker


def head_lines(text: str, n: int) -> str:
    """Return the first n lines with their original line endings."""
    return "".join(text.splitlines(keepends=True)[:max(0, n)])
