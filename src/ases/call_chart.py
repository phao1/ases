"""Shared per-call token chart for historical and live comparisons."""

from collections import defaultdict
from collections.abc import Sequence

MAX_CALLS = 400
# (Ordinal in the attempt, input + output, delivery state). A null value denotes missing usage.
type Call = tuple[int, int | None, str]


def call_series(entries: Sequence[dict]) -> list[Call]:
    series = []
    for i, entry in enumerate(entries, 1):
        status = entry.get("status", 200)
        state = ("rejected" if entry.get("rejected") else "unmetered" if entry.get("unmetered")
                 else "delivered" if 200 <= status < 300 else "error")
        has_usage = (not entry.get("unmetered") or entry.get("usage_estimated")) and not entry.get("pre_rejected") and any(
            key in entry for key in ("prompt_tokens", "completion_tokens"))
        used = entry.get("prompt_tokens", 0) + entry.get("completion_tokens", 0) if has_usage else None
        series.append((i, used if used or state == "delivered" else None, state))
    return series


def sample_calls(series: list[Call], limit: int) -> list[Call]:
    if len(series) <= limit:
        return series
    if not limit:
        return []
    peak = max(range(len(series)), key=lambda index: series[index][1] or 0)
    if limit == 1:
        return [series[peak]]
    indexes = [index * (len(series) - 1) // (limit - 1) for index in range(limit)]
    if peak not in indexes and limit > 2:
        nearest = min(range(1, limit - 1), key=lambda index: abs(indexes[index] - peak))
        indexes[nearest] = peak
    return [series[index] for index in sorted(indexes)]


def chart_svg(group: str, window: int, call_count: int, series: list[Call], ceiling: int, small: int) -> str:
    """Encode one vertical stroke per call. All groups share the same token axis."""
    left, right, top, bottom = 44, 392, 14, 133
    slot = (right - left) / max(1, call_count)
    stroke = min(8, slot * .76)

    def y(tokens: int) -> float:
        return bottom - (bottom - top) * max(0, min(tokens, ceiling)) / ceiling

    paths: dict[str, list[str]] = defaultdict(list)
    for ordinal, used, state in series:
        x = left + (ordinal - .5) * slot
        paths[state].append(f"M{x:.2f} {bottom}V{y(used):.2f}" if used else f"M{x:.2f} {bottom}v-3")
    bars = "".join(f'<path class="call-bar {state}" d="{"".join(points)}" stroke-width="{stroke:.3f}"/>'
                   for state, points in paths.items())
    guides = "".join(
        f'<path class="call-{kind}" d="M{left} {y(value):.2f}H{right}"/>'
        for kind, value in (("small", small), ("window", window))
    )
    top_label = (f"{ceiling / 1_000_000:.3g}M" if ceiling >= 1_000_000 else
                 f"{ceiling / 1_000:.3g}K" if ceiling >= 1_000 else str(ceiling))
    return (
        '<svg class="call-chart" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 160" role="img" '
        f'aria-label="{group} 每次调用的输入和输出令牌，纵轴上限 {ceiling}">'
        f'<path class="call-axis" d="M{left} {top}V{bottom}H{right}"/>{bars}{guides}'
        f'<text x="{left - 5}" y="{top + 4}" text-anchor="end">{top_label}</text>'
        f'<text x="{left - 5}" y="{bottom + 4}" text-anchor="end">0</text>'
        f'<text x="{right}" y="151" text-anchor="end">{call_count} 次</text></svg>'
    )
