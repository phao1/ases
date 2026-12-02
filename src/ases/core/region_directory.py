"""Render the prompt directory and its lossless, paginated expansion."""

from pathlib import PurePosixPath

from ases import tokens
from ases.index.partition import Region

LIST_REGIONS_TOOL = ('- list_regions {"page": 1} -> full file paths in this page of the region directory\n')


def _summary(region: Region, groups: dict[str, list[str]], stem_limit: int) -> str:
    size = f"{region.tokens // 1000}K" if region.tokens >= 1000 else str(region.tokens)
    heading = f"{region.id} ({size} tok, {len(region.files)} files)"
    if not stem_limit or not groups:
        return heading
    parts = []
    for directory, stems in groups.items():
        if not stem_limit:
            parts.append("…")
            break
        chosen = stems[:stem_limit]
        stem_limit -= len(chosen)
        if len(chosen) < len(stems):
            chosen.append("…")
        names = chosen[0] if len(chosen) == 1 else "{" + ",".join(chosen) + "}"
        parts.append(directory + names)
    return f"{heading}: {', '.join(parts)}"


def region_directory(regions: list[Region], budget: int) -> tuple[str, bool]:
    """Return the directory text and whether the full lists require pagination."""
    full = ", ".join(f"{r.id}: {' '.join(r.files)}" for r in regions)
    if tokens.estimate(full) <= budget:
        return full, False

    directories = []
    for region in regions:
        groups: dict[str, list[str]] = {}
        for file in sorted(region.files):
            directory, sep, name = file.rpartition("/")
            groups.setdefault(directory + sep, []).append(PurePosixPath(name).stem)
        directories.append(groups)

    for count in range(6, -1, -1):
        lines = [_summary(r, groups, count) for r, groups in zip(regions, directories, strict=True)]
        summary = "\n".join(lines)
        if tokens.estimate(summary) <= budget:
            return summary, True

    lo, hi = 0, len(lines) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        preview = "\n".join([*lines[:mid], f"… {len(lines) - mid} more regions"])
        if tokens.estimate(preview) <= budget:
            lo = mid
        else:
            hi = mid - 1
    preview = "\n".join([*lines[:lo], f"… {len(lines) - lo} more regions"])
    return tokens.truncate_to(preview, budget, marker=""), True


def list_regions(regions: list[Region], page: object, observation_budget: int) -> str:
    # Leave space for the tool-call heading (including its arguments) and the page header.
    budget = observation_budget - 200
    pages: list[list[str]] = [[]]
    used = 0
    for region in regions:
        line = f"{region.id}: {' '.join(region.files)}"
        if tokens.estimate(line) <= budget:
            rows = [line]
        else:
            # A region with very many tiny files can itself exceed one page.
            heading = f"{region.id}:"
            rows, line = [], heading
            for file in region.files:
                if line != heading and tokens.estimate(f"{line} {file}") > budget:
                    rows.append(line)
                    heading = line = f"{region.id} (continued):"
                line += f" {file}"
            rows.append(line)
        for line in rows:
            cost = tokens.estimate(line + "\n")
            if used + cost > budget and pages[-1]:
                pages.append([])
                used = 0
            pages[-1].append(line)
            used += cost
    if type(page) is not int or not 1 <= page <= len(pages):
        return f"Page must be an integer between 1 and {len(pages)}."
    return f"Region directory page {page}/{len(pages)}\n" + "\n".join(pages[page - 1])
